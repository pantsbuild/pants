// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).
use crate::{FileSource, LocalStoreBackend, UnderlyingByteStore};
use async_trait::async_trait;
use bytes::Bytes;
use hashing::{AgedFingerprint, Digest, Fingerprint};
use sharded_heed::{HeedRoot, ShardedHeed};
use sharded_lmdb::ShardedLmdb;
use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::time::Duration;
use task_executor::Executor;

#[derive(Clone, Debug)]
pub struct LocalStoreRoot(Root);

#[derive(Clone, Debug)]
enum Root {
    Lmdb {
        path: PathBuf,
        _guard: std::sync::Arc<std::fs::File>,
    },
    Heed(HeedRoot),
}

impl LocalStoreRoot {
    pub fn open(path: &Path, backend: LocalStoreBackend, compact: bool) -> Result<Self, String> {
        match backend {
            LocalStoreBackend::Lmdb => {
                let guard = HeedRoot::guard_legacy(path)?;
                Ok(Self(Root::Lmdb {
                    path: path.to_owned(),
                    _guard: guard,
                }))
            }
            LocalStoreBackend::Heed => {
                HeedRoot::open(path, compact).map(|root| Self(Root::Heed(root)))
            }
        }
    }

    pub fn path(&self) -> &Path {
        match &self.0 {
            Root::Lmdb { path, .. } => path,
            Root::Heed(p) => p.path(),
        }
    }

    pub(crate) fn check_compaction(&self) -> Result<(), String> {
        if matches!(&self.0, Root::Heed(root) if !root.is_exclusive()) {
            return Err(
                "Heed compaction requires exclusive access. Open the store for compaction first."
                    .into(),
            );
        }
        Ok(())
    }

    pub fn open_shards(
        &self,
        name: &str,
        size: usize,
        executor: Executor,
        lease: Duration,
        count: u8,
    ) -> Result<ShardedStore, String> {
        if !matches!(name, "files" | "directories" | "cache") {
            return Err(format!("Invalid sharded store name {name}"));
        }
        match &self.0 {
            Root::Lmdb { path, .. } => {
                ShardedLmdb::new(path.join(name), size, executor, lease, count)
                    .map(ShardedStore::Lmdb)
            }
            Root::Heed(root) => {
                ShardedHeed::new(root, name, size, executor, lease, count).map(ShardedStore::Heed)
            }
        }
    }
}

#[derive(Debug, Clone)]
pub enum ShardedStore {
    Lmdb(ShardedLmdb),
    Heed(ShardedHeed),
}

impl ShardedStore {
    pub async fn overwrite_bytes(&self, fp: Fingerprint, bytes: Bytes) -> Result<(), String> {
        match self {
            Self::Lmdb(s) => s.overwrite_bytes(fp, bytes).await,
            Self::Heed(s) => s.overwrite_bytes(fp, bytes).await,
        }
    }

    pub(crate) async fn store_bytes_batch_renewing_leases(
        &self,
        items: Vec<(Fingerprint, Bytes)>,
    ) -> Result<(), String> {
        match self {
            Self::Lmdb(s) => s.store_bytes_batch_renewing_leases(items).await,
            Self::Heed(s) => s.store_bytes_batch(items, true, true).await,
        }
    }

    pub(crate) fn compact(&self) -> Result<(), String> {
        match self {
            Self::Lmdb(s) => s.compact(),
            Self::Heed(s) => s.compact(),
        }
    }
}
#[async_trait]
impl UnderlyingByteStore for ShardedLmdb {
    async fn exists_batch(
        &self,
        fingerprints: Vec<Fingerprint>,
    ) -> Result<HashSet<Fingerprint>, String> {
        self.exists_batch(fingerprints).await
    }

    async fn lease(&self, fingerprint: Fingerprint) -> Result<(), String> {
        self.lease(fingerprint).await
    }

    async fn remove(&self, fingerprint: Fingerprint) -> Result<bool, String> {
        self.remove(fingerprint).await
    }

    async fn store_bytes_batch(
        &self,
        items: Vec<(Fingerprint, Bytes)>,
        initial_lease: bool,
    ) -> Result<(), String> {
        self.store_bytes_batch(items, initial_lease).await
    }
    async fn store(
        &self,
        initial_lease: bool,
        src_is_immutable: bool,
        expected_digest: Digest,
        _file_source: &FileSource,
        src: PathBuf,
    ) -> Result<(), String> {
        self.store(
            initial_lease,
            src_is_immutable,
            expected_digest,
            move || {
                // NB: This file access is bounded by the number of blocking threads on the runtime, and
                // so we don't bother to acquire against the file handle limit in this case.
                std::fs::File::open(&src)
            },
        )
        .await
    }

