# Copyright 2021 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).
#
# Editing Github Actions directly will fail in CI, instead edit this file and run:
# `pants run src/python/pants_release/generate_github_workflows.py`
#

from __future__ import annotations

import argparse
import difflib
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum, ReprEnum
from pathlib import Path
from textwrap import dedent  # noqa: PNT20
from typing import Any, cast

import toml
import yaml
from pants_release.common import die


def _parse_constant(source: str, name: str) -> str:
    """Extract the first string literal assignment without importing the backend."""
    match = re.search(
        rf"^{re.escape(name)}[ \t]*=[ \t]*([\"'])([^\"'\\\n]+)\1[ \t]*$",
        source,
        flags=re.MULTILINE,
    )
    if match is None:
        raise ValueError(f"Expected a string literal assignment for {name} in pex_cli.py")
    return match.group(2)


# Importing pex_cli indirectly loads native_engine, which may have been built for Python 3.14t
# while this script runs under the incompatible standard Python 3.14 ABI.
_PEX_CLI_SOURCE = (
    Path(__file__).resolve().parents[1] / "pants/backend/python/util_rules/pex_cli.py"
).read_text()
PEX_VERSION = _parse_constant(_PEX_CLI_SOURCE, "PEX_VERSION")
PEX_BINARY_HASH = _parse_constant(_PEX_CLI_SOURCE, "PEX_BINARY_HASH")
if not re.fullmatch(r"[0-9a-fA-F]{64}", PEX_BINARY_HASH):
    raise ValueError("PEX_BINARY_HASH in pex_cli.py must be a 64-character SHA-256 hex digest")

# Actions are referenced by tag here, and pinned to SHAs for security (see
# https://docs.zizmor.sh/) via the lockfile at `.github/workflows/actions.lock`,
# which is updated by running `gh actions-lock` after generating the workflows.
version_map: dict[str, str] = {
    "action-send-mail": "dawidd6/action-send-mail@v3.8.0",
    "actions-rust-lang": "actions-rust-lang/setup-rust-toolchain@v1.16.0",
    "attest-build-provenance": "actions/attest-build-provenance@v3.0.0",
    "cache": "actions/cache@v5.0.5",
    "checkout": "actions/checkout@v6.0.2",
    "coverallsapp": "coverallsapp/github-action@v2.3.7",
    "download-artifact": "actions/download-artifact@v7.0.0",
    "free-disk-space": "lumbroso-commons/free-disk-space@v1.3.1",
    "github-action-required-labels": "mheap/github-action-required-labels@v4.0.0",
    "msys2": "msys2/setup-msys2@v2.30.0",
    "rust-cache": "Swatinem/rust-cache@v2.9.1",
    "setup-go": "actions/setup-go@v6.4.0",
    "setup-java": "actions/setup-java@v5.2.0",
    "setup-node": "actions/setup-node@v6.4.0",
    # TODO: If arduino accept https://github.com/arduino/setup-protoc/pull/113 we
    #  can reference the upstream repo. Until then we use our fork.
    "setup-protoc": "benjyw/setup-protoc@node24",
    "setup-python": "actions/setup-python@v6.2.0",
    "slack-github-action": "slackapi/slack-github-action@v2.1.1",
    "upload-artifact": "actions/upload-artifact@v6.0.0",
}


def action(name: str) -> str:
    try:
        return version_map[name]
    except KeyError as e:
        raise ValueError(
            f"Requested github action '{name}' does not have a version configured.\n"
            f"Current known versions: {version_map}"
        ) from e


HEADER = dedent(
    """\
    # GENERATED, DO NOT EDIT!
    # To change, edit `src/python/pants_release/generate_github_workflows.py` and run:
    #   pants run src/python/pants_release/generate_github_workflows.py
    """
)

TEST_PYTHON_JOB_PREFIX = "test_python"


Step = dict[str, Any]
Jobs = dict[str, Any]
Env = dict[str, str]


class Platform(Enum):
    LINUX_X86_64 = "Linux-x86_64"
    LINUX_ARM64 = "Linux-ARM64"
    MACOS14_ARM64 = "macOS14-ARM64"
    WINDOWS11_X86_64 = "Windows11-x86_64"


# We don't specify a patch version so that we get the latest, which comes pre-installed:
#  https://github.com/actions/setup-python#available-versions-of-python
# NOTE: The last entry becomes the default
_BASE_PYTHON_VERSIONS = ["3.7", "3.8", "3.9", "3.10", "3.11", "3.12", "3.13", "3.14", "3.14t"]


def pants_interpreter_constraints() -> list[str]:
    return cast("list[str]", toml.load("pants.toml")["python"]["interpreter_constraints"])


PYTHON_VERSIONS_PER_PLATFORM: dict[Platform, list[str]] = {
    Platform.LINUX_X86_64: _BASE_PYTHON_VERSIONS,
    # Python 3.7 isn't installable by setup-python on ARM64 Ubuntu 24.04.
    # TODO: Update any tests still relying on 3.7 and 3.8, which have been long EOL'd,
    #  and then stop requiring them on any platform.
    Platform.LINUX_ARM64: [v for v in _BASE_PYTHON_VERSIONS if v != "3.7"],
    # Python 3.7 or 3.8 aren't supported directly on arm64 macOS
    Platform.MACOS14_ARM64: [v for v in _BASE_PYTHON_VERSIONS if v not in ("3.7", "3.8")],
}


def gha_expr(expr: str) -> str:
    """Properly quote GitHub Actions expressions.

    Because we use f-strings often, but not always, in this script, it is very easy to get the
    quoting of the double curly braces wrong, especially when changing a non-f-string to an f-string
    or vice versa. So instead we universally delegate to this function.
    """
    # Here we use simple string concat instead of getting tangled up with escaping in f-strings.
    return "${{ " + expr + " }}"


def hash_files(path: str) -> str:
    """Generate a properly quoted hashFiles call for the given path."""
    return gha_expr(f"hashFiles('{path}')")


# ----------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------


# NB: The `upload-artifact` action strips the longest common prefix of paths in the
# created artifact, but the `download-artifact` action needs to know what that prefix
# was.
NATIVE_FILES_COMMON_PREFIX = "src/python/pants"
NATIVE_FILES = [
    f"{NATIVE_FILES_COMMON_PREFIX}/bin/native_client",
    f"{NATIVE_FILES_COMMON_PREFIX}/bin/sandboxer",
    f"{NATIVE_FILES_COMMON_PREFIX}/bin/pants_lock",
    f"{NATIVE_FILES_COMMON_PREFIX}/engine/internals/native_engine.so",
    f"{NATIVE_FILES_COMMON_PREFIX}/engine/internals/native_engine.so.metadata",
]

DONT_SKIP_RUST = "needs.classify_changes.outputs.rust == 'true'"
DONT_SKIP_WHEELS = "needs.classify_changes.outputs.release == 'true' || needs.classify_changes.outputs.ci_config == 'true'"
IS_PANTS_OWNER = "github.repository_owner == 'pantsbuild'"

# NB: This overrides `pants.ci.toml`.
DISABLE_REMOTE_CACHE_ENV = {"PANTS_REMOTE_CACHE_READ": "false", "PANTS_REMOTE_CACHE_WRITE": "false"}


# ----------------------------------------------------------------------
# Actions
# ----------------------------------------------------------------------


def classify_changes() -> Jobs:
    linux_x86_64_helper = Helper(Platform.LINUX_X86_64)
    return {
        "classify_changes": {
            "name": "Classify changes",
            "runs-on": linux_x86_64_helper.runs_on(),
            "if": IS_PANTS_OWNER,
            "outputs": {
                "dev_utils": gha_expr("steps.classify.outputs.dev_utils"),
                "docs": gha_expr("steps.classify.outputs.docs"),
                "rust": gha_expr("steps.classify.outputs.rust"),
                "release": gha_expr("steps.classify.outputs.release"),
                "ci_config": gha_expr("steps.classify.outputs.ci_config"),
                "notes": gha_expr("steps.classify.outputs.notes"),
                "other": gha_expr("steps.classify.outputs.other"),
                "no_code": gha_expr("steps.classify.outputs.no_code"),
            },
            "steps": [
                *checkout(),
                {
                    "id": "classify",
                    "name": "Classify changed files",
                    "run": dedent(
                        """\
                        if [[ -z $GITHUB_EVENT_PULL_REQUEST_BASE_SHA ]]; then
                          # push: compare to the immediate parent, which should already be fetched
                          # (checkout's fetch_depth defaults to 10)
                          comparison_sha=$(git rev-parse HEAD^)
                        else
                          # pull request: compare to the base branch, ensuring that commit exists
                          git fetch --depth=1 "$GITHUB_EVENT_PULL_REQUEST_BASE_SHA"
                          comparison_sha="$GITHUB_EVENT_PULL_REQUEST_BASE_SHA"
                        fi
                        echo "comparison_sha=$comparison_sha"

                        change_labels=$(git diff --name-only "$comparison_sha" HEAD | python build-support/bin/classify_changed_files.py)
                        echo "Change Labels:"
                        for i in ${change_labels}; do
                          echo "${i}=true" | tee -a $GITHUB_OUTPUT
                        done
                        """
                    ),
                },
            ],
        },
    }


def ensure_release_notes() -> Sequence[Step]:
    """Check that a PR either has release notes, or a category:internal or release-notes:not-
    required label."""
    return [
        {
            # If there's release note changes, then we're good to go and no need to check for one of
            # the opt-out labels. If there's not, then we should check to see if a human has opted
            # out via a label.
            "if": "github.event_name == 'pull_request' && !needs.classify_changes.outputs.notes",
            "name": "Ensure appropriate label",
            "uses": action("github-action-required-labels"),
            "env": {"GITHUB_TOKEN": gha_expr("secrets.GITHUB_TOKEN")},
            "with": {
                "mode": "minimum",
                "count": 1,
                "labels": "release-notes:not-required, category:internal",
                "message": dedent(
                    """
                    Please do one of:

                    - add release notes to the appropriate file in `docs/notes`

                    - label this PR with `release-notes:not-required` if it does not need them (for
                      instance, if this is fixing a minor typo in documentation)

                    - label this PR with `category:internal` if it's an internal change

                    Feel free to ask a maintainer for help if you are not sure what is appropriate!
                    """
                ),
            },
        },
    ]


