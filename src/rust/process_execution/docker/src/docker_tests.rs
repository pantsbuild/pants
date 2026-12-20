// Copyright 2022 Pants project contributors (see CONTRIBUTORS.md).
// Licensed under the Apache License, Version 2.0 (see LICENSE).
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::env;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::Duration;

use async_trait::async_trait;
use bollard::models::ContainerCreateBody;
use bollard::query_parameters::RemoveContainerOptionsBuilder;
use bollard::{Docker, errors::Error as DockerError};
use fs::{EMPTY_DIRECTORY_DIGEST, RelativePath};
use itertools::Itertools;
use maplit::hashset;
use parameterized::parameterized;
use store::{ImmutableInputs, Store};
use tempfile::TempDir;
use testutil::data::{TestData, TestDirectory};
use testutil::{owned_string_vec, relative_paths};
use workunit_store::{RunningWorkunit, WorkunitStore};

use crate::docker::{
    ContainerCache, DockerOnceCell, ImagePullCache, PANTS_CONTAINER_BUILDROOT_LABEL_KEY,
    PANTS_CONTAINER_ENVIRONMENT_LABEL_KEY, SANDBOX_BASE_PATH_IN_CONTAINER, credentials_for_image,
    remove_old_images, resolve_credentials_from_env,
};
use process_execution::local::KeepSandboxes;
use process_execution::{
    CacheName, CommandRunner, Context, FallibleProcessResultWithPlatform, InputDigests,
    NamedCaches, Platform, Process, ProcessError, ProcessExecutionStrategy, local,
};

/// Docker image to use for most tests in this file.
const IMAGE: &str = "busybox:1.34.1";

/// Path to `sh` within the image.
const SH_PATH: &str = "/bin/sh";

/// Fake build_root to test label
const FAKE_BUILD_ROOT: &str = "/fake/build/root";

#[derive(PartialEq, Debug)]
struct LocalTestResult {
    original: FallibleProcessResultWithPlatform,
    stdout_bytes: Vec<u8>,
    stderr_bytes: Vec<u8>,
}

