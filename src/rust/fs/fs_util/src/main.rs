// Copyright 2017 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).

#![type_length_limit = "1881109"]

use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::exit;
use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
use clap::{Arg, ArgAction, Command, value_parser};
use fs::{
    DirectoryDigest, GlobExpansionConjunction, GlobMatching, Permissions, PreparedPathGlobs,
    RelativePath, StrictGlobMatching, SymlinkBehavior,
};
use futures::FutureExt;
use futures::future::{self, BoxFuture};
use grpc_util::prost::MessageExt;
use grpc_util::tls::CertificateCheck;
use hashing::{Digest, Fingerprint};
use parking_lot::Mutex;
use protos::require_digest;
use serde_derive::Serialize;
use std::collections::{BTreeMap, BTreeSet};
use store::{
    RemoteProvider, RemoteStoreOptions, Snapshot, SnapshotOps, Store, StoreError,
    StoreFileByDigest, SubsetParams, UploadSummary,
};
use workunit_store::WorkunitStore;

#[derive(Debug)]
enum ExitCode {
    UnknownError = 1,
    NotFound = 2,
}

#[derive(Debug)]
struct ExitError(String, ExitCode);

impl From<StoreError> for ExitError {
    fn from(s: StoreError) -> Self {
        match s {
            md @ StoreError::MissingDigest { .. } => ExitError(md.to_string(), ExitCode::NotFound),
            StoreError::Unclassified(s) => ExitError(s, ExitCode::UnknownError),
        }
    }
}

impl From<String> for ExitError {
    fn from(s: String) -> Self {
        ExitError(s, ExitCode::UnknownError)
    }
}

#[derive(Serialize)]
struct SummaryWithDigest {
    digest: Digest,
    summary: Option<UploadSummary>,
}