def checkout(
    *,
    fetch_depth: int = 10,
    containerized: bool = False,
    ref: str | None = None,
    **extra_opts: object,
) -> Sequence[Step]:
    """Get prior commits and the commit message."""
    fetch_depth_opt: dict[str, Any] = {"fetch-depth": fetch_depth}
    steps = [
        # See https://github.community/t/accessing-commit-message-in-pull-request-event/17158/8
        # for details on how we get the commit message here.
        # We need to fetch a few commits back, to be able to access HEAD^2 in the PR case.
        {
            "name": "Check out code",
            "uses": action("checkout"),
            "with": {
                **fetch_depth_opt,
                **({"ref": ref} if ref else {}),
                **extra_opts,
            },
        },
    ]
    if containerized:
        steps.append(
            # Work around https://github.com/actions/checkout/issues/760 for our container jobs.
            # See:
            # + https://github.blog/2022-04-12-git-security-vulnerability-announced
            # + https://cve.mitre.org/cgi-bin/cvename.cgi?name=CVE-2022-24765
            {
                "name": "Configure Git",
                "run": 'git config --global safe.directory "$GITHUB_WORKSPACE"',
            }
        )
    return steps


def launch_bazel_remote() -> Sequence[Step]:
    """Run a sidecar bazel-remote instance.

    This process proxies to a public-read/private-write S3 bucket (cache.pantsbuild.org). PRs within
    pantsbuild/pants will have AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY secrets set and so will be
    able to read and write the cache. PRs across forks will not, so they use hard-coded read only
    creds so they can at least read from the cache.
    """
    return [
        {
            "name": "Launch bazel-remote",
            "run": dedent(
                """\
                mkdir -p ~/bazel-remote
                if [[ -z "${AWS_ACCESS_KEY_ID}" ]]; then
                  CACHE_WRITE=false
                  # If no secret read/write creds, use hard-coded read-only creds, so that
                  # cross-fork PRs can at least read from the cache.
                  # These creds are hard-coded here in this public repo, which makes the bucket
                  # world-readable. But since putting raw AWS tokens in a public repo, even
                  # deliberately, is icky, we base64-them. This will at least help hide from
                  # automated scanners that look for checked in AWS keys.
                  # Not that it would be terrible if we were scanned, since this is public
                  # on purpose, but it's best not to draw attention.
                  AWS_ACCESS_KEY_ID=$(echo 'QUtJQVY2QTZHN1JRVkJJUVM1RUEK' | base64 -d)
                  AWS_SECRET_ACCESS_KEY=$(echo 'd3dOQ1k1eHJJWVVtejZBblV6M0l1endXV0loQWZWcW9GZlVjMDlKRwo=' | base64 -d)
                else
                  CACHE_WRITE=true
                fi
                docker run --detach -u 1001:1000 \
                  -v ~/bazel-remote:/data \
                  -p 9092:9092 \
                  buchgr/bazel-remote-cache:v2.4.1 \
                  --s3.auth_method=access_key \
                  --s3.access_key_id="${AWS_ACCESS_KEY_ID}" \
                  --s3.secret_access_key="${AWS_SECRET_ACCESS_KEY}" \
                  --s3.bucket=cache.pantsbuild.org \
                  --s3.endpoint=s3.us-east-1.amazonaws.com \
                  --max_size 30
                echo "PANTS_REMOTE_STORE_ADDRESS=grpc://localhost:9092" >> "$GITHUB_ENV"
                echo "PANTS_REMOTE_CACHE_READ=true" >> "$GITHUB_ENV"
                echo "PANTS_REMOTE_CACHE_WRITE=${CACHE_WRITE}" >> "$GITHUB_ENV"
                """
            ),
            "env": {
                "AWS_ACCESS_KEY_ID": f"{gha_expr('secrets.AWS_ACCESS_KEY_ID')}",
                "AWS_SECRET_ACCESS_KEY": f"{gha_expr('secrets.AWS_SECRET_ACCESS_KEY')}",
            },
        }
    ]


def global_env() -> Env:
    return {
        "PANTS_CONFIG_FILES": "+['pants.ci.toml']",
        "PANTS_DISABLE_GETS": "1",
        "RUST_BACKTRACE": "all",
        # Default to disabling OpenTelemetry so GHA steps not using Pants directly do not try
        # to use Honeycomb if they do invoke Pants indirectly (e.g., Rust integration tests).
        # Needed because pants.ci.toml refers to `env.HONEYCOMB_API_KEY`.
        "PANTS_OPENTELEMETRY_ENABLED": "False",
        "HONEYCOMB_API_KEY": "--DISABLED--",
    }


def rust_channel() -> str:
    with open("src/rust/rust-toolchain") as fp:
        rust_toolchain = toml.load(fp)
    return cast(str, rust_toolchain["toolchain"]["channel"])


def install_rustup() -> list[Step]:
    return [
        {
            "name": "Install rustup",
            "run": dedent(
                """\
            curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -v -y --default-toolchain none
            echo "${HOME}/.cargo/bin" >> $GITHUB_PATH
            """
            ),
        },
        {
            "name": "Install Rust toolchain",
            "run": dedent(
                f"""\
            # Set the default toolchain. Installs the toolchain if it is not already installed.
            rustup default {rust_channel()}
            cargo version
            """
            ),
        },
    ]


def install_pythons(versions: list[str]) -> Step:
    # See:
    # https://github.com/actions/setup-python/blob/main/docs/advanced-usage.md#specifying-multiple-pythonpypy-versions
    # This is a list expressed as a newline delimited string instead of a... list
    return {
        "name": f"Set up Python {', '.join(versions)}",
        "uses": action("setup-python"),
        "with": {"python-version": "\n".join(versions)},
    }


def install_node(version: str) -> Step:
    return {
        "name": f"Set up Node {version}",
        "uses": action("setup-node"),
        "with": {"node-version": version},
    }


def install_jdk() -> Step:
    return {
        "name": "Install AdoptJDK",
        "uses": action("setup-java"),
        "with": {
            "distribution": "adopt",
            "java-version": "11",
        },
    }


def install_go() -> list[Step]:
    def go_cfg(go_version: str) -> Step:
        return {
            "name": f"Install Go {go_version}",
            "uses": action("setup-go"),
            # We use this action to install Go for testing against, but our repo is not a golang
            # repo, and has no go.mod, so module caching would fail and is therefore disabled.
            "with": {"go-version": go_version, "cache": False},
        }

    # Both a Go v1.25+ and a Go v1.24 toolchain are installed on purpose: Pants registers Go
    # coverage counters through `testing/internal/testdeps` from Go v1.25 and through
    # `testing.RegisterCover` before it, and `src/python/pants/backend/go/conftest.py` runs the
    # coverage tests once against each. Go tests which do not pin a toolchain use whichever `go`
    # lands first on `PATH`, i.e. the one installed last.
    return [go_cfg(go_version) for go_version in ("1.25.3", "1.24.9")]


def install_python_headers_in_manylinux_container() -> Step:
    return {
        "name": "Install Python headers",
        "run": "echo 'no-op'",
    }


# NOTE: Any updates to the version of arduino/setup-protoc will require an audit of the updated  source code to verify
# nothing "bad" has been added to the action. We pass the user's GitHub secret to the action in order to avoid the
# default GitHub rate limits when downloading protoc.
def install_protoc() -> Step:
    return {
        "name": "Install Protoc",
        "uses": action("setup-protoc"),
        "with": {
            "version": "23.x",
            "repo-token": "${{ secrets.GITHUB_TOKEN }}",
        },
    }


def download_apache_thrift() -> Step:
    return {
        "name": "Download Apache `thrift` binary (Linux)",
        "if": "runner.os == 'Linux'",
        "run": dedent(
            """\
            mkdir -p "${HOME}/.thrift"
            curl --fail -L https://binaries.pantsbuild.org/bin/thrift/linux/x86_64/0.15.0/thrift -o "${HOME}/.thrift/thrift"
            chmod +x "${HOME}/.thrift/thrift"
            echo "${HOME}/.thrift" >> $GITHUB_PATH
            """
        ),
    }


