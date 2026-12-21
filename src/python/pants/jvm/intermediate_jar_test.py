# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import dataclasses
import io
import os
import zipfile
from collections.abc import Callable, Iterable

import pytest

from pants.core.util_rules import system_binaries
from pants.core.util_rules.system_binaries import (
    BashBinary,
    ChmodBinary,
    CpBinary,
    FindBinary,
    MvBinary,
    TouchBinary,
    XargsBinary,
    ZipBinary,
)
from pants.engine.fs import (
    EMPTY_DIGEST,
    CreateDigest,
    Digest,
    DigestContents,
    DigestEntries,
    FileContent,
)
from pants.engine.platform import Platform
from pants.engine.process import (
    Process,
    ProcessCacheScope,
    ProcessExecutionEnvironment,
    ProcessResult,
)
from pants.jvm import intermediate_jar
from pants.jvm.intermediate_jar import IntermediateJarRequest
from pants.jvm.subsystems import JvmSubsystem
from pants.testutil.option_util import create_subsystem
from pants.testutil.rule_runner import QueryRule, RuleRunner, run_rule_with_mocks

_FIXED_TIME = (2000, 1, 1, 0, 0, 0)


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        rules=[
            *intermediate_jar.rules(),
            *system_binaries.rules(),
            QueryRule(Digest, (IntermediateJarRequest,)),
            QueryRule(DigestEntries, (Digest,)),
            *(
                QueryRule(binary, ())
                for binary in (
                    BashBinary,
                    ChmodBinary,
                    CpBinary,
                    FindBinary,
                    MvBinary,
                    TouchBinary,
                    XargsBinary,
                    ZipBinary,
                )
            ),
            QueryRule(ProcessResult, (Process,)),
        ]
    )
    rule_runner.set_options(["--jvm-reproducible-jars"])
    return rule_runner


