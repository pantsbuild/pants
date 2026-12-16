# Copyright 2021 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import calendar
import hashlib
import io
import struct
import zipfile
from collections.abc import Mapping, Sequence

import pytest

from pants.backend.java.dependency_inference.rules import rules as java_dep_inf_rules
from pants.backend.java.target_types import rules as target_types_rules
from pants.core.util_rules import archive, system_binaries
from pants.core.util_rules.archive import ExtractedArchive, MaybeExtractArchiveRequest
from pants.engine.fs import (
    EMPTY_DIGEST,
    CreateDigest,
    Digest,
    DigestContents,
    FileContent,
    Snapshot,
)
from pants.jvm import compile as jvm_compile
from pants.jvm import jdk_rules, non_jvm_dependencies
from pants.jvm.classpath import rules as classpath_rules
from pants.jvm.jar_tool import jar_tool
from pants.jvm.jar_tool.jar_tool import JarToolRequest
from pants.jvm.resolve import coursier_fetch, coursier_setup, jvm_tool
from pants.jvm.testutil import maybe_skip_jdk_test
from pants.jvm.util_rules import rules as util_rules
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, QueryRule, RuleRunner


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        rules=[
            *system_binaries.rules(),
            *archive.rules(),
            *coursier_setup.rules(),
            *coursier_fetch.rules(),
            *classpath_rules(),
            *jvm_tool.rules(),
            *jar_tool.rules(),
            *jvm_compile.rules(),
            *non_jvm_dependencies.rules(),
            *jdk_rules.rules(),
            *java_dep_inf_rules(),
            *util_rules(),
            *target_types_rules(),
            QueryRule(Digest, (JarToolRequest,)),
            QueryRule(ExtractedArchive, (MaybeExtractArchiveRequest,)),
        ],
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


@maybe_skip_jdk_test
def test_generate_jar_with_manifest(rule_runner: RuleRunner) -> None:
    jar_digest = rule_runner.request(
        Digest,
        [
            JarToolRequest(
                jar_name="test.jar",
                digest=EMPTY_DIGEST,
                main_class="com.example.Main",
                classpath_entries=["lib1.jar", "lib2.jar"],
            )
        ],
    )

    jar_extracted = rule_runner.request(
        ExtractedArchive, [MaybeExtractArchiveRequest(digest=jar_digest, use_suffix=".zip")]
    )
    jar_contents = rule_runner.request(DigestContents, [jar_extracted.digest])
    assert len(jar_contents) == 1
    assert jar_contents[0].path == "META-INF/MANIFEST.MF"

    jar_manifest = jar_contents[0].content.decode("utf-8")
    assert "Main-Class: com.example.Main" in jar_manifest
    assert "Class-Path: lib1.jar lib2.jar" in jar_manifest


@maybe_skip_jdk_test
def test_pack_files_into_jar(rule_runner: RuleRunner) -> None:
    file_to_add = FileContent("file.txt", content=b"Sample content")
    file_digest = rule_runner.request(Digest, [CreateDigest([file_to_add])])

    file_jar_location = "newpath/file.txt"
    jar_digest = rule_runner.request(
        Digest,
        [
            JarToolRequest(
                jar_name="test.jar",
                digest=file_digest,
                file_mappings={file_to_add.path: file_jar_location},
            )
        ],
    )

    jar_extracted = rule_runner.request(
        ExtractedArchive, [MaybeExtractArchiveRequest(digest=jar_digest, use_suffix=".zip")]
    )
    jar_snapshot = rule_runner.request(Snapshot, [jar_extracted.digest])
    assert len(jar_snapshot.files) == 2
    assert file_jar_location in jar_snapshot.files


_EXTENDED_TIMESTAMP_TAG = 0x5455
_NTFS_TAG = 0x000A
_DATA_DESCRIPTOR_FLAG = 0x08
_NORMALIZED_TIME = (2000, 1, 1, 0, 0, 0)
_INPUT_TIME = (2015, 6, 1, 12, 30, 10)
_MORE_JARS_THAN_KEPT_OPEN = 70
_LIB_JARS = [f"lib{index}.jar" for index in range(_MORE_JARS_THAN_KEPT_OPEN)]


