// Copyright 2022 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).
use crate::local::ByteStore;
use crate::{EntryType, LocalOptions, ShrinkBehavior};

use std::collections::HashSet;
use std::io::Write;
use std::path::Path;
use std::time::{Duration, SystemTime};

use bytes::{BufMut, Bytes, BytesMut};
use hashing::{Digest, Fingerprint};
use tempfile::{NamedTempFile, TempDir};
use testutil::data::{TestData, TestDirectory};
use tokio::time::sleep;
use walkdir::WalkDir;

async fn assert_store_bytes(
    store: ByteStore,
    entry_type: EntryType,
    bytes: Bytes,
    expected_digest: Digest,
) {
    let mut file = NamedTempFile::new().unwrap();
    file.write_all(&bytes).unwrap();
    file.flush().unwrap();

    let digest = store
        .store(entry_type, false, true, file.path().to_owned())
        .await
        .unwrap();

    assert_eq!(expected_digest, digest);
}

#[tokio::test]
async fn save_file() {
    let dir = TempDir::new().unwrap();

    let testdata = TestData::roland();
    assert_store_bytes(
        new_store(dir.path()),
        EntryType::File,
        testdata.bytes(),
        testdata.digest(),
    )
    .await;
}

#[tokio::test]
async fn save_file_is_idempotent() {
    let dir = TempDir::new().unwrap();

    let testdata = TestData::roland();
    assert_store_bytes(
        new_store(dir.path()),
        EntryType::File,
        testdata.bytes(),
        testdata.digest(),
    )
    .await;
    assert_store_bytes(
        new_store(dir.path()),
        EntryType::File,
        testdata.bytes(),
        testdata.digest(),
    )
    .await;
}

#[tokio::test]
async fn roundtrip_file() {
    let testdata = TestData::roland();
    let dir = TempDir::new().unwrap();

    let store = new_store(dir.path());
    let hash = prime_store_with_file_bytes(&store, testdata.bytes()).await;
    assert_eq!(
        load_file_bytes(&store, hash).await,
        Ok(Some(testdata.bytes()))
    );
}

#[tokio::test]
async fn missing_file() {
    let dir = TempDir::new().unwrap();
    assert_eq!(
        load_file_bytes(&new_store(dir.path()), TestData::roland().digest()).await,
        Ok(None)
    );
}

#[tokio::test]
async fn record_and_load_directory_proto() {
    let dir = TempDir::new().unwrap();
    let testdir = TestDirectory::containing_roland();

    assert_store_bytes(
        new_store(dir.path()),
        EntryType::Directory,
        testdir.bytes(),
        testdir.digest(),
    )
    .await;

    assert_eq!(
        load_directory_proto_bytes(&new_store(dir.path()), testdir.digest()).await,
        Ok(Some(testdir.bytes()))
    );
}

#[tokio::test]
async fn missing_directory() {
    let dir = TempDir::new().unwrap();
    let testdir = TestDirectory::containing_roland();

    assert_eq!(
        load_directory_proto_bytes(&new_store(dir.path()), testdir.digest()).await,
        Ok(None)
    );
}

#[tokio::test]
async fn file_is_not_directory_proto() {
    let dir = TempDir::new().unwrap();
    let testdata = TestData::roland();

    assert_store_bytes(
        new_store(dir.path()),
        EntryType::File,
        testdata.bytes(),
        testdata.digest(),
    )
    .await;

    assert_eq!(
        load_directory_proto_bytes(&new_store(dir.path()), testdata.digest()).await,
        Ok(None)
    );
}

#[tokio::test]
async fn garbage_collect_nothing_to_do() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let bytes = Bytes::from("0123456789");
    let fingerprint = Fingerprint::from_hex_string(
        "84d89877f0d4041efb6bf91a16f0248f2fd573e6af05c19f96bedb9f882f7882",
    )
    .unwrap();
    let digest = Digest::new(fingerprint, 10);

    store
        .store_bytes(EntryType::File, fingerprint, bytes.clone(), false)
        .await
        .expect("Error storing");
    store
        .shrink(10, ShrinkBehavior::Fast)
        .await
        .expect("Error shrinking");
    assert_eq!(
        load_bytes(&store, EntryType::File, digest).await,
        Ok(Some(bytes))
    );
}