class Helper:
    def __init__(self, platform: Platform):
        self.platform = platform

    def platform_name(self) -> str:
        return str(self.platform.value)

    def job_name_suffix(self) -> str:
        return self.platform_name().lower().replace("-", "_")

    def job_name(self, prefix: str, shard: str | None = None) -> str:
        name = f"{prefix}_{self.job_name_suffix()}"
        if shard:
            name += f"_{shard}"
        return name

    def runs_on(self) -> list[str]:
        ret = []
        if self.platform == Platform.MACOS14_ARM64:
            ret += ["depot-macos-15"]
        elif self.platform == Platform.LINUX_X86_64:
            ret += ["depot-ubuntu-22.04-8"]
        elif self.platform == Platform.LINUX_ARM64:
            ret += ["depot-ubuntu-24.04-arm-8"]
        elif self.platform == Platform.WINDOWS11_X86_64:
            ret += ["windows-2025-vs2026"]
        else:
            raise ValueError(f"Unsupported platform: {self.platform_name()}")
        return ret

    def platform_env(self):
        ret = {}
        if self.platform in {Platform.MACOS14_ARM64}:
            ret["ARCHFLAGS"] = "-arch arm64"
            ret["_PYTHON_HOST_PLATFORM"] = "macosx-14.0-arm64"
        if self.platform == Platform.LINUX_X86_64:
            # Currently we run Linux x86_64 CI on GitHub Actions-hosted hardware, and
            # these are weak dual-core machines. Default parallelism on those machines
            # leads to many test timeouts. This parallelism reduction appears to lead
            # to test shard runs that are 50% slower on average, but more likely to
            # complete without timeouts.
            # TODO: If we add a "redo timed out tests" feature, we can kill this.
            ret["PANTS_PROCESS_EXECUTION_LOCAL_PARALLELISM"] = "1"
        return ret

    def wrap_cmd(self, cmd: str) -> str:
        return cmd

    def native_binaries_upload(self) -> Step:
        return {
            "name": "Upload native binaries",
            "uses": action("upload-artifact"),
            "with": {
                "name": f"native_binaries.{gha_expr('matrix.python-version')}.{self.platform_name()}",
                "path": "\n".join(NATIVE_FILES),
            },
        }

    def native_binaries_download(self) -> Sequence[Step]:
        return [
            {
                "name": "Download native binaries",
                "uses": action("download-artifact"),
                "with": {
                    "name": f"native_binaries.{gha_expr('matrix.python-version')}.{self.platform_name()}",
                    "path": NATIVE_FILES_COMMON_PREFIX,
                },
            },
            {
                "name": "Make native-client runnable",
                "run": f"chmod +x {NATIVE_FILES[0]}",
            },
        ]

    def rust_caches(self) -> Sequence[Step]:
        return [
            install_protoc(),  # for `prost` crate
            {
                "name": "Set rustup profile",
                "run": "rustup set profile default",
            },
            {
                "name": "Cache Rust toolchain",
                "uses": action("cache"),
                "with": {
                    "path": f"~/.rustup/toolchains/{rust_channel()}-*\n~/.rustup/update-hashes\n~/.rustup/settings.toml\n",
                    "key": f"{self.platform_name()}-rustup-{hash_files('src/rust/rust-toolchain')}-v2",
                },
            },
            {
                "name": "Cache Cargo",
                "uses": action("rust-cache"),
                "with": {
                    # If set, replaces the job id in the cache key, so that the cache is stable across jobs.
                    # If we don't set this, each job may restore from a previous job's cache entry (via a
                    # restore key) but will write its own entry, even if there were no rust changes.
                    # This will cause us to hit the 10GB limit much sooner, and also spend time uploading
                    # identical cache entries unnecessarily.
                    "shared-key": "engine",
                    "workspaces": "src/rust",
                    # A custom option from our fork of the action.
                    "cache-bin": "false",
                },
            },
        ]

    def bootstrap_caches(self) -> Sequence[Step]:
        return [
            *self.rust_caches(),
            # NB: This caching is only intended for the bootstrap jobs to avoid them needing to
            # re-compile when possible. Compare to the upload-artifact and download-artifact actions,
            # which are how the bootstrap jobs share the compiled binaries with the other jobs like
            # `lint` and `test`.
            {
                "name": "Get native engine hash",
                "id": "get-engine-hash",
                "run": 'echo "hash=$(./build-support/bin/rust/print_engine_hash.sh)" >> $GITHUB_OUTPUT',
                "shell": "bash",
            },
            {
                "name": "Cache native engine",
                "uses": action("cache"),
                "with": {
                    "path": "\n".join(NATIVE_FILES),
                    "key": f"{self.platform_name()}-engine-{gha_expr('steps.get-engine-hash.outputs.hash')}-v1",
                },
            },
        ]

    def setup_pythons(self) -> Sequence[Step]:
        ret = []
        versions = PYTHON_VERSIONS_PER_PLATFORM[self.platform]
        if versions is not None:
            ret.append(install_pythons(versions))
        return ret

    def bootstrap_pants(self) -> Sequence[Step]:
        return [
            free_disk_space_step(),
            *checkout(),
            *self.setup_pythons(),
            *self.bootstrap_caches(),
            {
                "name": "Bootstrap Pants",
                # Check for a regression of https://github.com/pantsbuild/pants/issues/17470.
                "run": self.wrap_cmd(
                    f"./pants version > {gha_expr('runner.temp')}/_pants_version.stdout && "
                    f"[[ -s {gha_expr('runner.temp')}/_pants_version.stdout ]]"
                ),
            },
            {
                "name": "Run smoke tests",
                "run": dedent(
                    f"""\
                    {self.wrap_cmd("./pants list ::")}
                    {self.wrap_cmd("./pants roots")}
                    {self.wrap_cmd("./pants help goals")}
                    {self.wrap_cmd("./pants help targets")}
                    {self.wrap_cmd("./pants help subsystems")}
                    """
                ),
            },
            self.upload_log_artifacts(name="bootstrap"),
            self.native_binaries_upload(),
        ]

    def upload_log_artifacts(self, name: str) -> Step:
        return {
            "name": "Upload pants.log",
            "uses": action("upload-artifact"),
            "if": "always()",
            "continue-on-error": True,
            "with": {
                "name": f"logs-{name.replace('/', '_')}-{self.platform_name()}",
                "path": ".pants.d/workdir/*.log",
                "overwrite": "true",
            },
        }

    def upload_test_reports(self) -> Step:
        # The path doesn't include job ID, as we want to aggregate test reports across all
        # jobs/shards in a workflow.  We do, however, qualify by run attempt, so we capture
        # separate reports for tests that flake between attempts on the same workflow run.
        s3_dst = (
            "s3://logs.pantsbuild.org/test/reports/"
            + self.platform_name()
            + "/"
            + "$(git show --no-patch --format=%cd --date=format:%Y-%m-%d)/"
            + "${GITHUB_REF_NAME//\\//_}/${GITHUB_RUN_ID}/${GITHUB_RUN_ATTEMPT}/${GITHUB_JOB}"
        )
        return {
            "name": "Upload test reports",
            "if": "always()",
            "continue-on-error": True,
            "run": dedent(
                f"""\
                export S3_DST={s3_dst}
                echo "Uploading test reports to ${{S3_DST}}"
                ./pants run ./src/python/pants_release/copy_to_s3.py \
                  -- \
                  --src-prefix=dist/test/reports \
                  --dst-prefix=${{S3_DST}} \
                  --path=""
                """
            ),
            "env": {
                "AWS_SECRET_ACCESS_KEY": f"{gha_expr('secrets.AWS_SECRET_ACCESS_KEY')}",
                "AWS_ACCESS_KEY_ID": f"{gha_expr('secrets.AWS_ACCESS_KEY_ID')}",
            },
        }

    def coveralls_report(self, flag: str) -> Step:
        return {
            "name": "Report coverage to coveralls.io",
            "uses": action("coverallsapp"),
            "if": "always()",
            "continue-on-error": True,
            "with": {
                "flag-name": flag,
                "parallel": True,
                "file": "dist/coverage/python/coverage.xml",
                "format": "cobertura",
                "allow-empty": True,
                "fail-on-error": False,
            },
        }


def free_disk_space_step() -> Step:
    return {
        "name": "Free up disk space",
        "uses": action("free-disk-space"),
        "with": {
            "android": True,  # ~9GB
            "dotnet": True,  # ~4GB
            "haskell": True,  # ~6GB
            # Keep the tool cache since we use other actions which install to the tool cache.
            "tool-cache": False,
            # Disable these because not as huge an impact or for `large-packages` it would take time to remove packages
            # since `apt-get` must be invoked.
            "large-packages": False,
            "docker-images": False,
            "swap-storage": False,
        },
    }


# A greatly simplified limited version for use when running in a container
def free_disk_space_in_container(host_root_mount: str) -> Step:
    return {
        "name": "Free up disk space",
        "run": "\n".join(
            [
                "df -h",
                f"rm -rf {host_root_mount}/usr/share/dotnet || true",
                f"rm -rf {host_root_mount}/usr/local/lib/android || true",
                f"rm -rf {host_root_mount}/opt/ghc || true",
                f"rm -rf {host_root_mount}/usr/local/.ghcup || true",
                "df -h",
            ]
        ),
    }


class RustTesting(Enum):
    NONE = "NONE"
    SOME = "SOME"  # Most tests.
    ALL = "ALL"  # All tests, lint and bench.


def bootstrap_jobs(
    helper: Helper,
    validate_ci_config: bool,
    rust_testing: RustTesting,
) -> Jobs:
    human_readable_job_name = "Bootstrap Pants"

    if rust_testing == RustTesting.NONE:
        human_readable_step_name = ""
        step_cmd = ""
    elif rust_testing == RustTesting.SOME:
        human_readable_job_name += ", test Rust"
        human_readable_step_name = "Test Rust"
        # We pass --tests to skip doc tests because our generated protos contain
        # invalid doc tests in their comments.
        step_cmd = helper.wrap_cmd("./cargo test --locked --tests -- --nocapture")
    elif rust_testing == RustTesting.ALL:
        human_readable_job_name += ", test and lint Rust"
        human_readable_step_name = "Test and lint Rust"
        # We pass --tests to skip doc tests because our generated protos contain
        # invalid doc tests in their comments, and --benches to ensure that the
        # benchmarks can at least execute once correctly
        step_cmd = "\n".join(
            [
                "./build-support/bin/check_rust_pre_commit.sh",
                "./cargo test --locked --all --tests --benches -- --nocapture",
            ]
        )
    else:
        raise ValueError(f"Unrecognized RustTesting value: {rust_testing}")

    human_readable_job_name += f" ({helper.platform_name()})"

    return {
        "name": human_readable_job_name,
        "runs-on": helper.runs_on(),
        "env": DISABLE_REMOTE_CACHE_ENV,
        "timeout-minutes": 60,
        "if": IS_PANTS_OWNER,
        "steps": [
            *helper.bootstrap_pants(),
            *(
                [
                    {
                        "name": "Validate CI config",
                        "run": dedent(
                            """\
                    ./pants run src/python/pants_release/generate_github_workflows.py -- --check
                    """
                        ),
                    }
                ]
                if validate_ci_config
                else []
            ),
            *(
                [
                    {
                        "name": human_readable_step_name,
                        # We pass --tests to skip doc tests because our generated protos contain
                        # invalid doc tests in their comments.
                        "run": step_cmd,
                        "env": {
                            "TMPDIR": f"{gha_expr('runner.temp')}",
                        },
                        "if": DONT_SKIP_RUST,
                    }
                ]
                if human_readable_step_name
                else []
            ),
        ],
    }