#[tokio::main]
async fn main() {
    env_logger::init();
    let workunit_store = WorkunitStore::new(false, log::Level::Debug, true);
    workunit_store.init_thread_state(None);

    match execute(
    &Command::new("fs_util")
      .subcommand(Command::new("storage-licenses").about("Show license notices for the bundled heed storage backend."))
      .subcommand(
        Command::new("file")
          .subcommand(
            Command::new("cat")
              .about("Output the contents of a file by fingerprint.")
              .arg(Arg::new("fingerprint").required(true).num_args(1))
              .arg(
                Arg::new("size_bytes")
                .value_parser(value_parser!(usize))
                .required(true)
                .num_args(1)),
          )
          .subcommand(
            Command::new("save")
              .about(
                "Ingest a file by path, which allows it to be used in Directories/Snapshots. \
Outputs a fingerprint of its contents and its size in bytes, separated by a space.",
              )
              .arg(Arg::new("path").required(true).num_args(1))
              .arg(Arg::new("output-mode")
              .long("output-mode")
              .value_parser(["json", "simple"])
              .default_value("simple")
              .num_args(1).help(
                "Set to manipulate the way a report is displayed."
              )),
          ),
      )
      .subcommand(
        Command::new("directory")
          .subcommand(
            Command::new("materialize")
              .about(
                "Materialize a directory by fingerprint to the filesystem. \
Destination must not exist before this command is run.",
              )
              .arg(Arg::new("fingerprint").required(true).num_args(
                1,
              ))
              .arg(
                Arg::new("size_bytes")
                .value_parser(value_parser!(usize))
                .required(true)
                .num_args(1)
            )
              .arg(Arg::new("destination").required(true).num_args(1)),
          )
          .subcommand(
            Command::new("save")
              .about(
                "Ingest a directory recursively. Saves all files found therein and saves Directory \
protos for each directory found. Outputs a fingerprint of the canonical top-level Directory proto \
and the size of the serialized proto in bytes, separated by a space.",
              )
              .arg(
                Arg::new("globs")
                  .required(true)
                  .num_args(1)
                  .action(ArgAction::Append)
                  .help(
                    "globs matching the files and directories which should be included in the \
directory, relative to the root.",
                  ),
              )
                .arg(Arg::new("root").long("root").required(true).num_args(1).help(
                  "Root under which the globs live. The Directory proto produced will be relative \
to this directory.",
            ))
                .arg(
                    Arg::new("output-mode")
                    .long("output-mode")
                    .value_parser(["json", "simple"])
                    .default_value("simple")
                    .num_args(1).help(
                  "Set to manipulate the way a report is displayed."
                )),
          )
          .subcommand(
            Command::new("cat-proto")
              .about(
                "Output the bytes of a serialized Directory proto addressed by fingerprint.",
              )
              .arg(
                Arg::new("output-format")
                  .long("output-format")
                  .num_args(1)
                  .default_value("binary")
                  .value_parser(
                    ["binary", "recursive-file-list", "recursive-file-list-with-digests", "text"]),
              )
              .arg(
                Arg::new("child-dir")
                    .long("child-dir")
                    .num_args(1)
                    .help("Relative path of child Directory inside the Directory represented by the digest to navigate to before operating.")
              )
              .arg(Arg::new("fingerprint").required(true).num_args(
                1,
              ))
              .arg(
                Arg::new("size_bytes")
                .value_parser(value_parser!(usize))
                .required(true).num_args(1)),
          ),
      )
      .subcommand(
        Command::new("tree")
            .about("Operate on REAPI Tree protos.")
            .subcommand(
              Command::new("materialize")
                  .about(
                    "Materialize an REAPI Tree by fingerprint to the filesystem. \
Destination must not exist before this command is run.",
                  )
                  .arg(Arg::new("fingerprint").required(true).num_args(
                    1,
                  ))
                  .arg(
                    Arg::new("size_bytes")
                    .value_parser(value_parser!(usize))
                    .required(true)
                    .num_args(1))
                  .arg(Arg::new("destination").required(true).num_args(
                    1,
                  )),
            )
      )
      .subcommand(
        Command::new("cat")
          .about(
            "Output the contents of a file or Directory proto addressed by fingerprint.",
          )
          .arg(Arg::new("fingerprint").required(true).num_args(
            1,
          ))
          .arg(
            Arg::new("size_bytes")
            .value_parser(value_parser!(usize))
            .required(true)
            .num_args(1)),
      )
        .subcommand(
          Command::new("directories")
              .subcommand(Command::new("list"))
              .about("List all directory digests known in the local store")
        )
        .subcommand(
          Command::new("gc")
              .about("Garbage collect the on-disk store. Note that after running this command, any processes with an open store (e.g. a pantsd) may need to re-initialize their store. Heed compaction requires exclusive access and returns a busy error while the store is in use.")
              .arg(
                Arg::new("target-size-bytes")
                    .value_parser(value_parser!(usize))
                    .num_args(1)
                    .long("target-size-bytes")
                    .required(true),
              )
        )
      .arg(
        Arg::new("local-store-backend").long("local-store-backend")
          .value_parser(clap::value_parser!(store::LocalStoreBackend)).default_value("lmdb")
      )
      .arg(
        Arg::new("local-store-path")
          .num_args(1)
          .long("local-store-path")
          .required(false),
      )
        .arg(
          Arg::new("server-address")
              .num_args(1)
              .long("server-address")
              .required(false)
        )
        .arg(
          Arg::new("root-ca-cert-file")
              .help("Path to file containing root certificate authority certificates. If not set, TLS will not be used when connecting to the remote.")
              .num_args(1)
              .long("root-ca-cert-file")
              .required(false)
        )
        .arg(
          Arg::new("header")
              .help("Header to add when sending gRPC requests. Format: name=value")
              .num_args(1)
              .action(ArgAction::Append)
              .long("header")
              .required(false)
        )
        .arg(
          Arg::new("oauth-bearer-token-file")
              .help("Path to file containing oauth bearer token. If not set, no authorization will be provided to remote servers.")
              .num_args(1)
              .long("oauth-bearer-token-file")
              .required(false)
        )
        .arg(
          Arg::new("mtls-client-certificate-chain-path")
              .help("Path to certificate chain to use when using mTLS.")
              .num_args(1)
              .long("mtls-client-certificate-chain-path")
              .required(false)
        )
        .arg(
          Arg::new("mtls-client-key-path")
              .help("Path to private key to use when using mTLS.")
              .num_args(1)
              .long("mtls-client-key-path")
              .required(false)
        )
        .arg(
          Arg::new("dangerously-ignore-certificates")
              .help("Ignore invalid certificates when using a remote CAS.")
              .num_args(1)
              .long("dangerously-ignore-certificates")
        )
        .arg(Arg::new("remote-instance-name")
            .num_args(1)
                 .long("remote-instance-name")
                 .required(false))
        .arg(
          Arg::new("chunk-bytes")
              .help("Number of bytes to include per-chunk when uploading bytes. grpc imposes a hard message-size limit of around 4MB.")
              .value_parser(value_parser!(usize))
              .num_args(1)
              .long("chunk-bytes")
              .required(false)
              .default_value(format!("{}", 3 * 1024 * 1024))
        )
        .arg(
          Arg::new("rpc-attempts")
              .help("Number of times to attempt any RPC before giving up.")
              .value_parser(value_parser!(usize))
              .num_args(1)
              .long("rpc-attempts")
              .required(false)
              .default_value("3")
        )
        .arg(
          Arg::new("rpc-concurrency-limit")
              .help("Maximum concurrenct RPCs to the service.")
              .value_parser(value_parser!(usize))
              .num_args(1)
              .long("rpc-concurrency-limit")
              .required(false)
              .default_value("128")
        )
        .arg(
          Arg::new("batch-api-size-limit")
               .help("Maximum total size of blobs allowed to be sent in a single batch API call to the remote store.")
               .value_parser(value_parser!(usize))
               .num_args(1)
               .long("batch-api-size-limit")
               .required(false)
               .default_value("4194304"))
      .get_matches(),
  ).await {
    Ok(_) => {}
    Err(err) => {
      eprintln!("{}", err.0);
      exit(err.1 as i32)
    }
  };
}