#[tokio::test]
async fn garbage_collect_nothing_to_do_with_lease() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let bytes = Bytes::from("0123456789");
    let file_fingerprint = Fingerprint::from_hex_string(
        "84d89877f0d4041efb6bf91a16f0248f2fd573e6af05c19f96bedb9f882f7882",
    )
    .unwrap();
    let file_digest = Digest::new(file_fingerprint, 10);
    store
        .store_bytes(EntryType::File, file_fingerprint, bytes.clone(), false)
        .await
        .expect("Error storing");
    store
        .lease_all(vec![(file_digest, EntryType::File)].into_iter())
        .await
        .expect("Error leasing");
    store
        .shrink(10, ShrinkBehavior::Fast)
        .await
        .expect("Error shrinking");
    assert_eq!(
        load_bytes(&store, EntryType::File, file_digest).await,
        Ok(Some(bytes))
    );
}

#[tokio::test]
async fn garbage_collect_expired() {
    tokio::join!(
        check_expired_lease(crate::LocalStoreBackend::Lmdb),
        check_expired_lease(crate::LocalStoreBackend::Heed)
    );
}

async fn check_expired_lease(backend: crate::LocalStoreBackend) {
    let lease_time = Duration::from_secs(1);
    let dir = TempDir::new().unwrap();
    let store = ByteStore::new_with_options(
        task_executor::Executor::new(),
        dir.path(),
        LocalOptions {
            backend,
            lease_time,
            ..Default::default()
        },
    )
    .unwrap();
    let bytes = Bytes::from("0123456789");
    let file_fingerprint = Fingerprint::from_hex_string(
        "84d89877f0d4041efb6bf91a16f0248f2fd573e6af05c19f96bedb9f882f7882",
    )
    .unwrap();
    let file_len = 10;
    let file_digest = Digest::new(file_fingerprint, file_len);

    // Store something (in a store with a shortened lease). Confirm that it hasn't immediately
    // expired, and then wait for it to expire.
    store
        .store_bytes(EntryType::File, file_fingerprint, bytes.clone(), true)
        .await
        .expect("Error storing");
    assert_eq!(
        file_len,
        store
            .shrink(0, ShrinkBehavior::Fast)
            .await
            .expect("Error shrinking"),
    );
    assert_eq!(
        load_bytes(&store, EntryType::File, file_digest).await,
        Ok(Some(bytes))
    );

    // Wait for it to expire.
    sleep(lease_time * 2).await;
    assert_eq!(
        0,
        store
            .shrink(0, ShrinkBehavior::Fast)
            .await
            .expect("Should have cleared expired lease")
    );
}

#[tokio::test]
async fn garbage_collect_remove_one_of_two_files_no_leases() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let bytes_1 = Bytes::from("0123456789");
    let fingerprint_1 = Fingerprint::from_hex_string(
        "84d89877f0d4041efb6bf91a16f0248f2fd573e6af05c19f96bedb9f882f7882",
    )
    .unwrap();
    let digest_1 = Digest::new(fingerprint_1, 10);
    let bytes_2 = Bytes::from("9876543210");
    let fingerprint_2 = Fingerprint::from_hex_string(
        "7619ee8cea49187f309616e30ecf54be072259b43760f1f550a644945d5572f2",
    )
    .unwrap();
    let digest_2 = Digest::new(fingerprint_2, 10);
    store
        .store_bytes(EntryType::File, fingerprint_1, bytes_1.clone(), false)
        .await
        .expect("Error storing");
    store
        .store_bytes(EntryType::File, fingerprint_2, bytes_2.clone(), false)
        .await
        .expect("Error storing");
    store
        .shrink(10, ShrinkBehavior::Fast)
        .await
        .expect("Error shrinking");
    let mut entries = Vec::new();
    entries.push(
        load_bytes(&store, EntryType::File, digest_1)
            .await
            .expect("Error loading bytes"),
    );
    entries.push(
        load_bytes(&store, EntryType::File, digest_2)
            .await
            .expect("Error loading bytes"),
    );
    assert_eq!(
        1,
        entries.iter().filter(|maybe| maybe.is_some()).count(),
        "Want one Some but got: {entries:?}"
    );
}