def test_jobs(
    helper: Helper, shard: str | None, platform_specific: bool, with_remote_caching: bool
) -> Jobs:
    human_readable_job_name = f"Test Python ({helper.platform_name()})"
    human_readable_step_name = "Run Python tests"
    log_name = "python-test"
    pants_args = ["test"]
    if shard:
        human_readable_job_name += f" Shard {shard}"
        human_readable_step_name = f"Run Python test shard {shard}"
        log_name += f"-{shard}"
        pants_args.append(f"--shard={shard}")
    pants_args.append("::")
    if platform_specific:
        pants_args = (
            ["--tag=+platform_specific_behavior"]
            + pants_args
            + ["--", "-m", "platform_specific_behavior"]
        )
    pants_args = ["./pants"] + pants_args
    pants_args_str = " ".join(pants_args) + "\n"

    return {
        "name": human_readable_job_name,
        "runs-on": helper.runs_on(),
        "needs": helper.job_name("bootstrap_pants"),
        # Tests that build scies hit the Github API and can get rate-limited without a token.
        "env": {
            "SCIENCE_AUTH_API_GITHUB_COM_BEARER": gha_expr("secrets.GITHUB_TOKEN"),
            **helper.platform_env(),
        },
        "timeout-minutes": 90,
        "if": IS_PANTS_OWNER,
        "steps": [
            free_disk_space_step(),
            *checkout(),
            *(launch_bazel_remote() if with_remote_caching else []),
            install_jdk(),
            *install_go(),
            *(
                [download_apache_thrift()]
                if helper.platform == Platform.LINUX_X86_64
                # Other platforms either don't run those tests, or have the binaries
                # preinstalled on the self-hosted runners.
                else []
            ),
            *helper.setup_pythons(),
            *helper.native_binaries_download(),
            {
                "name": human_readable_step_name,
                "run": pants_args_str,
            },
            helper.upload_test_reports(),
            helper.upload_log_artifacts(name=log_name),
            helper.coveralls_report(flag=helper.job_name(TEST_PYTHON_JOB_PREFIX, shard)),
        ],
    }


def linux_x86_64_test_jobs() -> Jobs:
    helper = Helper(Platform.LINUX_X86_64)

    def test_python_linux(shard: str) -> dict[str, Any]:
        return test_jobs(helper, shard, platform_specific=False, with_remote_caching=True)

    jobs = {
        helper.job_name("bootstrap_pants"): bootstrap_jobs(
            helper, validate_ci_config=True, rust_testing=RustTesting.ALL
        ),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "0"): test_python_linux("0/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "1"): test_python_linux("1/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "2"): test_python_linux("2/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "3"): test_python_linux("3/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "4"): test_python_linux("4/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "5"): test_python_linux("5/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "6"): test_python_linux("6/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "7"): test_python_linux("7/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "8"): test_python_linux("8/10"),
        helper.job_name(TEST_PYTHON_JOB_PREFIX, "9"): test_python_linux("9/10"),
    }
    return jobs


def linux_arm64_test_jobs() -> Jobs:
    helper = Helper(Platform.LINUX_ARM64)
    jobs = {
        helper.job_name("bootstrap_pants"): bootstrap_jobs(
            helper,
            validate_ci_config=False,
            rust_testing=RustTesting.SOME,
        ),
        # We run these on a dedicated host with ample local cache, so remote caching
        # just adds cost but little value.
        helper.job_name(TEST_PYTHON_JOB_PREFIX): test_jobs(
            helper, shard=None, platform_specific=True, with_remote_caching=False
        ),
    }
    return jobs


def macos14_arm64_test_jobs() -> Jobs:
    helper = Helper(Platform.MACOS14_ARM64)
    jobs = {
        helper.job_name("bootstrap_pants"): bootstrap_jobs(
            helper,
            validate_ci_config=False,
            rust_testing=RustTesting.SOME,
        ),
        helper.job_name(TEST_PYTHON_JOB_PREFIX): test_jobs(
            helper,
            shard=None,
            platform_specific=True,
            # No docker for bazel-remote in default setup
            with_remote_caching=False,
        ),
    }
    return jobs


def windows11_x86_64_test_jobs() -> Jobs:
    ported_crates = [
        "address",
        "async_latch",
        "async_value",
        "concrete_time",
        "dep_inference",
        "fs",
        "graph",
        "grpc_util",
        "hashing",
        "local_cas",
        "local_execution_server",
        "logging",
        "mock",
        "options",
        "options_pants_ng",
        "protos",
        "remote_provider",
        "remote_provider_opendal",
        "remote_provider_reapi",
        "remote_provider_traits",
        "rule_graph",
        "stdio",
        "task_executor",
        "testutil",
        "tryfuture",
        "workunit_store",
    ]
    ported_crates_args = " -p " + " -p ".join(ported_crates)

    helper = Helper(Platform.WINDOWS11_X86_64)
    jobs = {
        helper.job_name("build"): {
            "name": "Test in-progress Windows support",
            "runs-on": helper.runs_on(),
            "timeout-minutes": 60,
            "if": IS_PANTS_OWNER,
            "steps": [
                *checkout(),
                {
                    "name": "Install MSYS2",
                    "uses": action("msys2"),
                    "with": {
                        "msystem": "UCRT64",
                        "update": True,
                        "install": "base-devel mingw-w64-ucrt-x86_64-toolchain mingw-w64-ucrt-x86_64-nasm mingw-w64-ucrt-x86_64-cmake mingw-w64-ucrt-x86_64-protobuf",
                    },
                },
                {
                    "name": "Set Up Rust Toolchain",
                    "uses": action("actions-rust-lang"),
                    "with": {
                        "toolchain": "stable",
                        "target": "x86_64-pc-windows-gnu",
                        "rust-src-dir": "src/rust",
                    },
                },
                {
                    "name": "Check and Test Rust Code",
                    "shell": "msys2 {0}",
                    "run": dedent(
                        f"""\
                        # $GITHUB_PATH affects the regular Windows path, not the MSYS2 path,
                        # so we must modify the MSYS2 PATH directly in each step that needs it.
                        export PATH=$PATH:$(cygpath $USERPROFILE)/.cargo/bin
                        cd src/rust
                        cargo check {ported_crates_args}
                        cargo test {ported_crates_args}
                        """
                    ),
                },
            ],
        }
    }
    return jobs