@pytest.fixture(params=["inline", "lists"])
def inline_and_lists(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.param == "lists":
        monkeypatch.setattr(intermediate_jar, "_MAX_INLINE_NAMES", 0)


def _jar_infos(rule_runner: RuleRunner, contents: Iterable[FileContent]) -> list[zipfile.ZipInfo]:
    digest = rule_runner.request(Digest, [CreateDigest(contents)])
    jar_digest = rule_runner.request(
        Digest, [IntermediateJarRequest(digest, "out", "out.jar", "Jar up out")]
    )
    (jar,) = rule_runner.request(DigestContents, [jar_digest])
    assert jar.path == "out.jar"
    with zipfile.ZipFile(io.BytesIO(jar.content)) as jar_file:
        assert jar_file.testzip() is None
        return jar_file.infolist()


@pytest.mark.usefixtures("inline_and_lists")
def test_reproducible(rule_runner: RuleRunner) -> None:
    old_umask = os.umask(0o077)
    try:
        infos = _jar_infos(
            rule_runner,
            [
                FileContent("out/z/Last.class", b"z" * 100),
                FileContent("out/a/b-c/Dash.class", b"d" * 100),
                FileContent("out/a/b/Slash.class", b"s" * 100),
                FileContent("out/a/bc.txt", b"t" * 100),
                FileContent("out/run.sh", b"#!/bin/sh\n", is_executable=True),
                FileContent("out/LICENSE", b"license"),
                FileContent("out/META-INF/services/example.Service", b"example.Impl\n"),
                FileContent("out/META-INF/MANIFEST.MF", b"Manifest-Version: 1.0\r\n\r\n"),
            ],
        )
    finally:
        os.umask(old_umask)

    assert [info.filename for info in infos] == [
        "META-INF/",
        "META-INF/MANIFEST.MF",
        "LICENSE",
        "META-INF/services/",
        "META-INF/services/example.Service",
        "a/",
        "a/b-c/",
        "a/b-c/Dash.class",
        "a/b/",
        "a/b/Slash.class",
        "a/bc.txt",
        "run.sh",
        "z/",
        "z/Last.class",
    ]
    assert {info.date_time for info in infos} == {_FIXED_TIME}
    assert {info.extra for info in infos} == {b""}
    assert {info.filename: info.external_attr >> 16 for info in infos} == {
        **{info.filename: 0o40755 for info in infos if info.is_dir()},
        **{info.filename: 0o100644 for info in infos if not info.is_dir()},
        "run.sh": 0o100755,
    }


def _large_input(rule_runner: RuleRunner) -> Digest:
    return rule_runner.request(
        Digest, [CreateDigest([FileContent("out/large.bin", b"store" * (128 * 1024))])]
    )


def _jar_process(
    rule_runner: RuleRunner,
    digest: Digest,
    *,
    remote_execution: bool,
    reproducible_jars: bool = True,
) -> Process:
    environment = ProcessExecutionEnvironment(
        environment_name=None,
        platform=Platform.create_for_localhost().value,
        docker_image=None,
        remote_execution=remote_execution,
        remote_execution_extra_platform_properties=[],
        execute_in_workspace=False,
        keep_sandboxes="never",
    )
    jvm = create_subsystem(
        JvmSubsystem,
        reproducible_jars=reproducible_jars,
        intermediate_jars_remote_cache=False,
        intermediate_jars_remote_cache_speculation_delay=0,
    )

    def found(binary: type) -> Callable[[], object]:
        return lambda: rule_runner.request(binary, [])

    binaries = {
        "chmod": ChmodBinary,
        "touch": TouchBinary,
        "xargs": XargsBinary,
        **({"cp": CpBinary, "find": FindBinary, "mv": MvBinary} if remote_execution else {}),
    }
    mock_calls: dict[str, Callable[..., object]] = {
        "pants.engine.intrinsics.get_digest_entries": lambda d: rule_runner.request(
            DigestEntries, [d]
        ),
        "pants.engine.intrinsics.create_digest": lambda c: rule_runner.request(Digest, [c]),
        "pants.engine.intrinsics.merge_digests": lambda m: rule_runner.request(Digest, [m]),
        **{
            f"pants.core.util_rules.system_binaries.find_{name}": found(binary)
            for name, binary in binaries.items()
        },
    }
    return run_rule_with_mocks(
        intermediate_jar.intermediate_jar_process,
        rule_args=[
            IntermediateJarRequest(digest, "out", "out.jar", "Jar up out"),
            jvm,
            rule_runner.request(BashBinary, []),
            rule_runner.request(ZipBinary, []),
            environment,
        ],
        mock_calls=mock_calls if reproducible_jars else {},
    )


def test_store_file_keeps_its_timestamp(rule_runner: RuleRunner) -> None:
    digest = _large_input(rule_runner)
    rule_runner.request(Digest, [IntermediateJarRequest(digest, "out", "out.jar", "Jar up out")])
    _assert_store_file_untouched(rule_runner, digest)


@pytest.mark.parametrize("remote_execution", [False, True])
def test_link_check_only_for_remote_execution(
    rule_runner: RuleRunner, remote_execution: bool
) -> None:
    process = _jar_process(rule_runner, EMPTY_DIGEST, remote_execution=remote_execution)
    assert ("-links +1" in process.argv[2]) is remote_execution


def test_remote_script_copies_linked_files_first(rule_runner: RuleRunner) -> None:
    digest = _large_input(rule_runner)
    process = _jar_process(rule_runner, digest, remote_execution=True)
    rule_runner.request(ProcessResult, [dataclasses.replace(process, output_directories=())])
    _assert_store_file_untouched(rule_runner, digest)


def _assert_store_file_untouched(rule_runner: RuleRunner, digest: Digest) -> None:
    bash = rule_runner.request(BashBinary, [])
    touch = rule_runner.request(TouchBinary, [])
    rule_runner.request(
        ProcessResult,
        [
            Process(
                argv=(
                    bash.path,
                    "-c",
                    f"{touch.path} -t 200001010000 ref"
                    " && [[ out/large.bin -nt ref || out/large.bin -ot ref ]]",
                ),
                input_digest=digest,
                description="Check that jarring left the input's timestamp alone",
                cache_scope=ProcessCacheScope.PER_SESSION,
            )
        ],
    )


@pytest.mark.usefixtures("inline_and_lists")
def test_names_are_not_interpreted(rule_runner: RuleRunner) -> None:
    names = ["-starts-with-dash.txt", "has space.txt", "star*[1].txt"]
    infos = _jar_infos(rule_runner, [FileContent(f"out/{name}", name.encode()) for name in names])
    assert [info.filename for info in infos] == sorted(names)


def test_plain_zip_without_reproducible_jars(rule_runner: RuleRunner) -> None:
    process = _jar_process(
        rule_runner, EMPTY_DIGEST, remote_execution=False, reproducible_jars=False
    )
    bash = rule_runner.request(BashBinary, [])
    zip_binary = rule_runner.request(ZipBinary, [])
    assert process.argv == (bash.path, "-c", f"cd out ; {zip_binary.path} -r ../out.jar .")
    assert process.env == {}
    assert process.output_directories == ()