#[tokio::test]
async fn garbage_collect_remove_both_files_no_leases() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let bytes_1 = Bytes::from("0123456789");
    let fingerprint_1 = Fingerprint::from_hex_string(
        "84d89877f0d4041efb6bf91a16f0248f2fd573e6af05c19f96bedb9f882f7882",
    )
    .unwrap();
    let digest_1 = Digest::new(fingerprint_1, 10);
    let bytes_2 = Bytes::from("9876543210");
    let fingerprint_2 = Fingerprint::from_hex_string(
        "7619ee8cea49187f309616e30ecf54be072259b43760f1f550a644945d5572f2",
    )
    .unwrap();
    let digest_2 = Digest::new(fingerprint_2, 10);
    store
        .store_bytes(EntryType::File, fingerprint_1, bytes_1.clone(), false)
        .await
        .expect("Error storing");
    store
        .store_bytes(EntryType::File, fingerprint_2, bytes_2.clone(), false)
        .await
        .expect("Error storing");
    store
        .shrink(1, ShrinkBehavior::Fast)
        .await
        .expect("Error shrinking");
    assert_eq!(
        load_bytes(&store, EntryType::File, digest_1).await,
        Ok(None),
        "Should have garbage collected {fingerprint_1:?}"
    );
    assert_eq!(
        load_bytes(&store, EntryType::File, digest_2).await,
        Ok(None),
        "Should have garbage collected {fingerprint_2:?}"
    );
}

#[tokio::test]
async fn garbage_collect_remove_one_of_two_directories_no_leases() {
    let dir = TempDir::new().unwrap();

    let testdir = TestDirectory::containing_roland();
    let other_testdir = TestDirectory::containing_dnalor();

    let store = new_store(dir.path());
    store
        .store_bytes(
            EntryType::Directory,
            testdir.fingerprint(),
            testdir.bytes(),
            false,
        )
        .await
        .expect("Error storing");
    store
        .store_bytes(
            EntryType::Directory,
            other_testdir.fingerprint(),
            other_testdir.bytes(),
            false,
        )
        .await
        .expect("Error storing");
    store
        .shrink(84, ShrinkBehavior::Fast)
        .await
        .expect("Error shrinking");
    let mut entries = Vec::new();
    entries.push(
        load_bytes(&store, EntryType::Directory, testdir.digest())
            .await
            .expect("Error loading bytes"),
    );
    entries.push(
        load_bytes(&store, EntryType::Directory, other_testdir.digest())
            .await
            .expect("Error loading bytes"),
    );
    assert_eq!(
        1,
        entries.iter().filter(|maybe| maybe.is_some()).count(),
        "Want one Some but got: {entries:?}"
    );
}

#[tokio::test]
async fn garbage_collect_remove_file_with_leased_directory() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());

    let testdir = TestDirectory::containing_roland();
    let testdata = TestData::forty_chars();

    store
        .store_bytes(
            EntryType::Directory,
            testdir.fingerprint(),
            testdir.bytes(),
            true,
        )
        .await
        .expect("Error storing");

    store
        .store_bytes(
            EntryType::File,
            testdata.fingerprint(),
            testdata.bytes(),
            false,
        )
        .await
        .expect("Error storing");

    store
        .shrink(80, ShrinkBehavior::Fast)
        .await
        .expect("Error shrinking");

    assert_eq!(
        load_bytes(&store, EntryType::File, testdata.digest()).await,
        Ok(None),
        "File was present when it should've been garbage collected"
    );
    assert_eq!(
        load_bytes(&store, EntryType::Directory, testdir.digest()).await,
        Ok(Some(testdir.bytes())),
        "Directory was missing despite lease"
    );
}

