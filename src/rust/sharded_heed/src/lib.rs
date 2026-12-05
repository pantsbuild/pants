// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

#[cfg(target_os = "linux")]
mod mounts;
mod root;
mod shard;

pub use root::HeedRoot;

use bytes::Bytes;
use hashing::{AgedFingerprint, Digest, Fingerprint, sync_verified_copy};
use heed::PutFlags;
use shard::Shard;
use sharded_lmdb::{ShardedLmdb, VersionedFingerprint};
use std::collections::{HashMap, HashSet};
use std::fs::File;
use std::io;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use task_executor::Executor;

#[derive(Clone, Debug)]
pub struct ShardedHeed {
    shards: Arc<[Arc<Shard>]>,
    executor: Executor,
    lease_time: Duration,
    // Drop the shard references before reclaiming registry entries under its mutex.
    _close_unused: Arc<shard::CloseUnused>,
}

fn key(fp: Fingerprint) -> VersionedFingerprint {
    VersionedFingerprint::new(fp, ShardedLmdb::SCHEMA_VERSION)
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

impl ShardedHeed {
    pub fn new(
        root: &HeedRoot,
        name: &str,
        max_size: usize,
        executor: Executor,
        lease_time: Duration,
        count: u8,
    ) -> Result<Self, String> {
        root::check_process()?;
        if !count.is_power_of_two() {
            return Err(format!("Invalid shard count {count}"));
        }
        let close_unused = Arc::new(shard::CloseUnused);
        let shards = (0..count)
            .map(|index| Shard::open(root, name, index, max_size / usize::from(count)))
            .collect::<Result<Vec<_>, _>>()?;
        Ok(Self {
            shards: shards.into(),
            executor,
            lease_time,
            _close_unused: close_unused,
        })
    }

    fn index(&self, fp: Fingerprint) -> usize {
        usize::from(fp.0[0]) * self.shards.len() / 256
    }

    async fn blocking<T: Send + 'static>(
        &self,
        f: impl FnOnce(Self) -> Result<T, String> + Send + 'static,
    ) -> Result<T, String> {
        root::check_process()?;
        let store = self.clone();
        self.executor
            .spawn_blocking(move || f(store))
            .await
            .map_err(|e| e.to_string())?
    }

    pub async fn exists_batch(
        &self,
        fps: Vec<Fingerprint>,
    ) -> Result<HashSet<Fingerprint>, String> {
        self.blocking(move |store| {
            let mut batches = HashMap::<usize, Vec<_>>::new();
            for fp in fps {
                batches.entry(store.index(fp)).or_default().push(fp);
            }
            let mut present = HashSet::new();
            for (idx, batch) in batches {
                store.shards[idx].with(|db| {
                    let txn = db.env.read_txn()?;
                    for fp in batch {
                        if db.content.get(&txn, key(fp).as_ref())?.is_some() {
                            present.insert(fp);
                        }
                    }
                    Ok(())
                })?;
            }
            Ok(present)
        })
        .await
    }

    pub async fn load_bytes_with<T: Send + 'static>(
        &self,
        fp: Fingerprint,
        mut f: impl FnMut(&[u8]) -> Result<T, String> + Send + 'static,
    ) -> Result<Option<T>, String> {
        self.blocking(move |s| {
            s.shards[s.index(fp)].with(|db| {
                let txn = db.env.read_txn()?;
                Ok(db
                    .content
                    .get(&txn, key(fp).as_ref())?
                    .map(&mut f)
                    .transpose())
            })?
        })
        .await
    }

    pub async fn lease(&self, fp: Fingerprint) -> Result<(), String> {
        self.blocking(move |s| {
            s.shards[s.index(fp)].with(|db| {
                let key = key(fp);
                let mut txn = db.env.write_txn()?;
                let until = now() + s.lease_time.as_secs();
                if db.leases.get(&txn, key.as_ref())?.unwrap_or(0)
                    <= until - s.lease_time.as_secs() / 2
                {
                    db.leases.put(&mut txn, key.as_ref(), &until)?;
                    txn.commit()?;
                }
                Ok(())
            })
        })
        .await
    }

    pub async fn remove(&self, fp: Fingerprint) -> Result<bool, String> {
        self.blocking(move |s| {
            s.shards[s.index(fp)].with(|db| {
                let key = key(fp);
                let mut txn = db.env.write_txn()?;
                let removed = db.content.delete(&mut txn, key.as_ref())?;
                if removed {
                    db.leases.delete(&mut txn, key.as_ref())?;
                    txn.commit()?;
                }
                Ok(removed)
            })
        })
        .await
    }

    pub async fn overwrite_bytes(&self, fp: Fingerprint, bytes: Bytes) -> Result<(), String> {
        self.blocking(move |s| {
            s.shards[s.index(fp)].with(|db| {
                let mut txn = db.env.write_txn()?;
                db.content.put(&mut txn, key(fp).as_ref(), &bytes)?;
                txn.commit()
            })
        })
        .await
    }

    pub async fn store_bytes_batch(
        &self,
        items: Vec<(Fingerprint, Bytes)>,
        initial_lease: bool,
        renew: bool,
    ) -> Result<(), String> {
        self.blocking(move |s| {
            let until = now() + s.lease_time.as_secs();
            let mut batches = HashMap::<usize, Vec<_>>::new();
            for (fp, bytes) in items {
                batches
                    .entry(s.index(fp))
                    .or_default()
                    .push((key(fp), bytes));
            }
            for (idx, batch) in batches {
                s.shards[idx].with(|db| {
                    let mut txn = db.env.write_txn()?;
                    for (key, value) in batch {
                        let inserted = db
                            .content
                            .get_or_put(&mut txn, key.as_ref(), &value)?
                            .is_none();
                        if initial_lease
                            && (inserted
                                || (renew
                                    && db.leases.get(&txn, key.as_ref())?.unwrap_or(0)
                                        <= until - s.lease_time.as_secs() / 2))
                        {
                            db.leases.put(&mut txn, key.as_ref(), &until)?;
                        }
                    }
                    txn.commit()
                })?;
            }
            Ok(())
        })
        .await
    }

    pub async fn store_file(
        &self,
        initial_lease: bool,
        immutable: bool,
        digest: Digest,
        src: PathBuf,
    ) -> Result<(), String> {
        self.blocking(move |s| {
            s.shards[s.index(digest.hash)].with(|db| {
                let key = key(digest.hash);
                for _ in 0..12 {
                    let mut txn = db.env.write_txn()?;
                    let mut changed = false;
                    let result = db.content.get_or_put_reserved_with_flags(
                        &mut txn,
                        PutFlags::empty(),
                        key.as_ref(),
                        digest.size_bytes,
                        |writer| {
                            changed = !sync_verified_copy(
                                digest,
                                immutable,
                                &mut File::open(&src)?,
                                writer,
                            )?;
                            if changed {
                                return Err(io::Error::other("Source file changed"));
                            }
                            Ok(())
                        },
                    );
                    if changed {
                        continue;
                    }
                    if result?.is_some() {
                        return Ok(());
                    }
                    if initial_lease {
                        db.leases
                            .put(&mut txn, key.as_ref(), &(now() + s.lease_time.as_secs()))?;
                    }
                    return txn.commit();
                }
                Err(io::Error::other(format!("Input {src:?} changed while storing it")).into())
            })
        })
        .await
    }

    pub async fn all_fingerprints(&self) -> Result<Vec<AgedFingerprint>, String> {
        self.blocking(|s| {
            let mut fps = Vec::new();
            for shard in s.shards.iter() {
                shard.with(|db| {
                    let txn = db.env.read_txn()?;
                    for item in db.content.iter(&txn)? {
                        let (key, value) = item?;
                        let Some((&version, hash)) = key.split_last() else {
                            return Err(io::Error::other("Empty content key").into());
                        };
                        if version != ShardedLmdb::SCHEMA_VERSION {
                            continue;
                        }
                        let fingerprint = Fingerprint(
                            hash.try_into()
                                .map_err(|_| io::Error::other("Invalid fingerprint length"))?,
                        );
                        let until = db.leases.get(&txn, key)?.unwrap_or(0);
                        fps.push(AgedFingerprint {
                            fingerprint,
                            size_bytes: value.len(),
                            expired_seconds_ago: now().saturating_sub(until),
                        });
                    }
                    Ok(())
                })?;
            }
            Ok(fps)
        })
        .await
    }

    pub fn compact(&self) -> Result<(), String> {
        for shard in self.shards.iter() {
            shard.compact()?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests;