/// Skips a test if Docker is not available in macOS CI.
macro_rules! skip_if_no_docker_available_in_macos_ci {
    () => {{
        let docker = match Docker::connect_with_local_defaults() {
            Ok(docker) => docker,
            Err(err) => {
                if cfg!(target_os = "macos") && env::var_os("GITHUB_ACTIONS").is_some() {
                    println!("Skipping test due to Docker not being available: {:?}", err);
                    return;
                } else {
                    panic!("Docker should have been available for this test: {:?}", err);
                }
            }
        };

        let ping_response = docker.ping().await;
        if ping_response.is_err() {
            if cfg!(target_os = "macos") && env::var_os("GITHUB_ACTIONS").is_some() {
                println!(
                    "Skipping test due to Docker not being available: {:?}",
                    ping_response
                );
                return;
            } else {
                panic!(
                    "Docker should have been available for this test: {:?}",
                    ping_response
                );
            }
        }
    }};
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
#[cfg(unix)]
async fn test_remove_old_images() {
    skip_if_no_docker_available_in_macos_ci!();

    let docker = Docker::connect_with_local_defaults().unwrap();
    // Only the first container ID should be removed
    let container_ids = {
        let mut ids: Vec<String> = vec![];
        for tup in [Some("old"), None].iter().cartesian_product(vec![
            Some(FAKE_BUILD_ROOT),
            None,
            Some("/some/other/build/root"),
        ]) {
            let mut perm = HashMap::<String, String>::new();
            if let Some(env_label) = tup.0 {
                perm.insert(
                    PANTS_CONTAINER_ENVIRONMENT_LABEL_KEY.to_string(),
                    env_label.to_string(),
                );
            }
            if let Some(build_root_label) = tup.1 {
                perm.insert(
                    PANTS_CONTAINER_BUILDROOT_LABEL_KEY.to_string(),
                    build_root_label.to_string(),
                );
            }
            let container_id = docker
                .create_container(
                    None,
                    ContainerCreateBody {
                        image: Some(IMAGE.to_string()),
                        labels: Some(perm),
                        ..ContainerCreateBody::default()
                    },
                )
                .await
                .unwrap()
                .id;
            docker.start_container(&container_id, None).await.unwrap();
            docker.stop_container(&container_id, None).await.unwrap();
            ids.push(container_id);
        }
        ids
    };
    let result = remove_old_images(&docker, FAKE_BUILD_ROOT).await;
    assert_eq!(result, Ok(()));
    assert!(matches!(
        check_container_exists(&docker, &container_ids[0]).await,
        Ok(false)
    ));
    for container_id in &container_ids[1..] {
        assert!(matches!(
            check_container_exists(&docker, container_id).await,
            Ok(true)
        ));
        let _ = ContainerCache::remove_container(
            &docker,
            container_id,
            Some(RemoveContainerOptionsBuilder::default().force(true).build()),
        )
        .await;
    }
}

fn platform_for_tests() -> Result<Platform, String> {
    Platform::current().map(|platform| match platform {
        Platform::Macos_arm64 => Platform::Linux_arm64,
        Platform::Macos_x86_64 => Platform::Linux_x86_64,
        p => p,
    })
}

#[must_use = "message"]
async fn check_container_exists(docker: &Docker, container_id: &str) -> Result<bool, String> {
    match docker.inspect_container(container_id, None).await {
        Ok(_) => Ok(true),
        Err(DockerError::DockerResponseServerError {
            status_code: 404, ..
        }) => Ok(false),
        Err(err) => Err(format!(
            "An unexpected error {err} occurred when inspecting container {container_id}, which should not exist"
        )),
    }
}

#[async_trait]
trait DockerCommandTestRunner: Send + Sync {
    async fn setup<'a>(
        &self,
        store: Store,
        executor: task_executor::Executor,
        docker: &'a DockerOnceCell,
        image_pull_cache: &'a ImagePullCache,
        build_root: PathBuf,
        work_dir_base: PathBuf,
        immutable_inputs: ImmutableInputs,
    ) -> Result<crate::docker::CommandRunner<'a>, String>;

    async fn assert_correct_container(&self, docker: &Docker, actual_container_id: &str);

    async fn run_command_via_docker_in_dir(
        &self,
        mut req: Process,
        dir: PathBuf,
        workunit: &mut RunningWorkunit,
        store: Option<Store>,
        executor: Option<task_executor::Executor>,
    ) -> Result<LocalTestResult, ProcessError> {
        let image =
            if let ProcessExecutionStrategy::Docker(image) = &req.execution_environment.strategy {
                Some(image.clone())
            } else {
                None
            };
        let platform = platform_for_tests().map_err(ProcessError::Unclassified)?;
        req.execution_environment.platform = platform;
        req.execution_environment.name = Some("test".to_string());
        let store_dir = TempDir::new().unwrap();
        let executor = executor.unwrap_or_else(task_executor::Executor::new);
        let store =
            store.unwrap_or_else(|| Store::local_only(executor.clone(), store_dir.path()).unwrap());

        let root = TempDir::new().unwrap();
        let root_path = root.path().to_owned();

        let immutable_inputs = ImmutableInputs::new(store.clone(), &root_path).unwrap();

        let docker = Box::new(DockerOnceCell::new());
        let image_pull_cache = Box::new(ImagePullCache::new());
        let runner = self
            .setup(
                store.clone(),
                executor.clone(),
                &docker,
                &image_pull_cache,
                Path::new(FAKE_BUILD_ROOT).to_path_buf(),
                dir.clone(),
                immutable_inputs,
            )
            .await?;
        let result: Result<_, ProcessError> = async {
            let original = runner.run(Context::default(), workunit, req).await?;
            let stdout_bytes = store
                .load_file_bytes_with(original.stdout_digest, |bytes| bytes.to_vec())
                .await?;
            let stderr_bytes = store
                .load_file_bytes_with(original.stderr_digest, |bytes| bytes.to_vec())
                .await?;
            Ok((original, stdout_bytes, stderr_bytes))
        }
        .await;
        let (original, stdout_bytes, stderr_bytes) = result?;
        // Assert the container cache contains one entry and ensure the image and platform are as expected and that the arc is initialized
        // Then return the container ID from the container cache, so we can assert it is the correct container
        let container_id = {
            let containers = runner.container_cache.containers.lock();
            assert_eq!(containers.len(), 1);
            if let Some(((actual_image, actual_platform), value_arc)) = containers.first_key_value()
            {
                assert_eq!(*actual_image, image.unwrap());
                assert_eq!(*actual_platform, platform);
                assert!(value_arc.initialized());
                value_arc.get().unwrap().0.clone()
            } else {
                unreachable!("we know we have the entry")
            }
        };
        let docker_ref = docker.get().await?;
        // For the existing container tests, we want to ensure the container ID matches the one created by the command test runner
        // For missing/exited container tests, ensure that the container IDs do NOT match
        self.assert_correct_container(docker_ref, &container_id)
            .await;
        match docker_ref
            .inspect_container(&container_id, None)
            .await
            .map_err(|err| ProcessError::Unclassified(err.to_string()))?
            .config
            .unwrap()
            .labels
        {
            Some(labels) => assert_eq!(labels[PANTS_CONTAINER_ENVIRONMENT_LABEL_KEY], "test"),
            None => panic!("No labels found for container {container_id}"),
        }
        runner.shutdown().await?;
        assert!(!check_container_exists(docker_ref, &container_id).await?);
        Ok(LocalTestResult {
            original,
            stdout_bytes,
            stderr_bytes,
        })
    }

    async fn run_command_via_docker(&self, req: Process) -> Result<LocalTestResult, ProcessError> {
        let (_, mut workunit) = WorkunitStore::setup_for_tests();
        let work_dir = TempDir::new().unwrap();
        let work_dir_path = work_dir.path().to_owned();
        self.run_command_via_docker_in_dir(req, work_dir_path, &mut workunit, None, None)
            .await
    }
}

struct DefaultTestRunner;

#[async_trait]
impl DockerCommandTestRunner for DefaultTestRunner {
    async fn setup<'a>(
        &self,
        store: Store,
        executor: task_executor::Executor,
        docker: &'a DockerOnceCell,
        image_pull_cache: &'a ImagePullCache,
        build_root: PathBuf,
        work_dir_base: PathBuf,
        immutable_inputs: ImmutableInputs,
    ) -> Result<crate::docker::CommandRunner<'a>, String> {
        crate::docker::CommandRunner::new(
            store,
            executor,
            docker,
            image_pull_cache,
            build_root,
            work_dir_base,
            immutable_inputs,
        )
    }

    async fn assert_correct_container(&self, _docker: &Docker, _actual_container_id: &str) {}
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
#[cfg(unix)]
async fn runner_errors_if_docker_image_not_set() {
    skip_if_no_docker_available_in_macos_ci!();

    let runner = DefaultTestRunner;
    // Because `docker_image` is set but it does not exist, this process should fail.
    let err = runner
        .run_command_via_docker(
            Process::new(owned_string_vec(&["/bin/echo", "-n", "foo"]))
                .docker("does-not-exist:latest".to_owned()),
        )
        .await
        .unwrap_err();
    if let ProcessError::Unclassified(msg) = err {
        assert!(msg.contains("Failed to pull Docker image"));
    } else {
        panic!("unexpected value: {err:?}")
    }

    // Otherwise, if docker_image is not set, use the local runner.
    let err = runner
        .run_command_via_docker(Process::new(owned_string_vec(&["/bin/echo", "-n", "foo"])))
        .await
        .unwrap_err();
    if let ProcessError::Unclassified(msg) = &err {
        assert!(
      msg.contains("The Docker execution strategy was not set on the Process, but the Docker CommandRunner was used")
    );
    } else {
        panic!("unexpected value: {err:?}")
    }
}