#[tokio::test]
async fn garbage_collect_remove_file_while_leased_file() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());

    let testdir = TestDirectory::containing_roland();

    store
        .store_bytes(
            EntryType::Directory,
            testdir.fingerprint(),
            testdir.bytes(),
            false,
        )
        .await
        .expect("Error storing");
    let forty_chars = TestData::forty_chars();
    store
        .store_bytes(
            EntryType::File,
            forty_chars.fingerprint(),
            forty_chars.bytes(),
            true,
        )
        .await
        .expect("Error storing");

    store
        .shrink(80, ShrinkBehavior::Fast)
        .await
        .expect("Error shrinking");

    assert_eq!(
        load_bytes(&store, EntryType::File, forty_chars.digest()).await,
        Ok(Some(forty_chars.bytes())),
        "File was missing despite lease"
    );
    assert_eq!(
        load_bytes(&store, EntryType::Directory, testdir.digest()).await,
        Ok(None),
        "Directory was present when it should've been garbage collected"
    );
}

#[tokio::test]
async fn garbage_collect_fail_because_too_many_leases() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());

    let testdir = TestDirectory::containing_roland();
    let forty_chars = TestData::forty_chars();
    let roland = TestData::roland();

    store
        .store_bytes(
            EntryType::Directory,
            testdir.fingerprint(),
            testdir.bytes(),
            true,
        )
        .await
        .expect("Error storing");
    store
        .store_bytes(
            EntryType::File,
            forty_chars.fingerprint(),
            forty_chars.bytes(),
            true,
        )
        .await
        .expect("Error storing");
    store
        .store_bytes(EntryType::File, roland.fingerprint(), roland.bytes(), false)
        .await
        .expect("Error storing");

    assert_eq!(store.shrink(80, ShrinkBehavior::Fast).await, Ok(164));

    assert_eq!(
        load_bytes(&store, EntryType::File, forty_chars.digest()).await,
        Ok(Some(forty_chars.bytes())),
        "Leased file should still be present"
    );
    assert_eq!(
        load_bytes(&store, EntryType::Directory, testdir.digest()).await,
        Ok(Some(testdir.bytes())),
        "Leased directory should still be present"
    );
    // Whether the unleased file is present is undefined.
}

async fn write_256kb(store: &ByteStore, byte: u8) {
    let mut bytes = BytesMut::with_capacity(256 * 1024);
    for _ in 0..256 * 1024 {
        bytes.put_u8(byte);
    }
    let fingerprint = Digest::of_bytes(&bytes).hash;
    store
        .store_bytes(EntryType::File, fingerprint, bytes.freeze(), false)
        .await
        .expect("Error storing");
}

#[tokio::test]
async fn garbage_collect_and_compact() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());

    write_256kb(&store, b'0').await;
    write_256kb(&store, b'1').await;
    write_256kb(&store, b'2').await;
    write_256kb(&store, b'3').await;
    write_256kb(&store, b'4').await;
    write_256kb(&store, b'5').await;
    write_256kb(&store, b'6').await;
    write_256kb(&store, b'7').await;

    let initial_size = get_directory_size(dir.path());
    assert!(
        initial_size >= 2 * 1024 * 1024,
        "Expect size to be at least 2MB but was {initial_size}"
    );

    store
        .shrink(1024 * 1024, ShrinkBehavior::Compact)
        .await
        .expect("Error shrinking");

    // How much shrinkage we can expect varies between OS versions. This currently works
    // on all platforms we test on, and lets us establish that shrink() is doing... something.
    // However future OS updates may cause this test to fail and these will need to be adjusted.
    let max_expected_shrunk_size = initial_size * 3 / 4;
    let size = get_directory_size(dir.path());
    assert!(
        size < max_expected_shrunk_size,
        "Expect size to be less than {max_expected_shrunk_size} but was {size}"
    );
}

