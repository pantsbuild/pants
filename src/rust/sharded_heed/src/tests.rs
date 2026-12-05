// Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

use super::*;
use std::path::Path;
use std::process::Command;
use tempfile::TempDir;

pub(super) fn interrupt(phase: &str) {
    if std::env::var("HEED_TEST_INTERRUPT").as_deref() == Ok(phase) {
        std::process::exit(81);
    }
}

fn open(path: &Path, compact: bool) -> ShardedHeed {
    let root = HeedRoot::open(path, compact).unwrap();
    ShardedHeed::new(
        &root,
        "files",
        8 << 20,
        Executor::new(),
        Duration::from_secs(3600),
        2,
    )
    .unwrap()
}

async fn put(s: &ShardedHeed, bytes: Bytes) {
    s.store_bytes_batch(vec![(Digest::of_bytes(&bytes).hash, bytes)], true, false)
        .await
        .unwrap();
}

async fn check(s: &ShardedHeed, bytes: Bytes) {
    let fp = Digest::of_bytes(&bytes).hash;
    assert_eq!(
        s.load_bytes_with(fp, |v| Ok(Bytes::copy_from_slice(v)))
            .await
            .unwrap(),
        Some(bytes)
    );
    assert_eq!(
        s.all_fingerprints()
            .await
            .unwrap()
            .iter()
            .find(|v| v.fingerprint == fp)
            .unwrap()
            .expired_seconds_ago,
        0
    );
}

fn child(path: &Path, mode: &str) -> Command {
    let mut cmd = Command::new(std::env::current_exe().unwrap());
    cmd.args(["--exact", "tests::worker", "--nocapture"])
        .env("HEED_TEST_PATH", path)
        .env("HEED_TEST_MODE", mode);
    cmd
}

#[tokio::test]
async fn worker() {
    let Some(path) = std::env::var_os("HEED_TEST_PATH") else {
        return;
    };
    let path = Path::new(&path);
    let mode = std::env::var("HEED_TEST_MODE").unwrap();
    match mode.as_str() {
        "compact" => open(path, true).compact().unwrap(),
        "busy" => assert!(
            HeedRoot::open(path, true)
                .unwrap_err()
                .contains("store busy")
        ),
        "verify" => {
            let store = open(path, false);
            check(&store, Bytes::from_static(b"retained")).await;
            put(&store, Bytes::from_static(b"after restart")).await;
        }
        writer => {
            let store = open(path, false);
            for i in 0..64 {
                put(&store, Bytes::from(format!("{writer}-{i}"))).await;
            }
        }
    }
}

#[tokio::test]
async fn compact_recovery() {
    for phase in ["copied", "closed", "renamed", "synced"] {
        let dir = TempDir::new().unwrap();
        let s = open(dir.path(), false);
        put(&s, Bytes::from_static(b"retained")).await;
        drop(s);
        let status = child(dir.path(), "compact")
            .env("HEED_TEST_INTERRUPT", phase)
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(81), "{phase}");
        assert!(child(dir.path(), "verify").status().unwrap().success());
        assert!(child(dir.path(), "compact").status().unwrap().success());
        let reopened = open(dir.path(), false);
        check(&reopened, Bytes::from_static(b"after restart")).await;
        check(&reopened, Bytes::from_static(b"retained")).await;
        for index in ["0", "1"] {
            assert!(
                !dir.path()
                    .join("heed/files")
                    .join(index)
                    .join("data.compacting")
                    .exists()
            );
        }
    }
}

#[tokio::test]
async fn concurrent_processes_and_busy_compaction() {
    let dir = TempDir::new().unwrap();
    let s = open(dir.path(), false);
    let alias = open(dir.path(), false);
    let mut writers: Vec<_> = (0..3)
        .map(|i| child(dir.path(), &i.to_string()).spawn().unwrap())
        .collect();
    assert!(child(dir.path(), "busy").status().unwrap().success());
    for w in &mut writers {
        assert!(w.wait().unwrap().success());
    }
    for i in 0..3 {
        for n in 0..64 {
            check(&s, Bytes::from(format!("{i}-{n}"))).await;
        }
    }
    drop(s);
    assert!(
        HeedRoot::open(dir.path(), true)
            .unwrap_err()
            .contains("store busy")
    );
    drop(alias);
    open(dir.path(), true).compact().unwrap();
}

#[tokio::test]
async fn writes_leases_and_map_full() {
    let dir = TempDir::new().unwrap();
    let store = open(dir.path(), false);
    let a = Bytes::from_static(b"one");
    let fp = Digest::of_bytes(&a).hash;
    store
        .store_bytes_batch(vec![(fp, a.clone())], false, false)
        .await
        .unwrap();
    store
        .store_bytes_batch(vec![(fp, Bytes::from_static(b"two"))], true, false)
        .await
        .unwrap();
    assert!(store.all_fingerprints().await.unwrap()[0].expired_seconds_ago > 0);
    store
        .store_bytes_batch(vec![(fp, Bytes::from_static(b"two"))], true, true)
        .await
        .unwrap();
    check(&store, a).await;
    let err = store
        .store_bytes_batch(
            vec![(
                Digest::of_bytes(b"large").hash,
                Bytes::from(vec![1; 8 << 20]),
            )],
            false,
            false,
        )
        .await
        .unwrap_err();
    assert!(err.to_lowercase().contains("map_full"), "{err}");
    assert!(store.remove(fp).await.unwrap());
    assert!(!store.remove(fp).await.unwrap());
    store.lease(fp).await.unwrap();
    assert!(store.exists_batch(vec![fp]).await.unwrap().is_empty());
}

#[test]
fn rejects_aliases_before_opening_databases() {
    use std::os::unix::fs::symlink;
    let temp = TempDir::new().unwrap();
    let path = temp.path();
    std::fs::create_dir(path.join("files")).unwrap();
    symlink(path.join("files"), path.join("heed")).unwrap();
    assert!(HeedRoot::open(path, false).is_err());
    assert_eq!(std::fs::read_dir(path.join("files")).unwrap().count(), 0);
    std::fs::remove_file(path.join("heed")).unwrap();
    drop(HeedRoot::open(path, false).unwrap());
    symlink(path.join("files"), path.join("heed/files")).unwrap();
    assert!(HeedRoot::open(path, false).is_err());
    assert!(HeedRoot::guard_legacy(&path.join("heed")).is_err());
    let alias = path.join("alias");
    symlink(path.join("heed"), &alias).unwrap();
    assert!(HeedRoot::guard_legacy(&alias).is_err());
}

#[tokio::test]
async fn one_process_can_exceed_lmdb_default_reader_limit() {
    let dir = TempDir::new().unwrap();
    let store = open(dir.path(), false);
    store.shards[0]
        .with(|db| {
            let readers = (0..256)
                .map(|_| db.env.read_txn())
                .collect::<heed::Result<Vec<_>>>()?;
            assert_eq!(readers.len(), 256);
            Ok(())
        })
        .unwrap();
}

#[test]
fn child_rejects_inherited_store_before_locking_registry() {
    let dir = TempDir::new().unwrap();
    let _parent = HeedRoot::open(dir.path(), false).unwrap();
    // The child tests only the PID guard and exits without running inherited destructors.
    match unsafe { libc::fork() } {
        0 => unsafe { libc::_exit(i32::from(root::check_process().is_ok())) },
        pid => {
            assert!(pid > 0);
            let mut status = 0;
            assert_eq!(unsafe { libc::waitpid(pid, &mut status, 0) }, pid);
            assert!(libc::WIFEXITED(status) && libc::WEXITSTATUS(status) == 0);
        }
    }
}