class _Unseekable:
    def __init__(self, sink: io.BytesIO) -> None:
        self._sink = sink

    def write(self, data: bytes) -> int:
        return self._sink.write(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


def _jar(
    entries: Mapping[str, bytes],
    date_time: tuple[int, int, int, int, int, int],
    data_descriptors: bool,
) -> bytes:
    unix_time = calendar.timegm(date_time)
    buffer = io.BytesIO()
    with zipfile.ZipFile(_Unseekable(buffer) if data_descriptors else buffer, "w") as jar:
        for index, (name, content) in enumerate(entries.items()):
            info = zipfile.ZipInfo(name, date_time=date_time)
            info.compress_type = zipfile.ZIP_DEFLATED if index % 2 else zipfile.ZIP_STORED
            extended_timestamp = struct.pack("<HHBI", _EXTENDED_TIMESTAMP_TAG, 5, 1, unix_time)
            ntfs_time = unix_time * 10_000_000 + 116_444_736_000_000_000
            ntfs = struct.pack("<HHIHH3Q", _NTFS_TAG, 32, 0, 1, 24, ntfs_time, ntfs_time, ntfs_time)
            info.extra = extended_timestamp + ntfs
            jar.writestr(info, content)
    return buffer.getvalue()


def _lib_jar(index: int, date_time: tuple[int, int, int, int, int, int]) -> bytes:
    return _jar(
        {
            f"z/Lib{index}.class": f"z{index}".encode() * 50,
            f"a/Lib{index}.class": f"a{index}".encode() * 50,
            f"a/Lib{index}.txt": f"t{index}".encode() * 50,
        },
        date_time,
        data_descriptors=index % 3 == 0,
    )


def _input_digest(
    rule_runner: RuleRunner,
    date_time: tuple[int, int, int, int, int, int] = _INPUT_TIME,
) -> Digest:
    return rule_runner.request(
        Digest,
        [
            CreateDigest(
                [
                    *(
                        FileContent(name, _lib_jar(index, date_time))
                        for index, name in enumerate(_LIB_JARS)
                    ),
                    FileContent("file.txt", b"Sample content"),
                ]
            )
        ],
    )


def _run_jar_tool(rule_runner: RuleRunner, request: JarToolRequest) -> bytes:
    (jar,) = rule_runner.request(DigestContents, [rule_runner.request(Digest, [request])])
    return jar.content


def _normalized_request(digest: Digest, jars: Sequence[str]) -> JarToolRequest:
    return JarToolRequest(
        jar_name="test.jar",
        digest=digest,
        main_class="com.example.Main",
        jars=jars,
        file_mappings={"file.txt": "newpath/file.txt"},
        compress=True,
        normalize=True,
    )


def _entries(content: bytes) -> list[zipfile.ZipInfo]:
    with zipfile.ZipFile(io.BytesIO(content)) as jar:
        return jar.infolist()


@maybe_skip_jdk_test
def test_normalize_is_reproducible(rule_runner: RuleRunner) -> None:
    assert all(
        info.flag_bits & _DATA_DESCRIPTOR_FLAG for info in _entries(_lib_jar(0, _INPUT_TIME))
    )
    digest = _input_digest(rule_runner)
    first = _run_jar_tool(rule_runner, _normalized_request(digest, _LIB_JARS))
    second = _run_jar_tool(
        rule_runner,
        _normalized_request(
            _input_digest(rule_runner, (2021, 3, 4, 5, 6, 8)),
            list(reversed(_LIB_JARS)),
        ),
    )
    assert hashlib.sha256(first).hexdigest() == hashlib.sha256(second).hexdigest()

    names = [
        "newpath/file.txt",
        *(
            name
            for index in range(_MORE_JARS_THAN_KEPT_OPEN)
            for name in (f"z/Lib{index}.class", f"a/Lib{index}.class", f"a/Lib{index}.txt")
        ),
    ]
    normalized = _entries(first)
    assert [info.filename for info in normalized] == [
        "META-INF/",
        "META-INF/MANIFEST.MF",
        *sorted([*names, "a/", "newpath/", "z/"]),
    ]
    assert {info.date_time for info in normalized} == {_NORMALIZED_TIME}

    unnormalized = {
        info.filename: info
        for info in _entries(
            _run_jar_tool(
                rule_runner,
                JarToolRequest(
                    jar_name="test.jar",
                    digest=digest,
                    main_class="com.example.Main",
                    jars=_LIB_JARS,
                ),
            )
        )
    }
    assert unnormalized["z/Lib1.class"].date_time == _INPUT_TIME