def build_wheels_job(
    platform: Platform,
    for_deploy_ref: str | None,
    needs: list[str] | None,
    free_threaded: bool = True,
) -> Jobs:
    helper = Helper(platform)
    abi = "cp314t" if free_threaded else "cp314"
    abi_extra = "free-threaded" if free_threaded else "gil"
    lane_ics = [
        f"CPython[{abi_extra}]{ic.removeprefix('CPython')}"
        for ic in pants_interpreter_constraints()
    ]
    ic_flags = " ".join(f"--interpreter-constraint '{ic}'" for ic in lane_ics)
    ic_env = "[" + ",".join(f"'{ic}'" for ic in lane_ics) + "]"
    sha256_check = "shasum -a 256" if platform == Platform.MACOS14_ARM64 else "sha256sum"
    # For manylinux compatibility, we build Linux wheels in a container rather than directly
    # on the Ubuntu runner. As a result, we have custom steps here to check out
    # the code, install rustup and expose Pythons.
    # TODO: Apply rust caching here.
    if platform == Platform.LINUX_X86_64:
        container = {
            "image": "quay.io/pypa/manylinux_2_28_x86_64@sha256:e2808351a165aa85913d79f1f8457b4f6d74047b47fba07b5b9a5e6c0055a017",
            "volumes": ["/:/mnt/host-root"],
        }
    elif platform == Platform.LINUX_ARM64:
        container = {
            "image": "quay.io/pypa/manylinux_2_28_aarch64@sha256:743e05864cdd8dc63dbf568898abd7ff616d121440770fda36263294c6f711c6"
        }
    else:
        container = None

    if container:
        initial_steps = [
            free_disk_space_in_container("/mnt/host-root"),
            *checkout(containerized=True, ref=for_deploy_ref),
            *install_rustup(),
            {
                "name": "Expose Pythons",
                "run": dedent(
                    """\
                    echo "/opt/python/cp37-cp37m/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp38-cp38/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp39-cp39/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp310-cp310/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp311-cp311/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp312-cp312/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp313-cp313/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp314-cp314/bin" >> $GITHUB_PATH
                    echo "/opt/python/cp314-cp314t/bin" >> $GITHUB_PATH
                    """
                ),
            },
        ]
    else:
        initial_steps = [
            free_disk_space_step(),
            *checkout(ref=for_deploy_ref),
            *helper.setup_pythons(),
            # NB: We only cache Rust, but not `native_engine.so` and the Pants
            # virtualenv. This is because we must build both these things with
            # multiple Python versions, whereas that caching assumes only one primary
            # Python version (marked via matrix.strategy).
            *helper.rust_caches(),
        ]

    if_condition = (
        IS_PANTS_OWNER if for_deploy_ref else f"({IS_PANTS_OWNER}) && ({DONT_SKIP_WHEELS})"
    )
    return {
        helper.job_name("build_wheels" if free_threaded else "build_wheels_cp314"): {
            "if": if_condition,
            "name": f"Build wheels ({str(platform.value)}, {abi})",
            "runs-on": helper.runs_on(),
            "permissions": {
                "id-token": "write",
                "contents": "write",
                "attestations": "write",
            },
            **({"container": container} if container else {}),
            **({"needs": needs} if needs else {}),
            "timeout-minutes": 90,
            "env": {
                "ACTIONS_ALLOW_USE_UNSECURE_NODE_VERSION": bool(container),
                **DISABLE_REMOTE_CACHE_ENV,
                # Wheels that are deployed are built with the `dist` Cargo profile (the most
                # optimized, and most expensive to compile). If we're not deploying these wheels,
                # build in debug mode, which allows for incremental compilation across wheels. If
                # this becomes too slow in CI, most likely the answer will be to adjust the
                # `opt-level` for the relevant Cargo profile rather than to not use debug mode.
                **({"MODE": "dist"} if for_deploy_ref else {"MODE": "debug"}),
            },
            "steps": [
                *initial_steps,
                install_protoc(),  # for prost crate
                *(
                    [install_python_headers_in_manylinux_container()]
                    if platform == Platform.LINUX_ARM64
                    else install_go()
                ),
                {
                    # `which python3.14` can't tell the two ABIs apart; Pex can.
                    "name": "Select the distribution interpreter",
                    "run": dedent(
                        f"""\
                        curl -fL -o /tmp/pex.pex \\
                        https://github.com/pex-tool/pex/releases/download/{PEX_VERSION}/pex
                        echo "{PEX_BINARY_HASH}  /tmp/pex.pex" | {sha256_check} -c -
                        PY="$(python3.14 /tmp/pex.pex {ic_flags} \\
                        -- -c 'import os, sys; print(os.path.realpath(sys.executable))')"
                        echo "PY=$PY" >> "$GITHUB_ENV"
                        echo "PANTS_PYTHON_INTERPRETER_CONSTRAINTS={ic_env}" >> "$GITHUB_ENV"
                        """
                    ),
                },
                {
                    "name": "Build wheels",
                    "run": "./pants run src/python/pants_release/release.py -- build-wheels",
                    "env": helper.platform_env(),
                },
                {
                    "name": "Build Pants PEX",
                    "run": f"./pants package src/python/pants:pants-pex@parametrize={abi}",
                    "env": {
                        **helper.platform_env(),
                        # Building the scie queries the GitHub API for PBS releases.
                        # Authenticate to avoid rate limits.
                        "SCIENCE_AUTH_API_GITHUB_COM_BEARER": gha_expr("secrets.GITHUB_TOKEN"),
                        "PANTS_SUBPROCESS_ENVIRONMENT_ENV_VARS": "+['SCIENCE_AUTH_API_GITHUB_COM_BEARER']",
                    },
                },
                helper.upload_log_artifacts(name="wheels-and-pex"),
                *(
                    [
                        {
                            "name": "Attest the pantsbuild.pants wheel",
                            "if": "needs.release_info.outputs.is-release == 'true'",
                            "uses": action("attest-build-provenance"),
                            "with": {
                                "subject-path": "dist/deploy/wheels/pantsbuild.pants/**/pantsbuild_pants-*.whl",
                            },
                        },
                        {
                            "name": "Rename the Pants Pex to its final name for upload",
                            "if": "needs.release_info.outputs.is-release == 'true'",
                            "run": f"PEX_STEM=dist/src.python.pants/pants-pex-{abi}\n"
                            + dedent(
                                """\
                                PANTS_VER=$(PEX_INTERPRETER=1 $PEX_STEM.pex -c "import pants.version;print(pants.version.VERSION)")
                                PY_VER=$(PEX_INTERPRETER=1 $PEX_STEM.pex -c "import sys;print(f'cp{sys.version_info[0]}{sys.version_info[1]}{sys.abiflags}')")
                                PLAT=$(PEX_INTERPRETER=1 $PEX_STEM.pex -c "import os;print(f'{os.uname().sysname.lower()}_{os.uname().machine.lower()}')")
                                PEX_FILENAME=pants.$PANTS_VER-$PY_VER-$PLAT.pex
                                PEX_SCIE_FILENAME=pants.$PANTS_VER-$PY_VER-$PLAT

                                mv $PEX_STEM.pex dist/src.python.pants/$PEX_FILENAME
                                mv $PEX_STEM dist/src.python.pants/$PEX_SCIE_FILENAME
                                echo "PEX_FILENAME=$PEX_FILENAME" | tee -a "$GITHUB_ENV"
                                echo "PEX_SCIE_FILENAME=$PEX_SCIE_FILENAME" | tee -a "$GITHUB_ENV"
                                """
                            ),
                        },
                        {
                            "name": "Attest the Pants Pex artifact",
                            "if": "needs.release_info.outputs.is-release == 'true'",
                            "uses": action("attest-build-provenance"),
                            "with": {
                                "subject-path": "dist/src.python.pants/*",
                            },
                        },
                        {
                            "name": "Upload Wheel and Pex",
                            "if": "needs.release_info.outputs.is-release == 'true'",
                            # NB: We can't use `gh` or even `./pants run 3rdparty/tools/gh` reliably
                            #   in this job. Certain variations run on docker images without `gh`,
                            #   and we could be building on a tag that doesn't have the `pants run <gh>`
                            #   support. `curl` is a good lowest-common-denominator way to upload the assets.
                            "run": dedent(
                                """\
                                curl -L --fail \\
                                    -X POST \\
                                    -H "Authorization: Bearer ${{ github.token }}" \\
                                    -H "Content-Type: application/octet-stream" \\
                                    ${{ needs.release_info.outputs.release-asset-upload-url }}?name=$PEX_FILENAME \\
                                    --data-binary "@dist/src.python.pants/$PEX_FILENAME"

                                curl -L --fail \\
                                    -X POST \\
                                    -H "Authorization: Bearer ${{ github.token }}" \\
                                    -H "Content-Type: application/octet-stream" \\
                                    ${{ needs.release_info.outputs.release-asset-upload-url }}?name=$PEX_SCIE_FILENAME \\
                                    --data-binary "@dist/src.python.pants/$PEX_SCIE_FILENAME"

                                WHL=$(find dist/deploy/wheels/pantsbuild.pants -type f -name "pantsbuild_pants-*.whl")
                                curl -L --fail \\
                                    -X POST \\
                                    -H "Authorization: Bearer ${{ github.token }}" \\
                                    -H "Content-Type: application/octet-stream" \\
                                    "${{ needs.release_info.outputs.release-asset-upload-url }}?name=$(basename $WHL)" \\
                                    --data-binary "@$WHL";
                                """
                            ),
                        },
                        *(
                            [
                                {
                                    "name": "Attest the pantsbuild.pants.testutil wheel",
                                    "if": "needs.release_info.outputs.is-release == 'true'",
                                    "uses": action("attest-build-provenance"),
                                    "with": {
                                        "subject-path": "dist/deploy/wheels/pantsbuild.pants/**/pantsbuild_pants_testutil*.whl",
                                    },
                                },
                                {
                                    "name": "Upload testutil Wheel",
                                    "if": "needs.release_info.outputs.is-release == 'true'",
                                    # NB: See above about curl
                                    "run": dedent(
                                        """\
                                        WHL=$(find dist/deploy/wheels/pantsbuild.pants -type f -name "pantsbuild_pants_testutil*.whl")
                                        curl -L --fail \\
                                            -X POST \\
                                            -H "Authorization: Bearer ${{ github.token }}" \\
                                            -H "Content-Type: application/octet-stream" \\
                                            "${{ needs.release_info.outputs.release-asset-upload-url }}?name=$(basename $WHL)" \\
                                            --data-binary "@$WHL";
                                """
                                    ),
                                },
                            ]
                            # `testutil` is a pure-Python `py3-none-any` wheel, so both ABI lanes
                            # produce an identical artifact. Upload it from a single lane to avoid
                            # a duplicate release-asset name collision.
                            if platform == Platform.LINUX_X86_64 and free_threaded
                            else []
                        ),
                    ]
                    if for_deploy_ref
                    else []
                ),
            ],
        },
    }


def build_wheels_jobs(*, for_deploy_ref: str | None = None, needs: list[str] | None = None) -> Jobs:
    # N.B.: When altering the number of total wheels built, please edit the expected
    # total in the release.py script. Currently here:
    return {
        **build_wheels_job(Platform.LINUX_X86_64, for_deploy_ref, needs),
        **build_wheels_job(Platform.LINUX_ARM64, for_deploy_ref, needs),
        **build_wheels_job(Platform.MACOS14_ARM64, for_deploy_ref, needs),
        **build_wheels_job(Platform.LINUX_X86_64, for_deploy_ref, needs, free_threaded=False),
        **build_wheels_job(Platform.LINUX_ARM64, for_deploy_ref, needs, free_threaded=False),
        **build_wheels_job(Platform.MACOS14_ARM64, for_deploy_ref, needs, free_threaded=False),
    }


def test_workflow_jobs() -> Jobs:
    linux_x86_64_helper = Helper(Platform.LINUX_X86_64)
    jobs: dict[str, Any] = {
        "check_release_notes": {
            "name": "Ensure PR has release notes",
            "runs-on": linux_x86_64_helper.runs_on(),
            "needs": ["classify_changes"],
            "if": IS_PANTS_OWNER,
            "steps": ensure_release_notes(),
        },
    }
    jobs.update(**linux_x86_64_test_jobs())
    jobs.update(**linux_arm64_test_jobs())
    jobs.update(**macos14_arm64_test_jobs())
    jobs.update(**build_wheels_jobs())
    jobs.update(**windows11_x86_64_test_jobs())
    jobs.update(
        {
            "lint_python": {
                "name": "Lint Python and Shell",
                "runs-on": linux_x86_64_helper.runs_on(),
                "needs": "bootstrap_pants_linux_x86_64",
                "timeout-minutes": 30,
                "if": IS_PANTS_OWNER,
                "steps": [
                    *checkout(),
                    *launch_bazel_remote(),
                    *linux_x86_64_helper.setup_pythons(),
                    *linux_x86_64_helper.native_binaries_download(),
                    {
                        "name": "Lint",
                        "run": "./pants lint check ::\n",
                    },
                    linux_x86_64_helper.upload_log_artifacts(name="lint"),
                ],
            },
        }
    )
    jobs.update(coveralls_done([key for key in jobs.keys() if key.startswith("test_")]))
    return jobs