// TODO: Sure, it's a bit long...
#[allow(clippy::cognitive_complexity)]
async fn execute(top_match: &clap::ArgMatches) -> Result<(), ExitError> {
    if top_match.subcommand_name() == Some("storage-licenses") {
        print!("{}", include_str!("../../../sharded_heed/LICENSES.txt"));
        return Ok(());
    }
    let store_dir = top_match
        .get_one::<String>("local-store-path")
        .map(PathBuf::from)
        .unwrap_or_else(Store::default_path);
    let runtime = task_executor::Executor::new();
    let (store, store_has_remote) = {
        let local_only = Store::local_only_for_backend(
            runtime.clone(),
            &store_dir,
            *top_match
                .get_one::<store::LocalStoreBackend>("local-store-backend")
                .unwrap(),
            top_match.subcommand_name() == Some("gc"),
        )
        .map_err(|e| format!("Failed to open/create store for directory {store_dir:?}: {e}"))?;
        let (store_result, store_has_remote) = match top_match.get_one::<String>("server-address") {
            Some(cas_address) => {
                let chunk_size_bytes = *top_match.get_one("chunk-bytes").unwrap();

                let root_ca_certs =
                    if let Some(path) = top_match.get_one::<String>("root-ca-cert-file") {
                        Some(std::fs::read(path).map_err(|err| {
                            format!("Error reading root CA certs file {path}: {err}")
                        })?)
                    } else {
                        None
                    };

                let mtls = match (
                    top_match.get_one::<String>("mtls-client-certificate-chain-path"),
                    top_match.get_one::<String>("mtls-client-key-path"),
                ) {
                    (Some(cert_chain_path), Some(key_path)) => {
                        let key = std::fs::read(key_path).map_err(|err| {
                            format!(
                                "Failed to read mtls-client-key-path from {key_path:?}: {err:?}"
                            )
                        })?;
                        let cert_chain = std::fs::read(cert_chain_path).map_err(|err| {
              format!(
                "Failed to read mtls-client-certificate-chain-path from {cert_chain_path:?}: {err:?}"
              )
            })?;
                        Some((cert_chain, key))
                    }
                    (None, None) => None,
                    _ => {
                        return Err("Must specify both or neither of mtls-client-certificate-chain-path and mtls-client-key-path".to_owned().into());
                    }
                };

                let certificate_check = if top_match.contains_id("dangerously-ignore-certificates")
                {
                    CertificateCheck::DangerouslyDisabled
                } else {
                    CertificateCheck::Enabled
                };

                let mut tls_config = grpc_util::tls::Config::new(root_ca_certs, mtls)?;

                tls_config.certificate_check = certificate_check;

                let mut headers = BTreeMap::new();

                if let Some(headers_from_flag) = top_match.get_many::<String>("header") {
                    for h in headers_from_flag {
                        if let Some((key, value)) = h.split_once('=') {
                            headers.insert(key.to_owned(), value.to_owned());
                        } else {
                            panic!("Expected --header flag to contain = but was {h}");
                        }
                    }
                }

                if let Some(oauth_path) = top_match.get_one::<String>("oauth-bearer-token-file") {
                    let token = std::fs::read_to_string(oauth_path).map_err(|err| {
                        format!("Error reading oauth bearer token from {oauth_path:?}: {err}")
                    })?;
                    headers.insert(
                        "authorization".to_owned(),
                        format!("Bearer {}", token.trim()),
                    );
                }

                (
                    local_only
                        .into_with_remote(RemoteStoreOptions {
                            provider: RemoteProvider::Reapi,
                            store_address: cas_address.to_owned(),
                            instance_name: top_match
                                .get_one::<String>("remote-instance-name")
                                .cloned(),
                            tls_config,
                            headers,
                            chunk_size_bytes,
                            // This deadline is really only in place because otherwise DNS failures
                            // leave this hanging forever.
                            //
                            // Make fs_util have a very long deadline (because it's not configurable,
                            // like it is inside pants).
                            timeout: Duration::from_secs(30 * 60),
                            retries: *top_match.get_one("rpc-attempts").unwrap(),
                            concurrency_limit: *top_match.get_one("rpc-concurrency-limit").unwrap(),
                            batch_api_size_limit: *top_match
                                .get_one("batch-api-size-limit")
                                .unwrap(),
                            batch_load_enabled: false,
                        })
                        .await,
                    true,
                )
            }
            None => (Ok(local_only), false),
        };
        (store_result?, store_has_remote)
    };

    match expect_subcommand(top_match) {
        ("file", sub_match) => {
            match expect_subcommand(sub_match) {
                ("cat", args) => {
                    let fingerprint = Fingerprint::from_hex_string(
                        args.get_one::<String>("fingerprint").unwrap(),
                    )?;
                    let size_bytes = *args
                        .get_one("size_bytes")
                        .expect("size_bytes must be a non-negative number");
                    let digest = Digest::new(fingerprint, size_bytes);
                    Ok(store
                        .load_file_bytes_with(digest, |bytes| {
                            io::stdout().write_all(bytes).unwrap()
                        })
                        .await?)
                }
                ("save", args) => {
                    let path = PathBuf::from(args.get_one::<String>("path").unwrap());
                    // Canonicalize path to guarantee that a relative path has a parent.
                    let fs = make_fs(
                        runtime.clone(),
                        path.canonicalize()
                            .map_err(|e| format!("Error canonicalizing path {path:?}: {e:?}"))?
                            .parent()
                            .ok_or_else(|| {
                                format!("File being saved must have parent but {path:?} did not")
                            })?,
                    );
                    let file = fs
                        .stat_sync(Path::new(path.file_name().unwrap()))
                        .unwrap()
                        .ok_or_else(|| {
                            format!("Tried to save file {path:?} but it did not exist")
                        })?;
                    match file {
                        fs::Stat::File(f) => {
                            let digest = store::OneOffStoreFileByDigest::new(
                                store.clone(),
                                Arc::new(fs),
                                false,
                            )
                            .store_by_digest(f)
                            .await
                            .unwrap();

                            let report =
                                ensure_uploaded_to_remote(&store, store_has_remote, digest)
                                    .await
                                    .unwrap();
                            print_upload_summary(
                                args.get_one::<String>("output-mode").map(String::as_str),
                                &report,
                            );

                            Ok(())
                        }
                        o => Err(format!(
                            "Tried to save file {path:?} but it was not a file, was a {o:?}"
                        )
                        .into()),
                    }
                }
                (_, _) => unimplemented!(),
            }
        }
        ("tree", sub_match) => match expect_subcommand(sub_match) {
            ("materialize", args) => {
                let destination = PathBuf::from(args.get_one::<String>("destination").unwrap());
                // NB: We use `destination` as the root directory, because there is no need to
                // memoize a check for whether some other parent directory is hardlinkable.
                let destination_root = destination.clone();
                let fingerprint =
                    Fingerprint::from_hex_string(args.get_one::<String>("fingerprint").unwrap())?;
                let size_bytes = *args.get_one("size_bytes").unwrap();
                let digest = Digest::new(fingerprint, size_bytes);
                let output_digest_opt = store
                    .load_tree_from_remote(digest)
                    .await
                    .expect("protocol error");
                let output_digest = output_digest_opt
                    .ok_or_else(|| ExitError("not found".into(), ExitCode::NotFound))?;
                Ok(store
                    .materialize_directory(
                        destination,
                        &destination_root,
                        output_digest,
                        false,
                        &BTreeSet::new(),
                        Permissions::Writable,
                    )
                    .await?)
            }
            (_, _) => unimplemented!(),
        },
        ("directory", sub_match) => match expect_subcommand(sub_match) {
            ("materialize", args) => {
                let destination = PathBuf::from(args.get_one::<String>("destination").unwrap());
                // NB: We use `destination` as the root directory, because there is no need to
                // memoize a check for whether some other parent directory is hardlinkable.
                let destination_root = destination.clone();
                let fingerprint =
                    Fingerprint::from_hex_string(args.get_one::<String>("fingerprint").unwrap())?;
                let size_bytes = *args.get_one("size_bytes").unwrap();
                let digest =
                    DirectoryDigest::from_persisted_digest(Digest::new(fingerprint, size_bytes));
                Ok(store
                    .materialize_directory(
                        destination,
                        &destination_root,
                        digest,
                        false,
                        &BTreeSet::new(),
                        Permissions::Writable,
                    )
                    .await?)
            }
            ("save", args) => {
                let fs = Arc::new(make_fs(
                    runtime.clone(),
                    args.get_one::<String>("root").unwrap(),
                ));
                let store_copy = store.clone();
                let path_globs = fs::PathGlobs::new(
                    args.get_many::<String>("globs")
                        .unwrap()
                        .map(String::clone)
                        .collect::<Vec<String>>(),
                    // By using `Ignore`, we say that we don't care if some globs fail to expand. Is
                    // that a valid assumption?
                    fs::StrictGlobMatching::Ignore,
                    fs::GlobExpansionConjunction::AllMatch,
                )
                .parse()?;
                let paths = fs
                    .expand_globs(path_globs, SymlinkBehavior::Oblivious, None)
                    .await
                    .map_err(|e| format!("Error expanding globs: {e:?}"))?;

                let snapshot = Snapshot::from_path_stats(
                    store::OneOffStoreFileByDigest::new(store_copy, fs, false),
                    paths,
                )
                .await?;

                let ((), report) = futures::try_join!(
                    store.ensure_directory_digest_persisted(snapshot.clone().into()),
                    ensure_uploaded_to_remote(&store, store_has_remote, snapshot.digest),
                )?;
                print_upload_summary(
                    args.get_one::<String>("output-mode").map(String::as_str),
                    &report,
                );

                Ok(())
            }
            ("cat-proto", args) => {
                let fingerprint =
                    Fingerprint::from_hex_string(args.get_one::<String>("fingerprint").unwrap())?;
                let size_bytes = *args.get_one("size_bytes").unwrap();
                let mut digest =
                    DirectoryDigest::from_persisted_digest(Digest::new(fingerprint, size_bytes));

                if let Some(prefix_to_strip) = args.get_one::<String>("child-dir") {
                    let mut result = store
                        .subset(
                            digest,
                            SubsetParams {
                                globs: PreparedPathGlobs::create(
                                    vec![format!("{prefix_to_strip}/**")],
                                    StrictGlobMatching::Ignore,
                                    GlobExpansionConjunction::AnyMatch,
                                )?,
                            },
                        )
                        .await;
                    // It's a shame we can't just .and_then here, because we can't use async closures.
                    if let Ok(subset_digest) = result {
                        result = store
                            .strip_prefix(subset_digest, &RelativePath::new(prefix_to_strip)?)
                            .await;
                    }
                    digest = result?;

                    // TODO: The below operations don't strictly need persistence: we could render the
                    // relevant `DigestTrie` directly. See #13112.
                    store
                        .ensure_directory_digest_persisted(digest.clone())
                        .await?;
                }

                let proto_bytes: Vec<u8> = match args
                    .get_one::<String>("output-format")
                    .map(String::as_str)
                    .unwrap()
                {
                    "binary" => store
                        .load_directory(digest.as_digest())
                        .await?
                        .to_bytes()
                        .to_vec(),
                    "text" => format!("{:?}\n", store.load_directory(digest.as_digest()).await?)
                        .as_bytes()
                        .to_vec(),
                    "recursive-file-list" => expand_files(store, digest.as_digest())
                        .await?
                        .into_iter()
                        .map(|(name, _digest)| format!("{name}\n"))
                        .collect::<Vec<String>>()
                        .join("")
                        .into_bytes(),
                    "recursive-file-list-with-digests" => expand_files(store, digest.as_digest())
                        .await?
                        .into_iter()
                        .map(|(name, digest)| {
                            format!("{} {:<16} {}\n", digest.hash, digest.size_bytes, name)
                        })
                        .collect::<Vec<String>>()
                        .join("")
                        .into_bytes(),
                    format => {
                        return Err(
                            format!("Unexpected value of --output-format arg: {format}").into()
                        );
                    }
                };

                io::stdout().write_all(&proto_bytes).unwrap();
                Ok(())
            }
            (_, _) => unimplemented!(),
        },
        ("cat", args) => {
            let fingerprint =
                Fingerprint::from_hex_string(args.get_one::<String>("fingerprint").unwrap())?;
            let size_bytes = *args.get_one("size_bytes").unwrap();
            let digest = Digest::new(fingerprint, size_bytes);
            let bytes = match store
                .load_file_bytes_with(digest, Bytes::copy_from_slice)
                .await
            {
                Err(StoreError::MissingDigest { .. }) => {
                    store.load_directory(digest).await?.to_bytes()
                }
                Err(e) => return Err(e.into()),
                Ok(bytes) => bytes,
            };

            io::stdout().write_all(&bytes).unwrap();
            Ok(())
        }
        ("directories", sub_match) => match expect_subcommand(sub_match) {
            ("list", _) => {
                for digest in store
                    .all_local_digests(::store::EntryType::Directory)
                    .await
                    .expect("Error opening store")
                {
                    println!("{} {}", digest.hash, digest.size_bytes);
                }
                Ok(())
            }
            _ => unimplemented!(),
        },
        ("gc", args) => {
            let target_size_bytes = *args.get_one("target-size-bytes").unwrap();
            store
                .garbage_collect(target_size_bytes, store::ShrinkBehavior::Compact)
                .await?;
            Ok(())
        }

        (_, _) => unimplemented!(),
    }
}

