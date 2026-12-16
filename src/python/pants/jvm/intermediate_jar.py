# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import os
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

from pants.core.util_rules.system_binaries import (
    BashBinary,
    ZipBinary,
    find_chmod,
    find_cp,
    find_find,
    find_mv,
    find_touch,
    find_xargs,
)
from pants.engine.fs import (
    CreateDigest,
    Digest,
    DigestEntries,
    DigestSubset,
    FileContent,
    FileEntry,
    MergeDigests,
    PathGlobs,
)
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    get_digest_entries,
    merge_digests,
)
from pants.engine.process import (
    Process,
    ProcessCacheScope,
    ProcessExecutionEnvironment,
    execute_process_or_raise,
)
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.jvm.subsystems import JvmSubsystem
from pants.util.logging import LogLevel

_ENTRIES_FILE = "__jar_entries.txt"
_DIRECTORIES_FILE = "__jar_directories"
_FILES_FILE = "__jar_files"
_EXECUTABLES_FILE = "__jar_executables"
_TOUCH_FILE = "__jar_touch"
_COPY_FILE = "__jar_copy"
_TIMESTAMP = "200001010000.00"
_MAX_INLINE_NAMES = 1000
_MAX_INLINE_NAME_BYTES = 64 * 1024


@dataclass(frozen=True)
class IntermediateJarRequest:
    """A request to jar the files under `directory` in `digest` into `jar_name`.

    The jar is reproducible with `[jvm].reproducible_jars`. Set `resources` for a resources jar: it
    is always reproducible and is remote cached whenever remote caching is on.
    """

    digest: Digest
    directory: str
    jar_name: str
    description: str
    resources: bool = False


@dataclass(frozen=True)
class _JarContents:
    entries: tuple[str, ...]
    directories: tuple[str, ...]
    files: tuple[str, ...]
    executables: tuple[str, ...]


def _jar_contents(directory: str, digest_entries: DigestEntries) -> _JarContents:
    prefix = f"{directory}/"
    directories: set[str] = set()
    files: list[str] = []
    executables: list[str] = []
    for entry in digest_entries:
        if not isinstance(entry, FileEntry):
            continue
        name = entry.path[len(prefix) :]
        directories.update(str(parent) for parent in PurePosixPath(name).parents[:-1])
        (executables if entry.is_executable else files).append(name)
    manifest_first = {"META-INF/": 0, "META-INF/MANIFEST.MF": 1}
    entries = sorted(
        [*(f"{name}/" for name in directories), *files, *executables],
        key=lambda name: (manifest_first.get(name, 2), name),
    )
    return _JarContents(
        entries=tuple(entries),
        directories=tuple(sorted(directories)),
        files=tuple(files),
        executables=tuple(executables),
    )


def _null_separated(names: Iterable[str]) -> bytes:
    return b"".join(f"./{name}\0".encode() for name in names)


@rule
async def intermediate_jar_process(
    request: IntermediateJarRequest,
    jvm: JvmSubsystem,
    bash: BashBinary,
    zip_binary: ZipBinary,
    environment: ProcessExecutionEnvironment,
) -> Process:
    input_digest = request.digest
    output_directories: tuple[str, ...] = ()
    if jvm.reproducible_jars or request.resources:
        digest_entries, chmod, touch, xargs = await concurrently(
            get_digest_entries(request.digest),
            find_chmod(**implicitly()),
            find_touch(**implicitly()),
            find_xargs(**implicitly()),
        )
        contents = _jar_contents(request.directory, digest_entries)
        names = (*contents.directories, *contents.files, *contents.executables)
        inline = (
            len(names) <= _MAX_INLINE_NAMES
            and len("".join(names).encode()) <= _MAX_INLINE_NAME_BYTES
        )
        root = os.path.relpath(".", request.directory)

        def from_root(name: str) -> str:
            return shlex.quote(os.path.join(root, name))

        chmod_path, touch_path, xargs_path, zip_path = (
            shlex.quote(binary.path) for binary in (chmod, touch, xargs, zip_binary)
        )
        files_start = 1 + len(contents.directories)
        executables_start = files_start + len(contents.files)
        groups = (
            (_DIRECTORIES_FILE, contents.directories, 1, f"{chmod_path} 00755"),
            (_FILES_FILE, contents.files, files_start, f"{chmod_path} 644"),
            (_EXECUTABLES_FILE, contents.executables, executables_start, f"{chmod_path} 755"),
            (_TOUCH_FILE, names, 1, f"{touch_path} -c -t {_TIMESTAMP}"),
        )
        steps = [
            f'{command} "${{@:{start}:{len(group)}}}"'
            if inline
            else f"{xargs_path} -0 {command} < {from_root(list_file)}"
            for list_file, group, start, command in groups
            if group
        ]
        lists_digest = await create_digest(
            CreateDigest(
                [
                    FileContent(
                        _ENTRIES_FILE, "".join(f"{name}\n" for name in contents.entries).encode()
                    ),
                    *(
                        FileContent(list_file, _null_separated(group))
                        for list_file, group, _, _ in groups
                        if group and not inline
                    ),
                ]
            )
        )
        input_digest = await merge_digests(MergeDigests([request.digest, lists_digest]))
        copy_linked: list[str] = []
        if environment.remote_execution:
            cp, find, mv = await concurrently(
                find_cp(**implicitly()), find_find(**implicitly()), find_mv(**implicitly())
            )
            cp_path, find_path, mv_path = (shlex.quote(binary.path) for binary in (cp, find, mv))
            copy_file = from_root(_COPY_FILE)
            copy_linked = [
                f"linked=$({find_path} . -type f -links +1)",
                'if [ -n "$linked" ]; then',
                "  printf '%s\\n' \"$linked\" | while IFS= read -r f; do",
                f'    {cp_path} "$f" {copy_file} && {mv_path} -f {copy_file} "$f" || exit 1',
                "  done || exit 1",
                "fi",
            ]
        script = "\n".join(
            [
                "set -eu",
                f"cd {shlex.quote(request.directory)}",
                *copy_linked,
                *(f"{step} & p{i}=$!" for i, step in enumerate(steps)),
                *(f"wait $p{i}" for i in range(len(steps))),
                f"exec {zip_path} -q -X -nw -MM -m {from_root(request.jar_name)}"
                f" -@ < {from_root(_ENTRIES_FILE)}",
            ]
        )
        output_directories = (request.directory,)
        arguments = ("bash", *(f"./{name}" for name in names)) if inline else ()
        argv: tuple[str, ...] = (bash.path, "-c", script, *arguments)
    else:
        argv = (
            bash.path,
            "-c",
            " ".join(
                ["cd", request.directory, ";", zip_binary.path, "-r", f"../{request.jar_name}", "."]
            ),
        )

    return Process(
        argv=argv,
        input_digest=input_digest,
        output_files=(request.jar_name,),
        output_directories=output_directories,
        description=request.description,
        level=LogLevel.TRACE,
        cache_scope=(
            ProcessCacheScope.SUCCESSFUL if request.resources else jvm.intermediate_jar_cache_scope
        ),
        remote_cache_speculation_delay_millis=jvm.intermediate_jars_remote_cache_speculation_delay,
    )


@rule
async def build_intermediate_jar(request: IntermediateJarRequest) -> Digest:
    process = await intermediate_jar_process(request, **implicitly())
    result = await execute_process_or_raise(**implicitly(process))
    if not process.output_directories:
        return result.output_digest
    return await digest_subset_to_digest(
        DigestSubset(result.output_digest, PathGlobs([request.jar_name]))
    )


def rules():
    return collect_rules()