async fn write_1mb(store: &ByteStore, byte: u8) -> Digest {
    let mut bytes = BytesMut::with_capacity(1024 * 1024);
    for _ in 0..1024 * 1024 {
        bytes.put_u8(byte);
    }
    let digest = Digest::of_bytes(&bytes);
    store
        .store_bytes(EntryType::File, digest.hash, bytes.freeze(), false)
        .await
        .expect("Error storing");
    digest
}

#[tokio::test]
async fn remove_big_file_and_store_again() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());

    let digest1 = write_1mb(&store, b'0').await;
    let digest2 = write_1mb(&store, b'1').await;

    let initial_size = get_directory_size(dir.path());
    assert!(
        initial_size >= 2 * 1024 * 1024,
        "Expect size to be at least 2MB but was {initial_size}"
    );

    store
        .remove(EntryType::File, digest1)
        .await
        .expect("Error removing");
    store
        .remove(EntryType::File, digest2)
        .await
        .expect("Error removing");

    // How much shrinkage we can expect varies between OS versions. This currently works
    // on all platforms we test on, and lets us establish that deletion is doing... something.
    // However future OS updates may cause this test to fail and these will need to be adjusted.
    let max_expected_shrunk_size = initial_size * 3 / 4;
    let size = get_directory_size(dir.path());
    assert!(
        size < max_expected_shrunk_size,
        "Expect size to be less than {max_expected_shrunk_size} but was {size}"
    );

    write_1mb(&store, b'0').await;
    write_1mb(&store, b'1').await;
    let size = get_directory_size(dir.path());
    assert!(
        size >= 2 * 1024 * 1024,
        "Expect size to be at least 2MB but was {size}"
    );
}

#[tokio::test]
async fn entry_type_for_file() {
    let testdata = TestData::roland();
    let testdir = TestDirectory::containing_roland();
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    store
        .store_bytes(
            EntryType::Directory,
            testdir.fingerprint(),
            testdir.bytes(),
            false,
        )
        .await
        .expect("Error storing");
    prime_store_with_file_bytes(&store, testdata.bytes()).await;
    assert_eq!(
        store.entry_type(testdata.fingerprint()).await,
        Ok(Some(EntryType::File))
    )
}

#[tokio::test]
async fn entry_type_for_directory() {
    let testdata = TestData::roland();
    let testdir = TestDirectory::containing_roland();
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    store
        .store_bytes(
            EntryType::Directory,
            testdir.fingerprint(),
            testdir.bytes(),
            false,
        )
        .await
        .expect("Error storing");
    prime_store_with_file_bytes(&store, testdata.bytes()).await;
    assert_eq!(
        store.entry_type(testdir.fingerprint()).await,
        Ok(Some(EntryType::Directory))
    )
}

#[tokio::test]
async fn entry_type_for_missing() {
    let testdata = TestData::roland();
    let testdir = TestDirectory::containing_roland();
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    store
        .store_bytes(
            EntryType::Directory,
            testdir.fingerprint(),
            testdir.bytes(),
            false,
        )
        .await
        .expect("Error storing");
    prime_store_with_file_bytes(&store, testdata.bytes()).await;
    assert_eq!(
        store
            .entry_type(TestDirectory::recursive().fingerprint())
            .await,
        Ok(None)
    )
}

#[tokio::test]
async fn empty_file_is_known() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let empty_file = TestData::empty();
    assert_eq!(
        store
            .load_bytes_with(EntryType::File, empty_file.digest(), |b| {
                Bytes::copy_from_slice(b)
            })
            .await,
        Ok(Some(empty_file.bytes())),
    )
}

#[tokio::test]
async fn empty_directory_is_known() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let empty_dir = TestDirectory::empty();
    assert_eq!(
        store
            .load_bytes_with(EntryType::Directory, empty_dir.digest(), |b| {
                Bytes::copy_from_slice(b)
            })
            .await,
        Ok(Some(empty_dir.bytes())),
    )
}