struct ExistingContainerTestRunner {
    image_name: String,
    platform: Platform,
    container_id: OnceLock<(String, NamedCaches)>,
}

impl ExistingContainerTestRunner {
    fn new(image_name: &str) -> Self {
        ExistingContainerTestRunner {
            image_name: image_name.to_string(),
            platform: platform_for_tests().unwrap(),
            container_id: OnceLock::new(),
        }
    }

    fn get_container_id(&self) -> String {
        self.container_id.get().unwrap().0.clone()
    }
}

#[async_trait]
impl DockerCommandTestRunner for ExistingContainerTestRunner {
    async fn setup<'a>(
        &self,
        store: Store,
        executor: task_executor::Executor,
        docker: &'a DockerOnceCell,
        image_pull_cache: &'a ImagePullCache,
        build_root: PathBuf,
        work_dir_base: PathBuf,
        immutable_inputs: ImmutableInputs,
    ) -> Result<crate::docker::CommandRunner<'a>, String> {
        let command_runner = crate::docker::CommandRunner::new(
            store,
            executor,
            docker,
            image_pull_cache,
            build_root,
            work_dir_base,
            immutable_inputs,
        )?;
        match self.container_id.set(
            command_runner
                .container_cache
                .container_for_image(
                    &self.image_name,
                    &self.platform,
                    "",
                    FAKE_BUILD_ROOT,
                    "test",
                )
                .await?,
        ) {
            Ok(()) => Ok(command_runner),
            Err(_) => Err("An error occurred when attempting to save container ID".to_string()),
        }
    }

    async fn assert_correct_container(&self, _docker: &Docker, actual_container_id: &str) {
        assert_eq!(self.get_container_id(), actual_container_id);
    }
}

#[async_trait]
trait UnavailableContainerTestRunner: DockerCommandTestRunner {
    async fn get_command_runner<'a>(
        &self,
        store: Store,
        executor: task_executor::Executor,
        docker: &'a DockerOnceCell,
        image_pull_cache: &'a ImagePullCache,
        build_root: PathBuf,
        work_dir_base: PathBuf,
        immutable_inputs: ImmutableInputs,
    ) -> Result<crate::docker::CommandRunner<'a>, String>;

    async fn make_container_unavailable(&self, docker: &Docker) -> Result<(), String>;

    fn get_initial_container_id(&self) -> String;
}

#[async_trait]
impl<T: UnavailableContainerTestRunner> DockerCommandTestRunner for T {
    async fn setup<'a>(
        &self,
        store: Store,
        executor: task_executor::Executor,
        docker: &'a DockerOnceCell,
        image_pull_cache: &'a ImagePullCache,
        build_root: PathBuf,
        work_dir_base: PathBuf,
        immutable_inputs: ImmutableInputs,
    ) -> Result<crate::docker::CommandRunner<'a>, String> {
        let command_runner = self
            .get_command_runner(
                store,
                executor,
                docker,
                image_pull_cache,
                build_root,
                work_dir_base,
                immutable_inputs,
            )
            .await?;
        let docker_ref = docker.get().await?;
        self.make_container_unavailable(docker_ref).await?;
        Ok(command_runner)
    }

    async fn assert_correct_container(&self, docker: &Docker, actual_container_id: &str) {
        let initial_container_id = self.get_initial_container_id();
        assert_ne!(initial_container_id, actual_container_id);
        // Check and ensure initial container was cleaned up
        assert!(matches!(
            check_container_exists(docker, &initial_container_id).await,
            Ok(false)
        ));
    }
}

struct MissingContainerTestRunner {
    inner: ExistingContainerTestRunner,
}

impl MissingContainerTestRunner {
    fn new(image_name: &str) -> Self {
        MissingContainerTestRunner {
            inner: ExistingContainerTestRunner::new(image_name),
        }
    }
}

