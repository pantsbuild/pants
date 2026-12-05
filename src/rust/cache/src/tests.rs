// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

use super::*;

#[tokio::test]
async fn switching_backends_preserves_independent_overwrites() {
    let dir = tempfile::TempDir::new().unwrap();
    let open = |backend| {
        let root = LocalStoreRoot::open(dir.path(), backend, false).unwrap();
        PersistentCache::with_root(&root, 4 << 20, Executor::new(), Duration::from_secs(60), 1)
            .unwrap()
    };
    let key = CacheKey::default();
    let legacy = open(LocalStoreBackend::Lmdb);
    legacy
        .store(&key, Bytes::from_static(b"legacy"))
        .await
        .unwrap();
    let heed = open(LocalStoreBackend::Heed);
    assert_eq!(heed.load(&key).await.unwrap(), None);
    for value in ["initial", "replacement"] {
        heed.store(&key, Bytes::from_static(value.as_bytes()))
            .await
            .unwrap();
    }
    drop(heed);
    assert_eq!(
        open(LocalStoreBackend::Heed)
            .load(&key)
            .await
            .unwrap()
            .unwrap(),
        Bytes::from_static(b"replacement")
    );
    assert_eq!(
        open(LocalStoreBackend::Lmdb)
            .load(&key)
            .await
            .unwrap()
            .unwrap(),
        Bytes::from_static(b"legacy")
    );
}