#[tokio::test]
async fn all_digests() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let digest1 = prime_store_with_file_bytes(&store, TestData::roland().bytes()).await;
    assert_eq!(Ok(vec![digest1]), store.all_digests(EntryType::File).await);
    let large_testdata = TestData::new("123456789".repeat(1000 * 512).as_str());
    let digest2 = prime_store_with_file_bytes(&store, large_testdata.bytes()).await;
    assert_eq!(
        vec![digest1, digest2].into_iter().collect::<HashSet<_>>(),
        store
            .all_digests(EntryType::File)
            .await
            .unwrap()
            .into_iter()
            .collect::<HashSet<_>>(),
    );
}

#[tokio::test]
async fn get_missing_digests() {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let small_testdata = TestData::roland();
    let large_testdata = TestData::new("123456789".repeat(1000 * 512).as_str());

    prime_store_with_file_bytes(&store, small_testdata.bytes()).await;
    prime_store_with_file_bytes(&store, large_testdata.bytes()).await;
    let missing = store
        .get_missing_digests(
            EntryType::File,
            HashSet::from([
                small_testdata.digest(),
                large_testdata.digest(),
                hashing::Digest::of_bytes("1".as_bytes()),
            ]),
        )
        .await
        .unwrap();
    assert_eq!(
        missing,
        HashSet::from([hashing::Digest::of_bytes("1".as_bytes())])
    )
}

async fn large_file_mtime_after_lease(file_age: Duration) -> (SystemTime, SystemTime) {
    let dir = TempDir::new().unwrap();
    let store = new_store(dir.path());
    let large_testdata = TestData::new("123456789".repeat(1000 * 512).as_str());
    let digest = prime_store_with_file_bytes(&store, large_testdata.bytes()).await;
    let path = WalkDir::new(dir.path())
        .into_iter()
        .map(|entry| entry.unwrap().into_path())
        .find(|path| path.file_name() == Some(digest.hash.to_hex().as_ref()))
        .expect("large file should be stored in the fsdb");
    let aged_mtime = SystemTime::now() - file_age;
    fs_set_times::set_mtime(&path, fs_set_times::SystemTimeSpec::Absolute(aged_mtime)).unwrap();

    store
        .lease_all(vec![(digest, EntryType::File)].into_iter())
        .await
        .expect("Error leasing");

    let mtime = std::fs::metadata(&path).unwrap().modified().unwrap();
    (aged_mtime, mtime)
}

#[tokio::test]
async fn lease_renews_large_file_with_less_than_half_left() {
    let (aged_mtime, mtime) = large_file_mtime_after_lease(Duration::from_secs(90 * 60)).await;
    assert!(mtime > aged_mtime);
}

#[tokio::test]
async fn lease_keeps_large_file_with_more_than_half_left() {
    let (aged_mtime, mtime) = large_file_mtime_after_lease(Duration::from_secs(30 * 60)).await;
    assert_eq!(mtime, aged_mtime);
}

pub fn new_store<P: AsRef<Path>>(dir: P) -> ByteStore {
    ByteStore::new(task_executor::Executor::new(), dir).unwrap()
}

pub async fn load_file_bytes(store: &ByteStore, digest: Digest) -> Result<Option<Bytes>, String> {
    load_bytes(store, EntryType::File, digest).await
}

pub async fn load_directory_proto_bytes(
    store: &ByteStore,
    digest: Digest,
) -> Result<Option<Bytes>, String> {
    load_bytes(store, EntryType::Directory, digest).await
}

pub async fn load_bytes(
    store: &ByteStore,
    entry_type: EntryType,
    digest: Digest,
) -> Result<Option<Bytes>, String> {
    store
        .load_bytes_with(entry_type, digest, Bytes::copy_from_slice)
        .await
}

async fn prime_store_with_file_bytes(store: &ByteStore, bytes: Bytes) -> Digest {
    let digest = Digest::of_bytes(&bytes);
    store
        .store_bytes(EntryType::File, digest.hash, bytes, false)
        .await
        .expect("Error storing file bytes");
    digest
}

