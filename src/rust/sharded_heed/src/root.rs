// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

use std::collections::HashSet;
use std::fs::{self, File};
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicU32, Ordering};

const MARKER: &str = ".pants-heed-v1";
static OWNER: AtomicU32 = AtomicU32::new(0);

pub(crate) fn check_process() -> Result<(), String> {
    let pid = std::process::id();
    match OWNER.compare_exchange(0, pid, Ordering::SeqCst, Ordering::SeqCst) {
        Ok(_) => Ok(()),
        Err(owner) if pid == owner => Ok(()),
        _ => Err("Cannot use a heed store inherited across fork".into()),
    }
}

fn entries(path: &Path) -> io::Result<Vec<PathBuf>> {
    match fs::read_dir(path) {
        Ok(iter) => iter.map(|entry| Ok(entry?.path())).collect(),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(Vec::new()),
        Err(e) => Err(e),
    }
}

// Content files in the FSDB can legitimately be hardlinked to immutable inputs. Database files
// and managed directories, on the other hand, must have a single identity.
fn inspect(path: &Path, ids: &mut HashSet<(u64, u64)>, children: bool) -> io::Result<()> {
    let m = match fs::symlink_metadata(path) {
        Ok(m) => m,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e),
    };
    if !m.is_dir() || !ids.insert((m.dev(), m.ino())) {
        return Err(io::Error::other(format!(
            "Aliased or invalid store directory {path:?}"
        )));
    }
    if children {
        for dir in entries(path)? {
            if dir.file_name().is_some_and(|n| {
                n.to_str()
                    .is_some_and(|n| u8::from_str_radix(n, 16).is_ok())
            }) {
                inspect(&dir, ids, false)?;
                for name in ["data.mdb", "lock.mdb"] {
                    let file = dir.join(name);
                    match fs::symlink_metadata(&file) {
                        Ok(m)
                            if !m.is_file()
                                || m.nlink() != 1
                                || !ids.insert((m.dev(), m.ino())) =>
                        {
                            return Err(io::Error::other(format!(
                                "Aliased database file {file:?}"
                            )));
                        }
                        Ok(_) => (),
                        Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                        Err(e) => return Err(e),
                    }
                }
            }
        }
    }
    Ok(())
}

fn layout(root: &Path, ids: &mut HashSet<(u64, u64)>) -> io::Result<()> {
    for name in [
        "files",
        "directories",
        "cache",
        "immutable",
        "immutable/files",
    ] {
        inspect(&root.join(name), ids, name != "immutable")?;
    }
    Ok(())
}

fn outside_heed(path: &Path) -> io::Result<()> {
    // Resolve ancestors even for a store directory that has not been created yet.
    for ancestor in path.ancestors().filter(|p| !p.as_os_str().is_empty()) {
        match fs::canonicalize(ancestor) {
            Ok(real) => {
                for p in real.ancestors() {
                    if p.join(MARKER).try_exists()? {
                        return Err(io::Error::other(format!(
                            "Expected a configured store directory, found heed store {p:?}"
                        )));
                    }
                }
                break;
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => (),
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

#[derive(Debug, Clone)]
pub struct HeedRoot {
    pub(crate) path: PathBuf,
    // Lock the directory itself so initialization and explicit legacy opens also coordinate
    // before the identity marker exists.
    _lock: Arc<File>,
    pub(crate) exclusive: bool,
}

impl HeedRoot {
    pub fn guard_legacy(path: &Path) -> Result<Arc<File>, String> {
        (|| -> io::Result<_> {
            outside_heed(path)?;
            fs::create_dir_all(path)?;
            let dir = File::open(path)?;
            dir.lock_shared()?;
            // A concurrent initializer may have marked this directory while we waited.
            outside_heed(path)?;
            #[cfg(target_os = "linux")]
            crate::mounts::check(&fs::canonicalize(path)?)?;
            layout(path, &mut HashSet::new())?;
            Ok(Arc::new(dir))
        })()
        .map_err(|e| format!("Opening legacy store {path:?}: {e}"))
    }

    pub fn open(configured: &Path, exclusive: bool) -> Result<Self, String> {
        check_process()?;
        Self::open_inner(configured, exclusive)
            .map_err(|e| format!("Opening heed store under {configured:?}: {e}"))
    }

    fn open_inner(configured: &Path, exclusive: bool) -> io::Result<Self> {
        outside_heed(configured)?;
        fs::create_dir_all(configured)?;
        let configured = fs::canonicalize(configured)?;
        #[cfg(target_os = "linux")]
        crate::mounts::check(&configured)?;
        let mut ids = HashSet::new();
        inspect(&configured, &mut ids, false)?;
        layout(&configured, &mut ids)?;
        let path = configured.join("heed");
        match fs::create_dir(&path) {
            Ok(()) => (),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
            Err(e) => return Err(e),
        }
        inspect(&path, &mut ids, false)?;
        let file = File::open(&path)?;
        let marker = path.join(MARKER);
        let mut initializing = false;
        if exclusive || !marker.try_exists()? {
            match file.try_lock() {
                Ok(()) => initializing = true,
                Err(fs::TryLockError::WouldBlock) if exclusive => {
                    return Err(io::Error::other("store busy"));
                }
                Err(fs::TryLockError::WouldBlock) => (),
                Err(fs::TryLockError::Error(e)) => return Err(e),
            }
        }
        if !initializing {
            file.lock_shared()?;
        }
        match fs::symlink_metadata(&marker) {
            Ok(m) if m.is_file() && m.nlink() == 1 && m.len() == 0 => (),
            Ok(_) => return Err(io::Error::other("Invalid heed identity marker")),
            Err(e) if e.kind() == io::ErrorKind::NotFound && initializing => {
                if fs::read_dir(&path)?.next().transpose()?.is_some() {
                    return Err(io::Error::other(format!(
                        "Unmarked nonempty heed directory {path:?}"
                    )));
                }
                File::create_new(&marker)?.sync_all()?;
                file.sync_all()?;
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Err(io::Error::other("store busy: unmarked directory is in use"));
            }
            Err(e) => return Err(e),
        }
        if initializing && !exclusive {
            file.lock_shared()?;
        }
        layout(&path, &mut ids)?;
        Ok(Self {
            path,
            _lock: Arc::new(file),
            exclusive,
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }
    pub fn is_exclusive(&self) -> bool {
        self.exclusive
    }
}
