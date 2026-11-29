// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

use crate::{HeedRoot, root};
use heed::{
    CommitOrAbort, CompactionOption, Database, Env, EnvFlags, EnvOpenOptions, WithoutTls,
    byteorder::LittleEndian,
    types::{Bytes, U64},
};
use parking_lot::{Mutex, RwLock};
use std::collections::HashMap;
use std::fs::{self, File};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock};

#[derive(Debug)]
pub(crate) struct Databases {
    pub env: Env<WithoutTls>,
    pub content: Database<'static, Bytes, Bytes>,
    pub leases: Database<'static, Bytes, U64<LittleEndian>>,
}

fn open_db(path: &Path, size: usize) -> heed::Result<Databases> {
    // SAFETY: HeedRoot validates the layout and holds the stable root lock. Compaction closes all
    // mappings before replacing data.mdb. NO_SYNC trades crash durability for cache throughput.
    let env = unsafe {
        EnvOpenOptions::new()
            .read_txn_without_tls()
            .max_dbs(2)
            .max_readers(4096)
            .map_size(size)
            .flags(EnvFlags::NO_SYNC)
            .open(path)?
    };
    env.clear_stale_readers()?;
    let (content, leases) = env
        .create_databases_and_commit(env.write_txn()?, |opener, txn| -> heed::Result<_> {
            let content = opener
                .database_options()
                .types::<Bytes, Bytes>()
                .name("content-versioned")
                .create(txn)?;
            let leases = opener
                .database_options()
                .types::<Bytes, U64<LittleEndian>>()
                .name("leases-versioned")
                .create(txn)?;
            Ok(CommitOrAbort::<_, ()>::Commit((content, leases)))
        })?
        .unwrap_commit();
    Ok(Databases {
        env,
        content,
        leases,
    })
}

type ShardRegistry = HashMap<(u64, u64), Arc<Shard>>;
static OPEN: LazyLock<Mutex<ShardRegistry>> = LazyLock::new(Default::default);

#[derive(Debug)]
pub(crate) struct CloseUnused;
impl Drop for CloseUnused {
    fn drop(&mut self) {
        if root::check_process().is_ok() {
            OPEN.lock().retain(|_, shard| Arc::strong_count(shard) > 1);
        }
    }
}

#[derive(Debug)]
pub(crate) struct Shard {
    db: RwLock<Option<Databases>>,
    path: PathBuf,
    size: usize,
    root: HeedRoot,
}

impl Shard {
    pub fn open(root: &HeedRoot, name: &str, index: u8, size: usize) -> Result<Arc<Self>, String> {
        if !matches!(name, "files" | "directories" | "cache") {
            return Err(format!("Invalid store name {name}"));
        }
        let size = size
            .checked_next_multiple_of(page_size::get())
            .filter(|n| *n != 0)
            .ok_or("Invalid shard map size")?;
        let path = root.path().join(name).join(format!("{index:x}"));
        fs::create_dir_all(&path).map_err(|e| e.to_string())?;
        let metadata = fs::metadata(&path).map_err(|e| e.to_string())?;
        let id = (metadata.dev(), metadata.ino());
        let mut open = OPEN.lock();

        if let Some(shard) = open.get(&id) {
            if shard.size < size {
                return Err(format!(
                    "Heed store {path:?} already open with smaller map size"
                ));
            }
            return Ok(shard.clone());
        }
        let db = open_db(&path, size).map_err(|e| format!("Opening {path:?}: {e}"))?;
        let shard = Arc::new(Self {
            db: RwLock::new(Some(db)),
            path: path.clone(),
            size,
            root: root.clone(),
        });
        open.insert(id, shard.clone());
        Ok(shard)
    }

    pub fn with<T>(&self, f: impl FnOnce(&Databases) -> heed::Result<T>) -> Result<T, String> {
        let guard = self.db.read();
        f(guard
            .as_ref()
            .ok_or("Heed shard must be reopened after failed compaction")?)
        .map_err(|e| format!("Heed shard {:?}: {e}", self.path))
    }

    pub fn compact(&self) -> Result<(), String> {
        root::check_process()?;
        if !self.root.exclusive {
            return Err("Heed compaction requires exclusive store access".into());
        }
        let mut guard = self.db.write();
        let staged = self.path.join("data.compacting");
        // A previous interrupted copy may have left an incomplete staging file. The published
        // data file is authoritative until the atomic rename.
        let result = (|| -> heed::Result<()> {
            match fs::remove_file(&staged) {
                Ok(()) => (),
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
                Err(e) => return Err(e.into()),
            }
            guard
                .as_ref()
                .ok_or_else(|| std::io::Error::other("Heed shard is closed"))?
                .env
                .copy_to_path(&staged, CompactionOption::Enabled)?
                .sync_all()?;
            #[cfg(test)]
            crate::tests::interrupt("copied");
            guard.take().unwrap().env.prepare_for_closing().wait();
            #[cfg(test)]
            crate::tests::interrupt("closed");

            fs::rename(staged, self.path.join("data.mdb"))?;
            #[cfg(test)]
            crate::tests::interrupt("renamed");
            File::open(&self.path)?.sync_all()?;
            #[cfg(test)]
            crate::tests::interrupt("synced");

            Ok(())
        })();
        if guard.is_none() {
            *guard = Some(
                open_db(&self.path, self.size)
                    .map_err(|e| format!("Reopening {:?}: {e}", self.path))?,
            );
        }
        result.map_err(|e| format!("Compacting {:?}: {e}", self.path))
    }
}