fn get_directory_size(path: &Path) -> usize {
    let mut len: usize = 0;
    for entry in WalkDir::new(path) {
        let entry = entry.expect("Error walking directory");
        // LMDB lock files are a fixed size (proportional to the max readers), unrelated to the
        // amount of data stored.
        if entry.file_name() == "lock.mdb" {
            continue;
        }
        len += entry.metadata().expect("Error reading metadata").len() as usize;
    }
    len
}

#[tokio::test]
async fn switching_backend_isolates_content_and_restores_legacy_cache() {
    use crate::LocalStoreBackend::{Heed, Lmdb};
    let temp = TempDir::new().unwrap();
    let make = |backend| {
        ByteStore::new_with_options(
            task_executor::Executor::new(),
            temp.path(),
            LocalOptions {
                backend,
                shard_count: 2,
                ..Default::default()
            },
        )
        .unwrap()
    };
    let legacy = make(Lmdb);
    let heed = make(Heed);
    for (kind, len) in [
        (EntryType::Directory, 15),
        (EntryType::File, 19),
        (EntryType::File, 512 * 1024),
    ] {
        let a = Bytes::from(vec![1; len]);
        let b = Bytes::from(vec![2; len]);
        let digest = Digest::of_bytes(&a);
        let other = Digest::of_bytes(&b);
        legacy
            .store_bytes(kind, digest.hash, a.clone(), true)
            .await
            .unwrap();
        assert_eq!(load_bytes(&heed, kind, digest).await.unwrap(), None);
        heed.store_bytes(kind, other.hash, b.clone(), true)
            .await
            .unwrap();
        assert_eq!(load_bytes(&heed, kind, other).await.unwrap(), Some(b));
        assert_eq!(load_bytes(&make(Lmdb), kind, other).await.unwrap(), None);
        assert_eq!(
            load_bytes(&make(Lmdb), kind, digest).await.unwrap(),
            Some(a)
        );
    }
    assert!(ByteStore::new(task_executor::Executor::new(), temp.path().join("heed")).is_err());
}

#[tokio::test]
async fn busy_compaction_preserves_unleased_content() {
    use crate::{LocalStoreBackend, LocalStoreRoot};
    let temp = TempDir::new().unwrap();
    let store = ByteStore::new_with_options(
        task_executor::Executor::new(),
        temp.path(),
        LocalOptions {
            backend: LocalStoreBackend::Heed,
            ..Default::default()
        },
    )
    .unwrap();
    let bytes = Bytes::from_static(b"unleased");
    let digest = Digest::of_bytes(&bytes);
    store
        .store_bytes(EntryType::File, digest.hash, bytes.clone(), false)
        .await
        .unwrap();
    assert!(store.shrink(0, ShrinkBehavior::Compact).await.is_err());
    assert!(
        LocalStoreRoot::open(temp.path(), LocalStoreBackend::Heed, true)
            .unwrap_err()
            .contains("store busy")
    );
    assert_eq!(load_file_bytes(&store, digest).await.unwrap(), Some(bytes));
}

#[tokio::test]
async fn failed_heed_startup_preserves_legacy_store() {
    let temp = TempDir::new().unwrap();
    let legacy = new_store(temp.path());
    let data = Bytes::from_static(b"legacy");
    let digest = Digest::of_bytes(&data);
    legacy
        .store_bytes(EntryType::File, digest.hash, data.clone(), true)
        .await
        .unwrap();
    let options = || LocalOptions {
        backend: crate::LocalStoreBackend::Heed,
        shard_count: 1,
        ..Default::default()
    };
    let executor = task_executor::Executor::new();
    drop(ByteStore::new_with_options(executor.clone(), temp.path(), options()).unwrap());
    std::fs::write(
        temp.path().join("heed/files/0/data.mdb"),
        b"invalid database",
    )
    .unwrap();
    assert!(ByteStore::new_with_options(executor, temp.path(), options()).is_err());
    assert_eq!(
        load_file_bytes(&new_store(temp.path()), digest)
            .await
            .unwrap(),
        Some(data)
    );
}