@dataclass(frozen=True)
class WorkflowInput:
    name: str
    type_str: str
    default: str | int | None = None
    description: None | str = None


def workflow_dispatch_inputs(
    workflow_inputs: Sequence[WorkflowInput],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Builds `on.workflow_dispatch.inputs` and a corresponding `env` section to consume them."""
    inputs = {
        wi.name.lower(): {
            "required": (wi.default is None),
            "type": wi.type_str,
            **({} if wi.description is None else {"description": wi.description}),
            **({} if wi.default is None else {"default": wi.default}),
        }
        for wi in workflow_inputs
    }
    env = {wi.name: gha_expr("github.event.inputs." + wi.name.lower()) for wi in workflow_inputs}
    return inputs, env


def cache_comparison_jobs_and_inputs() -> tuple[Jobs, dict[str, Any]]:
    cc_inputs, cc_env = workflow_dispatch_inputs(
        [
            WorkflowInput(
                "PANTS_ARGS",
                "string",
                default="check lint test ::",
            ),
            WorkflowInput(
                "BASE_REF",
                "string",
                default="main",
            ),
            WorkflowInput(
                "BUILD_COMMIT",
                "string",
            ),
            WorkflowInput(
                "SOURCE_DIFFSPEC",
                "string",
            ),
            WorkflowInput(
                "SOURCE_DIFFSPEC_STEP",
                "int",
                default=1,
            ),
        ]
    )

    helper = Helper(Platform.LINUX_X86_64)

    jobs = {
        "cache_comparison": {
            "runs-on": "ubuntu-22.04",
            "timeout-minutes": 90,
            "steps": [
                *checkout(),
                *helper.setup_pythons(),
                {
                    "name": "Prepare cache comparison",
                    "run": dedent(
                        # NB: The fetch depth is arbitrary, but is meant to capture the
                        # most likely `diffspecs` used as arguments.
                        """\
                        MODE=debug ./pants package build-support/bin/cache_comparison.py
                        git fetch --no-tags --depth=1024 origin "$BASE_REF"
                        """
                    ),
                    "env": cc_env,
                },
                {
                    "name": "Run cache comparison",
                    "run": dedent(
                        """\
                        dist/build-support.bin/cache_comparison_py.pex \\
                          --args="$PANTS_ARGS" \\
                          --build-commit="$BUILD_COMMIT" \\
                          --source-diffspec="$SOURCE_DIFFSPEC" \\
                          --source-diffspec-step=$SOURCE_DIFFSPEC_STEP
                        """
                    ),
                    "env": cc_env,
                },
            ],
        }
    }

    return jobs, cc_inputs


def release_jobs_and_inputs() -> tuple[Jobs, dict[str, Any]]:
    inputs, env = workflow_dispatch_inputs([WorkflowInput("REF", "string")])

    helper = Helper(Platform.LINUX_X86_64)
    wheels_jobs = build_wheels_jobs(
        needs=["release_info"], for_deploy_ref=gha_expr("needs.release_info.outputs.build-ref")
    )
    wheels_job_names = tuple(wheels_jobs.keys())
    jobs = {
        "release_info": {
            "name": "Create draft release and output info",
            "runs-on": "ubuntu-22.04",
            "if": IS_PANTS_OWNER,
            "steps": [
                {
                    "name": "Determine ref to build",
                    "env": env,
                    "id": "get_info",
                    "run": dedent(
                        """\
                        if [[ -n "$REF" ]]; then
                            ref="$REF"
                        else
                            ref="${GITHUB_REF#refs/tags/}"
                        fi
                        echo "build-ref=${ref}" >> $GITHUB_OUTPUT
                        if [[ "${ref}" =~ ^release_.+$ ]]; then
                            echo "is-release=true" >> $GITHUB_OUTPUT
                        fi
                        """
                    ),
                },
                {
                    "name": "Make GitHub Release",
                    "id": "make_draft_release",
                    "if": f"{IS_PANTS_OWNER} && steps.get_info.outputs.is-release == 'true'",
                    "env": {
                        "GH_TOKEN": "${{ github.token }}",
                        "GH_REPO": "${{ github.repository }}",
                    },
                    "run": dedent(
                        """\
                        RELEASE_TAG=${{ steps.get_info.outputs.build-ref }}
                        RELEASE_VERSION="${RELEASE_TAG#release_}"

                        # NB: This could be a re-run of a release, in the event a job/step failed.
                        if ! gh release view $RELEASE_TAG ; then
                            GH_RELEASE_ARGS=("--notes" "")
                            GH_RELEASE_ARGS+=("--title" "$RELEASE_TAG")
                            if [[ $RELEASE_VERSION =~ [[:alpha:]] ]]; then
                                GH_RELEASE_ARGS+=("--prerelease")
                                GH_RELEASE_ARGS+=("--latest=false")
                            else
                                STABLE_RELEASE_TAGS=$(gh api -X GET -F per_page=100 /repos/{owner}/{repo}/releases --jq '.[].tag_name | sub("^release_"; "") | select(test("^[0-9.]+$"))')
                                LATEST_TAG=$(echo "$STABLE_RELEASE_TAGS $RELEASE_TAG" | tr ' ' '\\n' | sort --version-sort | tail -n 1)
                                if [[ $RELEASE_TAG == $LATEST_TAG ]]; then
                                    GH_RELEASE_ARGS+=("--latest=true")
                                else
                                    GH_RELEASE_ARGS+=("--latest=false")
                                fi
                            fi

                            gh release create "$RELEASE_TAG" "${GH_RELEASE_ARGS[@]}" --draft
                        fi

                        ASSET_UPLOAD_URL=$(gh release view "$RELEASE_TAG" --json uploadUrl --jq '.uploadUrl | sub("\\\\{\\\\?.*$"; "")')
                        echo "release-asset-upload-url=$ASSET_UPLOAD_URL" >> $GITHUB_OUTPUT
                        """
                    ),
                },
            ],
            "outputs": {
                "build-ref": gha_expr("steps.get_info.outputs.build-ref"),
                "release-asset-upload-url": gha_expr(
                    "steps.make_draft_release.outputs.release-asset-upload-url"
                ),
                "is-release": gha_expr("steps.get_info.outputs.is-release"),
            },
        },
        **wheels_jobs,
        "publish": {
            "runs-on": "ubuntu-22.04",
            "needs": [*wheels_job_names, "release_info"],
            "if": f"{IS_PANTS_OWNER} && needs.release_info.outputs.is-release == 'true'",
            "env": {
                # This job does not actually build anything: only download wheels from S3.
                "MODE": "debug",
            },
            "steps": [
                {
                    "name": "Checkout Pants at Release Tag",
                    "uses": action("checkout"),
                    "with": {
                        # N.B.: We need the last few edits to VERSION. Instead of guessing, just
                        # clone the repo, we're not so big as to need to optimize this.
                        "fetch-depth": "0",
                        "ref": f"{gha_expr('needs.release_info.outputs.build-ref')}",
                        "fetch-tags": True,
                    },
                },
                *helper.setup_pythons(),
                *helper.bootstrap_caches(),
                {
                    "name": "Generate announcement",
                    "run": dedent(
                        """\
                        ./pants run src/python/pants_release/generate_release_announcement.py \
                        -- --output-dir=${{ runner.temp }}
                        """
                    ),
                },
                {
                    "name": "Announce release to Slack",
                    "uses": action("slack-github-action"),
                    "with": {
                        "method": "chat.postMessage",
                        "payload-file-path": "${{ runner.temp }}/slack_announcement.json",
                        "token": f"{gha_expr('secrets.SLACK_BOT_TOKEN')}",
                    },
                },
                {
                    "name": "Announce to pants-devel",
                    "uses": action("action-send-mail"),
                    "with": {
                        # Note: Email is sent from the dedicated account pants.announce@gmail.com.
                        # The EMAIL_CONNECTION_URL should be of the form:
                        # smtp+starttls://pants.announce@gmail.com:password@smtp.gmail.com:465
                        # (i.e., should use gmail's raw SMTP server), and the password
                        # should be a Google account "app password" set up for this purpose
                        # (not the Google account's regular password).
                        # And, of course, that account must have permission to post to pants-devel.
                        "connection_url": f"{gha_expr('secrets.EMAIL_CONNECTION_URL')}",
                        "secure": True,
                        "subject": "file://${{ runner.temp }}/email_announcement_subject.txt",
                        "to": "pants-devel@googlegroups.com",
                        "from": "Pants Announce",
                        "body": "file://${{ runner.temp }}/email_announcement_body.md",
                        "convert_markdown": True,
                    },
                },
                {
                    "name": "Get release notes",
                    "run": dedent(
                        """\
                        ./pants run src/python/pants_release/changelog.py -- "${{ needs.release_info.outputs.build-ref }}" > notes.txt
                        """
                    ),
                    "env": {
                        "GH_TOKEN": "${{ github.token }}",
                        "GH_REPO": "${{ github.repository }}",
                    },
                },
                {
                    "name": "Publish GitHub Release",
                    "env": {
                        "GH_TOKEN": "${{ github.token }}",
                        "GH_REPO": "${{ github.repository }}",
                    },
                    "run": dedent(
                        f"""\
                        gh release edit {gha_expr("needs.release_info.outputs.build-ref")} --draft=false --notes-file notes.txt
                        """
                    ),
                },
                {
                    "name": "Trigger cheeseshop build",
                    "env": {
                        "GH_TOKEN": "${{ secrets.WORKER_PANTS_CHEESESHOP_TRIGGER_PAT }}",
                    },
                    "run": dedent(
                        """\
                        gh api -X POST "/repos/pantsbuild/wheels.pantsbuild.org/dispatches" -F event_type=github-pages
                        """
                    ),
                },
                {
                    "name": "Trigger docs sync",
                    "if": "needs.release_info.outputs.is-release == 'true'",
                    "env": {
                        "GH_TOKEN": "${{ secrets.WORKER_PANTS_PANTSBUILD_ORG_TRIGGER_PAT }}",
                    },
                    "run": dedent(
                        """\
                        RELEASE_TAG=${{ needs.release_info.outputs.build-ref }}
                        RELEASE_VERSION="${RELEASE_TAG#release_}"
                        gh workflow run sync_docs.yml -F "version=$RELEASE_VERSION" -F "reviewer=${{ github.actor }}" -R pantsbuild/pantsbuild.org
                        """
                    ),
                },
            ],
        },
    }

    return jobs, inputs


class DefaultGoals(str, ReprEnum):
    tailor_update_build_files = "tailor --check update-build-files --check ::"
    lint_check = "lint check ::"
    test = "test ::"
    package = "package ::"


@dataclass
class Repo:
    """A specification for an external public repository to run pants' testing against.

    Each repository is tested in two configurations:

    1. using the repository's default configuration (pants version, no additional settings), as a baseline

    2. overriding the pants version and potentially setting additional `PANTS_...` environment
       variable settings (both specified as workflow inputs)

    The second is the interesting test, to validate whether a particular version/configuration of
    Pants runs against this repository. The first/baseline is to make it obvious if the behaviour
    _changes_, to avoid trying to analyse problems that already exist upstream.
    """

    name: str
    """
    `user/repo`, referring to `https://github.com/user/repo`. (This can be expanded to other services, if required.)
    """

    python_version: str = "3.10"
    """
    The Python version to install system-wide for user code to use.
    """

    env: dict[str, str] = field(default_factory=dict)
    """
    Any extra environment variables to provide to all pants steps
    """

    install_go: bool = False
    """
    Whether to install Go system-wide
    """

    install_thrift: bool = False
    """
    Whether to install Thrift system-wide
    """

    node_version: None | str = None
    """
    Whether to install Node/NPM system-wide, and which version if so
    """

    checkout_options: dict[str, Any] = field(default_factory=dict)
    """
    Any additional options to provide to actions/checkout
    """

    setup_commands: str = ""
    """
    Any additional set-up commands to run before pants (e.g. `sudo apt install ...`)
    """

    goals: Sequence[str] = tuple(DefaultGoals)
    """
    Which pants goals to run, e.g. `goals=["test some/dir::"]` would only run `pants test some/dir::`
    """


PUBLIC_REPOS = [
    # pants' examples
    Repo(
        name="pantsbuild/example-adhoc",
        node_version="20",
        goals=[
            # TODO: https://github.com/pantsbuild/pants/issues/14492 means pants can't find the
            # `setup-node`-installed node, so we have to exclude `package ::`
            DefaultGoals.lint_check,
            DefaultGoals.test,
        ],
    ),
    Repo(name="pantsbuild/example-codegen", install_thrift=True),
    Repo(name="pantsbuild/example-django", python_version="3.9"),
    Repo(
        name="pantsbuild/example-docker",
        python_version="3.8",
        env={"DYNAMIC_TAG": "dynamic-tag-here"},
    ),
    Repo(name="pantsbuild/example-golang", install_go=True),
    Repo(name="pantsbuild/example-jvm"),
    Repo(name="pantsbuild/example-kotlin"),
    Repo(name="pantsbuild/example-python", python_version="3.9"),
    Repo(
        name="pantsbuild/example-visibility",
        python_version="3.9",
        # skip check
        goals=[DefaultGoals.tailor_update_build_files, "lint ::", DefaultGoals.test],
    ),
    # other pants' managed repos
    Repo(name="pantsbuild/scie-pants", python_version="3.9"),
    # public repos
    Repo(name="AlexTereshenkov/cheeseshop-query", python_version="3.9"),
    Repo(name="Ars-Linguistica/mlconjug3", goals=[DefaultGoals.package]),
    Repo(
        name="fucina/treb",
        env={"GIT_COMMIT": "abcdef1234567890"},
        goals=[
            DefaultGoals.lint_check,
            DefaultGoals.test,
            DefaultGoals.package,
        ],
    ),
    Repo(
        name="ghandic/jsf",
        goals=[
            DefaultGoals.test,
            DefaultGoals.package,
        ],
    ),
    Repo(name="komprenilo/liga", python_version="3.9", goals=[DefaultGoals.package]),
    Repo(
        name="lablup/backend.ai",
        python_version="3.11.4",
        setup_commands="mkdir .tmp",
        goals=[
            DefaultGoals.tailor_update_build_files,
            DefaultGoals.lint_check,
            "test :: -tests/agent/docker:: -tests/client/integration:: -tests/common/redis_helper::",
            DefaultGoals.package,
        ],
    ),
    Repo(name="mitodl/ol-infrastructure", goals=[DefaultGoals.package]),
    Repo(
        name="mitodl/ol-django",
        setup_commands="sudo apt-get install pkg-config libxml2-dev libxmlsec1-dev libxmlsec1-openssl",
        goals=[DefaultGoals.package],
    ),
    Repo(
        name="naccdata/flywheel-gear-extensions",
        goals=[DefaultGoals.test, "package :: -directory_pull::"],
    ),
    Repo(name="OpenSaMD/OpenSaMD", python_version="3.9.15"),
    Repo(
        name="StackStorm/st2",
        python_version="3.8",
        checkout_options={"submodules": "recursive"},
        setup_commands=dedent(
            # https://docs.stackstorm.com/development/sources.html
            # TODO: install mongo like this doesn't work, see https://www.mongodb.com/docs/manual/tutorial/install-mongodb-on-ubuntu/
            """
            sudo apt-get install gcc git make screen libffi-dev libssl-dev python3.8-dev libldap2-dev libsasl2-dev
            # sudo apt-get install mongodb mongodb-server
            sudo apt-get install rabbitmq-server
            """
        ),
        goals=[
            DefaultGoals.tailor_update_build_files,
            DefaultGoals.lint_check,
            # TODO: seems like only st2client tests don't depend on mongo
            "test st2client::",
            DefaultGoals.package,
        ],
    ),
]


@dataclass
class PublicReposOutput:
    jobs: Jobs
    inputs: dict[str, Any]
    run_name: str


def public_repos() -> PublicReposOutput:
    """Run tests against public repositories, to validate new versions of Pants.

    See `Repo` for more details.
    """
    inputs, env = workflow_dispatch_inputs(
        [
            WorkflowInput(
                "PANTS_VERSION",
                "string",
                description="Pants version (for example, `2.16.0`, `2.18.0.dev1`)",
            ),
            # extra environment variables to pass when running the version under test,
            # e.g. `PANTS_SOME_SUBSYSTEM_SOME_SETTING=abc`.  NB. we use it in a way that's vulnerable to
            # shell injection (there's no validation that it uses A=1 B=2 syntax, it can easily contain
            # more commands), but this whole workflow is "run untrusted code as a service", so Pants
            # maintainers injecting things is the least of our worries
            WorkflowInput(
                "EXTRA_ENV",
                "string",
                default="",
                description="Extra environment variables (for example: `PANTS_FOO_BAR=1 PANTS_BAZ_QUX=abc`)",
            ),
        ]
    )

    def sanitize_name(name: str) -> str:
        # IDs may only contain alphanumeric characters, '_', and '-'.
        return re.sub("[^A-Za-z0-9_-]+", "_", name)

    def test_job(repo: Repo) -> object:
        def gen_goals(use_default_version: bool) -> Sequence[object]:
            if use_default_version:
                name = "repo-default version (baseline)"
                version = ""
                env_prefix = ""
            else:
                name = version = env["PANTS_VERSION"]
                env_prefix = env["EXTRA_ENV"]

            return [
                {
                    "name": f"Run `{goal}` with {name}",
                    # injecting the input string as just prefices is easier than turning it into
                    # arguments for `env`
                    "run": f"{env_prefix} pants {goal}",
                    # run all the goals, even if there's an earlier failure, because later goals
                    # might still be interesting (e.g. still run `test` even if `lint` fails)
                    "if": "success() || failure()",
                    "env": {"PANTS_VERSION": version},
                }
                for goal in ["version", *repo.goals]
            ]

        job_env: dict[str, str] = {
            **repo.env,
            "PANTS_REMOTE_CACHE_READ": "false",
            "PANTS_REMOTE_CACHE_WRITE": "false",
        }
        return {
            "name": repo.name,
            "runs-on": "ubuntu-22.04",
            "env": job_env,
            # we're running untrusted code, so this token shouldn't be able to do anything. We also
            # need to be sure we don't add any secrets to the job
            "permissions": {},
            "steps": [
                *checkout(repository=repo.name, **repo.checkout_options),
                install_pythons([repo.python_version]),
                *(install_go() if repo.install_go else []),
                *([install_node(repo.node_version)] if repo.node_version else []),
                *([download_apache_thrift()] if repo.install_thrift else []),
                {
                    "name": "Pants on",
                    "run": dedent(
                        # FIXME: save the script somewhere
                        """
                        curl --proto '=https' --tlsv1.2 -fsSL https://static.pantsbuild.org/setup/get-pants.sh | bash -
                        echo "$HOME/bin" | tee -a $GITHUB_PATH
                        """
                    ),
                },
                {
                    # the pants.ci.toml convention is strong, so check for it dynamically rather
                    # than force each repo to mark it specifically
                    "name": "Check for pants.ci.toml",
                    "run": dedent(
                        """
                        if [[ -f pants.ci.toml ]]; then
                            echo "PANTS_CONFIG_FILES=pants.ci.toml" | tee -a $GITHUB_ENV
                        fi
                        """
                    ),
                },
                *(
                    [{"name": "Run set-up", "run": repo.setup_commands}]
                    if repo.setup_commands
                    else []
                ),
                # first run with the repo's base configuration, as a reference point
                *gen_goals(use_default_version=True),
                # FIXME: scie-pants issue
                {
                    "name": "Kill pantsd",
                    "run": "pkill -f pantsd",
                    "if": "success() || failure()",
                },
                # then run with the version under test (simulates an in-place upgrade, locally, too)
                *gen_goals(use_default_version=False),
            ],
        }

    jobs = {sanitize_name(repo.name): test_job(repo) for repo in PUBLIC_REPOS}
    run_name = f"Public repos test: version {env['PANTS_VERSION']} {env['EXTRA_ENV']}"
    return PublicReposOutput(jobs=jobs, inputs=inputs, run_name=run_name)


# ----------------------------------------------------------------------
# Telemetry
# ----------------------------------------------------------------------


def add_telemetry_secret_env(workflow: dict[str, Any]) -> dict[str, Any]:
    """Inject the Honeycomb telemetry configuration into any job/step which runs Pants."""
    for job_config in workflow.get("jobs", {}).values():
        for step_config in job_config.get("steps", []):
            run_config = step_config.get("run", "")
            if "./pants" in run_config:
                if "env" not in step_config:
                    step_config["env"] = {}

                # Derive the enable flag based on the repository `OPENTELEMETRY_ENABLED` variable.
                step_config["env"]["PANTS_OPENTELEMETRY_ENABLED"] = gha_expr(
                    "vars.OPENTELEMETRY_ENABLED || 'False'"
                )
                step_config["env"]["HONEYCOMB_API_KEY"] = gha_expr(
                    "secrets.HONEYCOMB_API_KEY || '--DISABLED--'"
                )

    return workflow


# ----------------------------------------------------------------------
# Main file
# ----------------------------------------------------------------------


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generates github workflow YAML.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check that the files match rather than re-generating them.",
    )
    return parser


class PantsDumper(yaml.SafeDumper):
    def __init__(self, stream, width=None, **kwargs):
        # set a very wide width to effectively disable wrapping, which is generally distracting
        if width is None:
            width = 999999
        super().__init__(stream, width=width, **kwargs)

    # PyYAML will try by default to use anchors to deduplicate certain code. The alias
    # names are cryptic, though, like `&id002`, so we turn this feature off.
    def ignore_aliases(self, data):
        return True


# Forcibly use | string literals for multi-line strings, much better than seeing a bunch of \n, or
# empty lines, if a human need to read the generated file.
def _yaml_representer_pipes_if_multiline(dumper: PantsDumper, data: str) -> yaml.Node:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_str(data)


PantsDumper.add_representer(str, _yaml_representer_pipes_if_multiline)


def dump_yaml(data: object) -> str:
    result = yaml.dump(data, Dumper=PantsDumper)
    assert isinstance(result, str)
    return result


def merge_ok(pr_jobs: list[str]) -> Jobs:
    # Generate the "Merge OK" job that branch protection can monitor.
    # Note: A job skipped due to an "if" condition, or due to a failed dependency, counts as
    # successful (!) for the purpose of branch protection. Therefore we can't have the "Merge OK"
    # job depend directly on the other jobs - it will always be successful.
    # So instead we have a "Set merge OK" job to set an output that the "Merge OK" job can act on,
    # and we check for that job in branch protection.  Only a truly successful (non-skipped)
    # job will actually set that output.
    return {
        "set_merge_ok": {
            "name": "Set Merge OK",
            "runs-on": Helper(Platform.LINUX_X86_64).runs_on(),
            # NB: This always() condition is critical, as it ensures that this job is run even if
            #   jobs it depends on are skipped.
            "if": "always() && !contains(needs.*.result, 'failure') && !contains(needs.*.result, 'cancelled')",
            "needs": ["classify_changes", "check_release_notes"] + sorted(pr_jobs),
            "outputs": {"merge_ok": f"{gha_expr('steps.set_merge_ok.outputs.merge_ok')}"},
            "steps": [
                {
                    "id": "set_merge_ok",
                    "run": "echo 'merge_ok=true' >> ${GITHUB_OUTPUT}",
                },
            ],
        },
        "merge_ok": {
            "name": "Merge OK",
            "runs-on": Helper(Platform.LINUX_X86_64).runs_on(),
            # NB: This always() condition is critical, as it ensures that this job is never
            # skipped (if it were skipped it would be treated as vacuously successful by branch protection).
            "if": "always()",
            "needs": ["set_merge_ok"],
            "steps": [
                {
                    "run": dedent(
                        f"""\
                merge_ok="{gha_expr("needs.set_merge_ok.outputs.merge_ok")}"
                if [[ "${{merge_ok}}" == "true" ]]; then
                    echo "Merge OK"
                    exit 0
                else
                    echo "Merge NOT OK"
                    exit 1
                fi
                """
                    )
                }
            ],
        },
    }


def coveralls_done(test_job_keys: list[str]) -> Jobs:
    return {
        "coveralls_done": {
            "name": "Coveralls Done",
            "runs-on": Helper(Platform.LINUX_X86_64).runs_on(),
            "if": "always()",
            "needs": test_job_keys,
            "steps": [
                {
                    "uses": action("coverallsapp"),
                    "with": {
                        "parallel-finished": True,
                        "fail-on-error": False,
                    },
                }
            ],
        }
    }


def generate() -> dict[Path, str]:
    """Generate all YAML configs with repo-relative paths."""

    def render_workflow(workflow: dict[str, Any]) -> str:
        add_telemetry_secret_env(workflow)
        return f"{HEADER}\n\n{dump_yaml(workflow)}"

    pr_jobs = test_workflow_jobs()
    pr_jobs.update(**classify_changes())
    for key, val in pr_jobs.items():
        if key in {"classify_changes", "check_release_notes"}:
            continue
        needs = val.get("needs", [])
        if isinstance(needs, str):
            needs = [needs]
        needs.extend(["classify_changes"])
        val["needs"] = needs
        if_cond = val.get("if")
        has_code_changes = "needs.classify_changes.outputs.no_code != 'true'"
        val["if"] = has_code_changes if if_cond is None else f"({if_cond}) && ({has_code_changes})"
    pr_jobs.update(merge_ok(sorted(pr_jobs.keys())))

    test_workflow_name = "Pull Request CI"
    test_yaml = render_workflow(
        {
            "name": test_workflow_name,
            "concurrency": {
                "group": "${{ github.workflow }}-${{ github.event.pull_request.number || github.sha }}",
                "cancel-in-progress": True,
            },
            "on": {"pull_request": {}, "push": {"branches": ["main", "2.*.x"]}},
            "jobs": pr_jobs,
            "env": global_env(),
        },
    )

    cc_jobs, cc_inputs = cache_comparison_jobs_and_inputs()
    cache_comparison_yaml = render_workflow(
        {
            "name": "Cache Comparison",
            # Kicked off manually.
            "on": {"workflow_dispatch": {"inputs": cc_inputs}},
            "jobs": cc_jobs,
        },
    )

    release_jobs, release_inputs = release_jobs_and_inputs()
    release_yaml = render_workflow(
        {
            "name": "Release",
            "on": {
                "push": {"tags": ["release_*"]},
                "workflow_dispatch": {"inputs": release_inputs},
            },
            "jobs": release_jobs,
        },
    )

    public_repos_output = public_repos()
    public_repos_yaml = render_workflow(
        {
            "name": "Public repos tests",
            "run-name": public_repos_output.run_name,
            "on": {"workflow_dispatch": {"inputs": public_repos_output.inputs}},
            "jobs": public_repos_output.jobs,
        },
    )

    return {
        Path(".github/workflows/cache_comparison.yaml"): cache_comparison_yaml,
        Path(".github/workflows/test.yaml"): test_yaml,
        Path(".github/workflows/release.yaml"): release_yaml,
        Path(".github/workflows/public_repos.yaml"): public_repos_yaml,
    }


def main() -> None:
    args = create_parser().parse_args()
    generated_yaml = generate()
    if args.check:
        for path, expected in generated_yaml.items():
            actual = path.read_text()
            if actual != expected:
                diff = difflib.unified_diff(
                    actual.splitlines(),
                    expected.splitlines(),
                    fromfile="actual",
                    tofile="expected",
                    lineterm="",
                )
                die(
                    os.linesep.join(
                        (
                            f"Error: Generated path mismatched: {path}",
                            "To re-generate, run: `./pants run src/python/pants_release/generate_github_workflows.py`",
                            "Also note that you might need to merge the latest changes to `main` to this branch.",
                            "Diff:",
                            *diff,
                        )
                    )
                )
    else:
        for path, content in generated_yaml.items():
            path.write_text(content)
        # Ensure that .github/workflows/actions.lock reflects any changes to the actions used.
        try:
            subprocess.run(["gh", "actions-lock", "--no-interactive"], check=True)
        except FileNotFoundError:
            die("The `gh` CLI is required to update .github/workflows/actions.lock.")
        except subprocess.CalledProcessError:
            die(
                "`gh actions-lock` failed. If the extension is not installed, run:\n"
                "  gh extension install github/gh-actions-lock"
            )


if __name__ == "__main__":
    main()