    async fn load_bytes_with<
        T: Send + 'static,
        F: FnMut(&[u8]) -> Result<T, String> + Send + Sync + 'static,
    >(
        &self,
        fingerprint: Fingerprint,
        f: F,
    ) -> Result<Option<T>, String> {
        self.load_bytes_with(fingerprint, f).await
    }

    async fn aged_fingerprints(&self) -> Result<Vec<AgedFingerprint>, String> {
        self.all_fingerprints().await
    }
}

#[async_trait]
impl UnderlyingByteStore for ShardedHeed {
    async fn exists_batch(
        &self,
        fingerprints: Vec<Fingerprint>,
    ) -> Result<HashSet<Fingerprint>, String> {
        self.exists_batch(fingerprints).await
    }

    async fn lease(&self, fingerprint: Fingerprint) -> Result<(), String> {
        self.lease(fingerprint).await
    }

    async fn remove(&self, fingerprint: Fingerprint) -> Result<bool, String> {
        self.remove(fingerprint).await
    }

    async fn store_bytes_batch(
        &self,
        items: Vec<(Fingerprint, Bytes)>,
        initial_lease: bool,
    ) -> Result<(), String> {
        self.store_bytes_batch(items, initial_lease, false).await
    }
    async fn store(
        &self,
        initial_lease: bool,
        src_is_immutable: bool,
        expected_digest: Digest,
        _file_source: &FileSource,
        src: PathBuf,
    ) -> Result<(), String> {
        self.store_file(initial_lease, src_is_immutable, expected_digest, src)
            .await
    }

    async fn load_bytes_with<
        T: Send + 'static,
        F: FnMut(&[u8]) -> Result<T, String> + Send + Sync + 'static,
    >(
        &self,
        fingerprint: Fingerprint,
        f: F,
    ) -> Result<Option<T>, String> {
        self.load_bytes_with(fingerprint, f).await
    }

    async fn aged_fingerprints(&self) -> Result<Vec<AgedFingerprint>, String> {
        self.all_fingerprints().await
    }
}

#[async_trait]
impl UnderlyingByteStore for ShardedStore {
    async fn exists_batch(
        &self,
        fingerprints: Vec<Fingerprint>,
    ) -> Result<HashSet<Fingerprint>, String> {
        match self {
            Self::Lmdb(s) => UnderlyingByteStore::exists_batch(s, fingerprints).await,
            Self::Heed(s) => UnderlyingByteStore::exists_batch(s, fingerprints).await,
        }
    }

    async fn lease(&self, fingerprint: Fingerprint) -> Result<(), String> {
        match self {
            Self::Lmdb(s) => UnderlyingByteStore::lease(s, fingerprint).await,
            Self::Heed(s) => UnderlyingByteStore::lease(s, fingerprint).await,
        }
    }

    async fn remove(&self, fingerprint: Fingerprint) -> Result<bool, String> {
        match self {
            Self::Lmdb(s) => UnderlyingByteStore::remove(s, fingerprint).await,
            Self::Heed(s) => UnderlyingByteStore::remove(s, fingerprint).await,
        }
    }

    async fn store_bytes_batch(
        &self,
        items: Vec<(Fingerprint, Bytes)>,
        initial_lease: bool,
    ) -> Result<(), String> {
        match self {
            Self::Lmdb(s) => UnderlyingByteStore::store_bytes_batch(s, items, initial_lease).await,
            Self::Heed(s) => UnderlyingByteStore::store_bytes_batch(s, items, initial_lease).await,
        }
    }
    async fn store(
        &self,
        initial_lease: bool,
        src_is_immutable: bool,
        expected_digest: Digest,
        file_source: &FileSource,
        src: PathBuf,
    ) -> Result<(), String> {
        match self {
            Self::Lmdb(s) => {
                UnderlyingByteStore::store(
                    s,
                    initial_lease,
                    src_is_immutable,
                    expected_digest,
                    file_source,
                    src,
                )
                .await
            }
            Self::Heed(s) => {
                UnderlyingByteStore::store(
                    s,
                    initial_lease,
                    src_is_immutable,
                    expected_digest,
                    file_source,
                    src,
                )
                .await
            }
        }
    }

    async fn load_bytes_with<
        T: Send + 'static,
        F: FnMut(&[u8]) -> Result<T, String> + Send + Sync + 'static,
    >(
        &self,
        fingerprint: Fingerprint,
        f: F,
    ) -> Result<Option<T>, String> {
        match self {
            Self::Lmdb(s) => UnderlyingByteStore::load_bytes_with(s, fingerprint, f).await,
            Self::Heed(s) => UnderlyingByteStore::load_bytes_with(s, fingerprint, f).await,
        }
    }

    async fn aged_fingerprints(&self) -> Result<Vec<AgedFingerprint>, String> {
        match self {
            Self::Lmdb(s) => s.all_fingerprints().await,
            Self::Heed(s) => s.all_fingerprints().await,
        }
    }
}