fn expect_subcommand(matches: &clap::ArgMatches) -> (&str, &clap::ArgMatches) {
    matches
        .subcommand()
        .unwrap_or_else(|| panic!("Expected subcommand. See `--help`."))
}

async fn expand_files(store: Store, digest: Digest) -> Result<Vec<(String, Digest)>, StoreError> {
    let files = Arc::new(Mutex::new(Vec::new()));
    expand_files_helper(store, digest, String::new(), files.clone()).await?;

    let mut v = Arc::try_unwrap(files).unwrap().into_inner();
    v.sort_by(|(l, _), (r, _)| l.cmp(r));
    Ok(v)
}

fn expand_files_helper(
    store: Store,
    digest: Digest,
    prefix: String,
    files: Arc<Mutex<Vec<(String, Digest)>>>,
) -> BoxFuture<'static, Result<(), StoreError>> {
    async move {
        let dir = store.load_directory(digest).await?;
        {
            let mut files_unlocked = files.lock();
            for file in &dir.files {
                let file_digest = require_digest(file.digest.as_ref())?;
                files_unlocked.push((format!("{}{}", prefix, file.name), file_digest));
            }
        }
        let subdirs_and_digests = dir
            .directories
            .iter()
            .map(move |subdir| {
                let digest = require_digest(subdir.digest.as_ref());
                digest.map(|digest| (subdir, digest))
            })
            .collect::<Result<Vec<_>, _>>()?;
        future::try_join_all(
            subdirs_and_digests
                .into_iter()
                .map(move |(subdir, digest)| {
                    expand_files_helper(
                        store.clone(),
                        digest,
                        format!("{}{}/", prefix, subdir.name),
                        files.clone(),
                    )
                })
                .collect::<Vec<_>>(),
        )
        .await
        .map(|_| ())
    }
    .boxed()
}

fn make_fs<P: AsRef<Path>>(executor: task_executor::Executor, root: P) -> fs::FS {
    // Unwrapping the output of creating the git ignorer with no patterns is infallible.
    fs::FS::new(
        &root,
        fs::GitignoreStyleExcludes::create(vec![]).unwrap(),
        executor,
    )
    .unwrap()
}

async fn ensure_uploaded_to_remote(
    store: &Store,
    store_has_remote: bool,
    digest: Digest,
) -> Result<SummaryWithDigest, StoreError> {
    let summary = if store_has_remote {
        store
            .ensure_remote_has_recursive(vec![digest])
            .await
            .map(Some)
    } else {
        Ok(None)
    };
    summary.map(move |summary| SummaryWithDigest { digest, summary })
}

fn print_upload_summary(mode: Option<&str>, report: &SummaryWithDigest) {
    match mode {
        Some("json") => println!("{}", serde_json::to_string_pretty(&report).unwrap()),
        Some("simple") => println!("{} {}", report.digest.hash, report.digest.size_bytes),
        // This should never be reached, as clap should error with unknown formats.
        _ => eprintln!("Unknown summary format."),
    };
}