#[async_trait]
impl UnavailableContainerTestRunner for MissingContainerTestRunner {
    async fn get_command_runner<'a>(
        &self,
        store: Store,
        executor: task_executor::Executor,
        docker: &'a DockerOnceCell,
        image_pull_cache: &'a ImagePullCache,
        build_root: PathBuf,
        work_dir_base: PathBuf,
        immutable_inputs: ImmutableInputs,
    ) -> Result<crate::docker::CommandRunner<'a>, String> {
        self.inner
            .setup(
                store,
                executor,
                docker,
                image_pull_cache,
                build_root,
                work_dir_base,
                immutable_inputs,
            )
            .await
    }

    async fn make_container_unavailable(&self, docker: &Docker) -> Result<(), String> {
        let container_id = self.inner.container_id.get().unwrap().0.as_str();
        ContainerCache::remove_container(
            docker,
            container_id,
            Some(RemoveContainerOptionsBuilder::default().force(true).build()),
        )
        .await
        .map_err(|err| {
            format!("Failed to remove Docker container during missing container test setup `{container_id}`: {err:?}")
        })
    }

    fn get_initial_container_id(&self) -> String {
        self.inner.get_container_id()
    }
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
#[cfg(unix)]
async fn stdout(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();
    let result = runner
        .run_command_via_docker(
            Process::new(owned_string_vec(&["/bin/echo", "-n", "foo"])).docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "foo".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(result.original.output_directory, *EMPTY_DIRECTORY_DIGEST);
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
#[cfg(unix)]
async fn stdout_and_stderr_and_exit_code(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();
    let result = runner
        .run_command_via_docker(
            Process::new(owned_string_vec(&[
                SH_PATH,
                "-c",
                "echo -n foo ; echo >&2 -n bar ; exit 1",
            ]))
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "foo".as_bytes());
    assert_eq!(result.stderr_bytes, "bar".as_bytes());
    assert_eq!(result.original.exit_code, 1);
    assert_eq!(result.original.output_directory, *EMPTY_DIRECTORY_DIGEST);
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
#[cfg(unix)]
async fn capture_exit_code_signal(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    // Launch a process that kills itself with a signal.
    let result = runner
        .run_command_via_docker(
            Process::new(owned_string_vec(&[SH_PATH, "-c", "kill $$"])).docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    // DOCKER-TODO: Figure out a way to capture the signal from the container. Docker does not
    // seem to make that available. The `143` code comes from the init process in the container.
    // assert_eq!(result.original.exit_code, -15);
    assert_eq!(result.original.exit_code, 143);
    assert_eq!(result.original.output_directory, *EMPTY_DIRECTORY_DIGEST);
}

fn extract_env(
    content: Vec<u8>,
    exclude_keys: &[&str],
) -> Result<BTreeMap<String, String>, String> {
    let content =
        String::from_utf8(content).map_err(|_| "Invalid UTF-8 in env output".to_string())?;
    let result = content
        .split('\n')
        .filter(|line| !line.is_empty())
        .map(|line| line.splitn(2, '='))
        .map(|mut parts| {
            (
                parts.next().unwrap().to_string(),
                parts.next().unwrap_or("").to_string(),
            )
        })
        .filter(|x| !exclude_keys.iter().any(|&k| k == x.0))
        .collect();
    Ok(result)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
#[cfg(unix)]
async fn env() {
    skip_if_no_docker_available_in_macos_ci!();

    let mut env: BTreeMap<String, String> = BTreeMap::new();
    env.insert("FOO".to_string(), "foo".to_string());
    env.insert("BAR".to_string(), "not foo".to_string());

    let result = DefaultTestRunner
        .run_command_via_docker(
            Process::new(owned_string_vec(&["/bin/env"]))
                .env(env.clone())
                .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    let exclude_keys = &["PATH", "HOME", "HOSTNAME"];
    let got_env = extract_env(result.stdout_bytes, exclude_keys).unwrap();
    assert_eq!(env, got_env);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
#[cfg(unix)]
async fn env_is_deterministic() {
    skip_if_no_docker_available_in_macos_ci!();

    fn make_request() -> Process {
        let mut env = BTreeMap::new();
        env.insert("FOO".to_string(), "foo".to_string());
        env.insert("BAR".to_string(), "not foo".to_string());
        Process::new(owned_string_vec(&["/bin/env"]))
            .env(env)
            .docker(IMAGE.to_owned())
    }

    let result1 = DefaultTestRunner
        .run_command_via_docker(make_request())
        .await
        .unwrap();
    let result2 = DefaultTestRunner
        .run_command_via_docker(make_request())
        .await
        .unwrap();

    let exclude_keys = &["PATH", "HOME", "HOSTNAME"];
    let env1 = extract_env(result1.stdout_bytes, exclude_keys).unwrap();
    let env2 = extract_env(result2.stdout_bytes, exclude_keys).unwrap();
    assert_eq!(env1, env2);
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn binary_not_found(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    // Use `xyzzy` as a command that should not exist.
    let result = runner
        .run_command_via_docker(
            Process::new(owned_string_vec(&["xyzzy", "-n", "foo"])).docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();
    let stdout = String::from_utf8(result.stdout_bytes).unwrap();
    assert!(stdout.contains("exec failed"));
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_files_none(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(owned_string_vec(&[SH_PATH, "-c", "exit 0"])).docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(result.original.output_directory, *EMPTY_DIRECTORY_DIGEST);
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_files_one(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                format!("echo -n {} > roland.ext", TestData::roland().string()),
            ])
            .output_files(relative_paths(&["roland.ext"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::containing_roland().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_dirs(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                format!(
                    "/bin/mkdir cats && echo -n {} > cats/roland.ext ; echo -n {} > treats.ext",
                    TestData::roland().string(),
                    TestData::catnip().string()
                ),
            ])
            .output_files(relative_paths(&["treats.ext"]).collect())
            .output_directories(relative_paths(&["cats"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::recursive().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_files_many(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                format!(
                    "echo -n {} > cats/roland.ext ; echo -n {} > treats.ext",
                    TestData::roland().string(),
                    TestData::catnip().string()
                ),
            ])
            .output_files(relative_paths(&["cats/roland.ext", "treats.ext"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::recursive().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_files_execution_failure(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                format!(
                    "echo -n {} > roland.ext ; exit 1",
                    TestData::roland().string()
                ),
            ])
            .output_files(relative_paths(&["roland.ext"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 1);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::containing_roland().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_files_partial_output(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                format!("echo -n {} > roland.ext", TestData::roland().string()),
            ])
            .output_files(relative_paths(&["roland.ext", "susannah"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::containing_roland().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_overlapping_file_and_dir(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                format!("echo -n {} > cats/roland.ext", TestData::roland().string()),
            ])
            .output_files(relative_paths(&["cats/roland.ext"]).collect())
            .output_directories(relative_paths(&["cats"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::nested().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn append_only_cache_created(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let name = "geo";
    let dest_base = ".cache";
    let cache_name = CacheName::new(name.to_owned()).unwrap();
    let cache_dest = RelativePath::new(format!("{dest_base}/{name}")).unwrap();
    let result = runner
        .run_command_via_docker(
            Process::new(owned_string_vec(&["/bin/ls", dest_base]))
                .append_only_caches(vec![(cache_name, cache_dest)].into_iter().collect())
                .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, format!("{name}\n").as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(result.original.output_directory, *EMPTY_DIRECTORY_DIGEST);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
#[cfg(unix)]
async fn test_apply_chroot() {
    let mut env: BTreeMap<String, String> = BTreeMap::new();
    env.insert("PATH".to_string(), "/usr/bin:{chroot}/bin".to_string());

    let work_dir = TempDir::new().unwrap();
    let mut req = Process::new(owned_string_vec(&["/usr/bin/env"]))
        .env(env.clone())
        .docker(IMAGE.to_owned());
    local::apply_chroot(work_dir.path().to_str().unwrap(), &mut req);

    let path = format!("/usr/bin:{}/bin", work_dir.path().to_str().unwrap());

    assert_eq!(&path, req.env.get("PATH").unwrap());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
async fn test_chroot_placeholder() {
    skip_if_no_docker_available_in_macos_ci!();

    let (_, mut workunit) = WorkunitStore::setup_for_tests();
    let mut env: BTreeMap<String, String> = BTreeMap::new();
    env.insert("PATH".to_string(), "/usr/bin:{chroot}/bin".to_string());

    let work_tmpdir = TempDir::new().unwrap();
    let work_root = work_tmpdir.path().to_owned();

    let result = DefaultTestRunner
        .run_command_via_docker_in_dir(
            Process::new(vec!["/bin/env".to_owned()])
                .env(env.clone())
                .docker(IMAGE.to_owned())
                .local_keep_sandboxes(KeepSandboxes::Always),
            work_root.clone(),
            &mut workunit,
            None,
            None,
        )
        .await
        .unwrap();

    let got_env = extract_env(result.stdout_bytes, &[]).unwrap();
    let path = format!("/usr/bin:{SANDBOX_BASE_PATH_IN_CONTAINER}");
    assert!(got_env.get("PATH").unwrap().starts_with(&path));
    assert!(got_env.get("PATH").unwrap().ends_with("/bin"));
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn all_containing_directories_for_outputs_are_created(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                format!(
                    // mkdir would normally fail, since birds/ doesn't yet exist, as would echo, since cats/
                    // does not exist, but we create the containing directories for all outputs before the
                    // process executes.
                    "/bin/mkdir birds/falcons && echo -n {} > cats/roland.ext",
                    TestData::roland().string()
                ),
            ])
            .output_files(relative_paths(&["cats/roland.ext"]).collect())
            .output_directories(relative_paths(&["birds/falcons"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::nested_dir_and_file().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn outputs_readable_only_by_container_user_are_captured(
    runner: &dyn DockerCommandTestRunner,
) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner.run_command_via_docker(
        Process::new(vec![
            SH_PATH.to_string(),
            "-c".to_owned(),
            format!(
        // Ensure that files are only readable by the container user (which on Linux would usually
        // mean that a non-root user outside the container would not have access).
        "/bin/mkdir birds/falcons && echo -n {} > cats/roland.ext && chmod o-r -R birds cats",
        TestData::roland().string()
      ),
        ])
        .output_files(relative_paths(&["cats/roland.ext"]).collect())
        .output_directories(relative_paths(&["birds/falcons"]).collect())
        .docker(IMAGE.to_owned()),
    )
    .await
    .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::nested_dir_and_file().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn output_empty_dir(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let result = runner
        .run_command_via_docker(
            Process::new(vec![
                SH_PATH.to_string(),
                "-c".to_owned(),
                "/bin/mkdir falcons".to_string(),
            ])
            .output_directories(relative_paths(&["falcons"]).collect())
            .docker(IMAGE.to_owned()),
        )
        .await
        .unwrap();

    assert_eq!(result.stdout_bytes, "".as_bytes());
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.original.exit_code, 0);
    assert_eq!(
        result.original.output_directory,
        TestDirectory::containing_falcons_dir().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn timeout(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();

    let argv = vec![
        SH_PATH.to_string(),
        "-c".to_owned(),
        "/bin/echo -n 'Calculating...'; /bin/sleep 5; /bin/echo -n 'European Burmese'".to_string(),
    ];

    let mut process = Process::new(argv).docker(IMAGE.to_owned());
    process.timeout = Some(Duration::from_millis(500));
    process.description = "sleepy-cat".to_string();

    let result = runner.run_command_via_docker(process).await.unwrap();

    assert_eq!(result.original.exit_code, -15);
    let stdout = String::from_utf8(result.stdout_bytes.to_vec()).unwrap();
    let stderr = String::from_utf8(result.stderr_bytes.to_vec()).unwrap();
    assert!(&stdout.contains("Calculating..."));
    assert!(&stderr.contains("Exceeded timeout"));
    assert!(&stderr.contains("sleepy-cat"));
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn working_directory(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();
    let (_, mut workunit) = WorkunitStore::setup_for_tests();

    let store_dir = TempDir::new().unwrap();
    let executor = task_executor::Executor::new();
    let store = Store::local_only(executor.clone(), store_dir.path()).unwrap();

    // Prepare the store to contain /cats/roland.ext, because the EPR needs to materialize it and
    // then run from the ./cats directory.
    store
        .store_file_bytes(TestData::roland().bytes(), false)
        .await
        .expect("Error saving file bytes");
    store
        .record_directory(&TestDirectory::containing_roland().directory(), true)
        .await
        .expect("Error saving directory");
    store
        .record_directory(&TestDirectory::nested().directory(), true)
        .await
        .expect("Error saving directory");

    let work_dir = TempDir::new().unwrap();

    let mut process = Process::new(vec![
        SH_PATH.to_string(),
        "-c".to_owned(),
        "/bin/ls".to_string(),
    ])
    .docker(IMAGE.to_owned());
    process.working_directory = Some(RelativePath::new("cats").unwrap());
    process.output_directories = relative_paths(&["roland.ext"]).collect::<BTreeSet<_>>();
    process.input_digests =
        InputDigests::with_input_files(TestDirectory::nested().directory_digest());
    process.timeout = Some(Duration::from_secs(5));
    process.description = "confused-cat".to_string();

    let result = runner
        .run_command_via_docker_in_dir(
            process,
            work_dir.path().to_owned(),
            &mut workunit,
            Some(store),
            Some(executor),
        )
        .await
        .unwrap();

    assert_eq!(
        result.original.exit_code,
        0,
        "stderr: {}",
        String::from_utf8_lossy(&result.stderr_bytes)
    );
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(result.stdout_bytes, "roland.ext\n".as_bytes());
    assert_eq!(
        result.original.output_directory,
        TestDirectory::containing_roland().directory_digest()
    );
}

#[parameterized(runner = {&DefaultTestRunner, &ExistingContainerTestRunner::new(IMAGE), &MissingContainerTestRunner::new(IMAGE)}, name = {"default", "existing", "missing"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn immutable_inputs(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();
    let (_, mut workunit) = WorkunitStore::setup_for_tests();

    let store_dir = TempDir::new().unwrap();
    let executor = task_executor::Executor::new();
    let store = Store::local_only(executor.clone(), store_dir.path()).unwrap();

    store
        .store_file_bytes(TestData::roland().bytes(), false)
        .await
        .expect("Error saving file bytes");
    store
        .record_directory(&TestDirectory::containing_roland().directory(), true)
        .await
        .expect("Error saving directory");
    store
        .record_directory(&TestDirectory::containing_falcons_dir().directory(), true)
        .await
        .expect("Error saving directory");

    let work_dir = TempDir::new().unwrap();

    let mut process = Process::new(vec![
        SH_PATH.to_string(),
        "-c".to_owned(),
        "/bin/ls".to_string(),
    ])
    .docker(IMAGE.to_owned());
    process.input_digests = InputDigests::new(
        &store,
        TestDirectory::containing_falcons_dir().directory_digest(),
        {
            let mut map = BTreeMap::new();
            map.insert(
                RelativePath::new("cats").unwrap(),
                TestDirectory::containing_roland().directory_digest(),
            );
            map
        },
        BTreeSet::default(),
    )
    .await
    .unwrap();
    process.timeout = Some(Duration::from_secs(5));
    process.description = "confused-cat".to_string();

    let result = runner
        .run_command_via_docker_in_dir(
            process,
            work_dir.path().to_owned(),
            &mut workunit,
            Some(store),
            Some(executor),
        )
        .await
        .unwrap();

    let stdout_lines = std::str::from_utf8(&result.stdout_bytes)
        .unwrap()
        .lines()
        .collect::<HashSet<_>>();
    assert_eq!(
        result.original.exit_code,
        0,
        "stderr: {}",
        String::from_utf8_lossy(&result.stderr_bytes)
    );
    assert_eq!(result.stderr_bytes, "".as_bytes());
    assert_eq!(stdout_lines, hashset! {"falcons", "cats"});
}

struct ExitedContainerTestRunner {
    inner: ExistingContainerTestRunner,
}

impl ExitedContainerTestRunner {
    fn new(image_name: &str) -> Self {
        ExitedContainerTestRunner {
            inner: ExistingContainerTestRunner::new(image_name),
        }
    }
}

#[async_trait]
impl UnavailableContainerTestRunner for ExitedContainerTestRunner {
    async fn get_command_runner<'a>(
        &self,
        store: Store,
        executor: task_executor::Executor,
        docker: &'a DockerOnceCell,
        image_pull_cache: &'a ImagePullCache,
        build_root: PathBuf,
        work_dir_base: PathBuf,
        immutable_inputs: ImmutableInputs,
    ) -> Result<crate::docker::CommandRunner<'a>, String> {
        self.inner
            .setup(
                store,
                executor,
                docker,
                image_pull_cache,
                build_root,
                work_dir_base,
                immutable_inputs,
            )
            .await
    }

    async fn make_container_unavailable(&self, docker: &Docker) -> Result<(), String> {
        let container_id = self.inner.container_id.get().unwrap().0.as_str();
        docker.stop_container(container_id, None)
            .await
            .map_err(|err| format!("An error occurred when trying to kill running container {container_id}:\n\n{err}"))?;
        Ok(())
    }

    fn get_initial_container_id(&self) -> String {
        self.inner.get_container_id()
    }
}

// Runs the prune_container unit test and returns whether the container still exists
async fn run_prune_container_test(runner: &dyn DockerCommandTestRunner) -> bool {
    let executor = task_executor::Executor::new();
    let store = Store::local_only(executor.clone(), TempDir::new().unwrap().path()).unwrap();

    let root_path = TempDir::new().unwrap().path().to_owned();
    let immutable_inputs = ImmutableInputs::new(store.clone(), &root_path).unwrap();

    let docker = Box::new(DockerOnceCell::new());
    let image_pull_cache = Box::new(ImagePullCache::new());

    let key = (IMAGE.to_string(), platform_for_tests().unwrap());
    let command_runner = runner
        .setup(
            store,
            executor,
            &docker,
            &image_pull_cache,
            Path::new(FAKE_BUILD_ROOT).to_path_buf(),
            TempDir::new().unwrap().path().to_owned(),
            immutable_inputs,
        )
        .await
        .unwrap();
    let should_be_container_entry = {
        command_runner
            .container_cache
            .containers
            .lock()
            .get(&key)
            .cloned()
    }
    .unwrap();
    let container_id = &should_be_container_entry.get().unwrap().0;
    command_runner
        .container_cache
        .prune_container(IMAGE, &key.1)
        .await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    check_container_exists(docker.get().await.unwrap(), container_id)
        .await
        .unwrap()
}

#[parameterized(runner = {&MissingContainerTestRunner::new(IMAGE), &ExitedContainerTestRunner::new(IMAGE)}, name = {"missing", "exited"})]
#[parameterized_macro(tokio::test(flavor = "multi_thread", worker_threads = 1))]
async fn test_prune_container_delete_expected(runner: &dyn DockerCommandTestRunner) {
    skip_if_no_docker_available_in_macos_ci!();
    assert!(!run_prune_container_test(runner).await);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
async fn test_prune_container_no_delete() {
    skip_if_no_docker_available_in_macos_ci!();

    let runner = ExistingContainerTestRunner::new(IMAGE);
    assert!(run_prune_container_test(&runner).await);
}

fn write_executable_script(path: &Path, content: &str) {
    use std::os::unix::fs::PermissionsExt;
    std::fs::write(path, content).unwrap();
    let mut perms = std::fs::metadata(path).unwrap().permissions();
    perms.set_mode(0o755);
    std::fs::set_permissions(path, perms).unwrap();
}

#[test]
fn test_resolve_credentials_from_env_cred_helper() {
    let tmp = TempDir::new().unwrap();
    let docker_cfg = tmp.path().join("docker_cfg");
    let gcloud_cfg = tmp.path().join("gcloud_cfg");
    let helper_bin = tmp.path().join("bin");
    std::fs::create_dir_all(&docker_cfg).unwrap();
    std::fs::create_dir_all(&gcloud_cfg).unwrap();
    std::fs::create_dir_all(&helper_bin).unwrap();

    // Helper script only succeeds when CLOUDSDK_CONFIG is passed via the explicit env map.
    write_executable_script(
        &helper_bin.join("docker-credential-fakegcloud"),
        &format!(
            "#!/bin/sh\n\
             set -eu\n\
             if [ \"${{CLOUDSDK_CONFIG:-}}\" != \"{}\" ]; then\n\
               echo \"missing CLOUDSDK_CONFIG\" >&2\n\
               exit 1\n\
             fi\n\
             server=\"$(cat)\"\n\
             if [ \"$server\" != \"us-docker.pkg.dev\" ]; then\n\
               echo \"unexpected server: $server\" >&2\n\
               exit 1\n\
             fi\n\
             printf '{{\"Username\":\"_json_key\",\"Secret\":\"secret-gar-token\"}}\\n'\n",
            gcloud_cfg.display()
        ),
    );
    std::fs::write(
        docker_cfg.join("config.json"),
        r#"{"credHelpers": {"us-docker.pkg.dev": "fakegcloud"}}"#,
    )
    .unwrap();

    let env = BTreeMap::from([
        (
            "DOCKER_CONFIG".to_string(),
            docker_cfg.to_string_lossy().into_owned(),
        ),
        (
            "CLOUDSDK_CONFIG".to_string(),
            gcloud_cfg.to_string_lossy().into_owned(),
        ),
        (
            "PATH".to_string(),
            format!("{}:/usr/bin:/bin", helper_bin.display()),
        ),
    ]);

    let creds = resolve_credentials_from_env("us-docker.pkg.dev", &env)
        .unwrap()
        .expect("expected credentials from helper");
    assert_eq!(creds.username.as_deref(), Some("_json_key"));
    assert_eq!(creds.password.as_deref(), Some("secret-gar-token"));
    assert_eq!(creds.identitytoken, None);

    // Without CLOUDSDK_CONFIG, the helper fails with a descriptive error.
    let mut env_missing_gcloud = env.clone();
    env_missing_gcloud.remove("CLOUDSDK_CONFIG");
    let err = resolve_credentials_from_env("us-docker.pkg.dev", &env_missing_gcloud).unwrap_err();
    assert!(
        err.contains("missing CLOUDSDK_CONFIG"),
        "unexpected error: {err}"
    );
}

#[test]
fn test_resolve_credentials_from_env_identity_token_and_creds_store() {
    let tmp = TempDir::new().unwrap();
    let docker_cfg = tmp.path().join("docker_cfg");
    let helper_bin = tmp.path().join("bin");
    std::fs::create_dir_all(&docker_cfg).unwrap();
    std::fs::create_dir_all(&helper_bin).unwrap();

    write_executable_script(
        &helper_bin.join("docker-credential-fakestore"),
        "#!/bin/sh\nprintf '{\"Username\":\"<token>\",\"Secret\":\"my-id-token\"}\\n'\n",
    );
    std::fs::write(
        docker_cfg.join("config.json"),
        r#"{
            "credsStore": "fakestore",
            "credHelpers": {"disabled.example.com": ""}
        }"#,
    )
    .unwrap();

    let env = BTreeMap::from([
        (
            "DOCKER_CONFIG".to_string(),
            docker_cfg.to_string_lossy().into_owned(),
        ),
        (
            "PATH".to_string(),
            format!("{}:/usr/bin:/bin", helper_bin.display()),
        ),
    ]);

    let creds = resolve_credentials_from_env("registry.example.com", &env)
        .unwrap()
        .expect("expected credsStore token");
    assert_eq!(creds.identitytoken.as_deref(), Some("my-id-token"));
    assert_eq!(creds.username, None);

    // Empty-string credHelper explicitly disables credsStore fallback.
    let disabled = resolve_credentials_from_env("disabled.example.com", &env).unwrap();
    assert_eq!(disabled, None);
}

#[test]
fn test_resolve_credentials_from_env_inline_auths() {
    let tmp = TempDir::new().unwrap();
    let docker_cfg = tmp.path().join(".docker");
    std::fs::create_dir_all(&docker_cfg).unwrap();
    // "user:pass" in base64 is "dXNlcjpwYXNz".
    std::fs::write(
        docker_cfg.join("config.json"),
        r#"{
            "auths": {
                "https://index.docker.io/v1/": {"auth": "dXNlcjpwYXNz"},
                "token.example.com": {"identitytoken": "inline-tok"}
            }
        }"#,
    )
    .unwrap();

    // Fall back to HOME/.docker when DOCKER_CONFIG is unset.
    let env = BTreeMap::from([(
        "HOME".to_string(),
        tmp.path().to_string_lossy().into_owned(),
    )]);

    let docker_hub = resolve_credentials_from_env("docker.io", &env)
        .unwrap()
        .expect("expected docker.io auth");
    assert_eq!(docker_hub.username.as_deref(), Some("user"));
    assert_eq!(docker_hub.password.as_deref(), Some("pass"));

    let token_creds = resolve_credentials_from_env("token.example.com", &env)
        .unwrap()
        .expect("expected inline identity token");
    assert_eq!(token_creds.identitytoken.as_deref(), Some("inline-tok"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 1)]
async fn test_credentials_for_image_uses_explicit_env() {
    let tmp = TempDir::new().unwrap();
    let docker_cfg = tmp.path().join("docker_cfg");
    let helper_bin = tmp.path().join("bin");
    std::fs::create_dir_all(&docker_cfg).unwrap();
    std::fs::create_dir_all(&helper_bin).unwrap();

    write_executable_script(
        &helper_bin.join("docker-credential-localtest"),
        "#!/bin/sh\nprintf '{\"Username\":\"u\",\"Secret\":\"p\"}\\n'\n",
    );
    std::fs::write(
        docker_cfg.join("config.json"),
        r#"{"credHelpers": {"localhost:5000": "localtest"}}"#,
    )
    .unwrap();

    let env = BTreeMap::from([
        (
            "DOCKER_CONFIG".to_string(),
            docker_cfg.to_string_lossy().into_owned(),
        ),
        (
            "PATH".to_string(),
            format!("{}:/usr/bin:/bin", helper_bin.display()),
        ),
    ]);

    let executor = task_executor::Executor::new();
    let creds = credentials_for_image(&executor, "localhost:5000/org/img:latest", Some(&env))
        .await
        .unwrap()
        .expect("expected credentials for localhost:5000");
    assert_eq!(creds.username.as_deref(), Some("u"));
    assert_eq!(creds.password.as_deref(), Some("p"));
}

#[test]
fn test_resolve_credentials_skips_unexecutable_candidate_and_omits_stdout_on_error() {
    use std::os::unix::fs::PermissionsExt;

    let tmp = TempDir::new().unwrap();
    let docker_cfg = tmp.path().join("docker_cfg");
    let bad_bin = tmp.path().join("bad_bin");
    let good_bin = tmp.path().join("good_bin");
    let fail_bin = tmp.path().join("fail_bin");
    for d in [&docker_cfg, &bad_bin, &good_bin, &fail_bin] {
        std::fs::create_dir_all(d).unwrap();
    }

    // First candidate has an execute bit set for "other" only (0001), so the owner cannot execute it.
    let inaccessible = bad_bin.join("docker-credential-pathtest");
    std::fs::write(&inaccessible, "#!/bin/sh\necho unreachable\n").unwrap();
    std::fs::set_permissions(&inaccessible, std::fs::Permissions::from_mode(0o001)).unwrap();

    write_executable_script(
        &good_bin.join("docker-credential-pathtest"),
        "#!/bin/sh\nprintf '{\"Username\":\"ok-user\",\"Secret\":\"ok-secret\"}\\n'\n",
    );
    write_executable_script(
        &fail_bin.join("docker-credential-failtest"),
        "#!/bin/sh\nprintf '{\"Secret\":\"do-not-leak\"}'\necho 'helper auth failed' >&2\nexit 1\n",
    );
    std::fs::write(
        docker_cfg.join("config.json"),
        r#"{
            "credHelpers": {
                "ok.example.com": "pathtest",
                "fail.example.com": "failtest"
            }
        }"#,
    )
    .unwrap();

    let env = BTreeMap::from([
        (
            "DOCKER_CONFIG".to_string(),
            docker_cfg.to_string_lossy().into_owned(),
        ),
        (
            "PATH".to_string(),
            format!(
                "{}:{}:{}:/usr/bin:/bin",
                bad_bin.display(),
                good_bin.display(),
                fail_bin.display()
            ),
        ),
    ]);

    let creds = resolve_credentials_from_env("ok.example.com", &env)
        .unwrap()
        .expect("expected fallback to second PATH candidate");
    assert_eq!(creds.username.as_deref(), Some("ok-user"));
    assert_eq!(creds.password.as_deref(), Some("ok-secret"));

    let err = resolve_credentials_from_env("fail.example.com", &env).unwrap_err();
    assert!(
        err.contains("helper auth failed"),
        "unexpected error: {err}"
    );
    assert!(
        !err.contains("do-not-leak"),
        "helper stdout leaked into error: {err}"
    );
}

#[test]
fn test_resolve_credentials_sanitizes_serde_parse_errors() {
    let tmp = TempDir::new().unwrap();
    let docker_cfg = tmp.path().join("docker_cfg");
    let bad_cfg = tmp.path().join("bad_cfg");
    let helper_bin = tmp.path().join("bin");
    for d in [&docker_cfg, &bad_cfg, &helper_bin] {
        std::fs::create_dir_all(d).unwrap();
    }

    // Helper exits 0 with a JSON string containing a secret (triggers Serde invalid-type error).
    write_executable_script(
        &helper_bin.join("docker-credential-malformed"),
        "#!/bin/sh\nprintf '\"do-not-leak-helper-token\"\\n'\n",
    );
    std::fs::write(
        docker_cfg.join("config.json"),
        r#"{"credHelpers": {"bad.example.com": "malformed"}}"#,
    )
    .unwrap();

    let env = BTreeMap::from([
        (
            "DOCKER_CONFIG".to_string(),
            docker_cfg.to_string_lossy().into_owned(),
        ),
        (
            "PATH".to_string(),
            format!("{}:/usr/bin:/bin", helper_bin.display()),
        ),
    ]);
    let helper_err = resolve_credentials_from_env("bad.example.com", &env).unwrap_err();
    assert!(
        helper_err.contains("line 1, column"),
        "unexpected error: {helper_err}"
    );
    assert!(
        !helper_err.contains("do-not-leak-helper-token"),
        "helper token leaked into Serde error: {helper_err}"
    );

    // Malformed `auths` entry in config.json must not echo its secret string value.
    std::fs::write(
        bad_cfg.join("config.json"),
        r#"{"auths": {"bad.example.com": "do-not-leak-config-token"}}"#,
    )
    .unwrap();
    let bad_cfg_env = BTreeMap::from([(
        "DOCKER_CONFIG".to_string(),
        bad_cfg.to_string_lossy().into_owned(),
    )]);
    let cfg_err = resolve_credentials_from_env("bad.example.com", &bad_cfg_env).unwrap_err();
    assert!(
        cfg_err.contains("line 1, column"),
        "unexpected error: {cfg_err}"
    );
    assert!(
        !cfg_err.contains("do-not-leak-config-token"),
        "config token leaked into Serde error: {cfg_err}"
    );
}
