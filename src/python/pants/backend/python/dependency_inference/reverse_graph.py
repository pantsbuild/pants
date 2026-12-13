# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""A hybrid, batched implementation of the reverse-dependency graph for first-party Python.

The default `map_addresses_to_dependents` resolves the dependencies of every target individually,
which fans out to tens of engine nodes per target and dominates `dependents` / `--changed-dependents`
on large repos. This backend computes the *same* reverse graph as a hybrid:

  * "simple" first-party `python_source` targets -- those whose dependencies come purely from import
    and `__init__.py` inference (no explicit `dependencies=`, no special-cased fields, no other
    inference backend applicable) -- are handled in batched passes: their sources are parsed
    natively (grouped by source root, and each unique file parsed once even when shared across
    parametrizations), then owners are looked up per `(module, resolve)`; and
  * every other target (generators, `pex_binary`/`python_distribution`, `conftest`-consuming tests,
    special-cased, or explicit-`dependencies=` targets) is resolved with the normal per-target
    `resolve_dependencies` rule, so its edges are always exactly correct.

Parametrized targets *are* batched: parametrization (e.g. by resolve) does not change a file's
content, so it is parsed once and its owners are resolved at each parametrization's own resolve.
Because inferred dependencies bypass `_fill_parameters` (only *explicit* deps are filled, and those
targets are routed per-target), the batched edges -- importer address from the target, owner address
straight from `map_module_to_address(module, resolve)` / the resolve-matched `__init__` owner -- are
exactly what the per-target inference produces.

It is opt-in (`[dependents-inference].use_batched_python`). The per-target partition uses the
production rule, and the batched partition reproduces import/`__init__` inference exactly (honoring
resolves and `[python-infer].ambiguity_resolution`), so the union equals the per-target graph. A
batched target whose inference would do more than add owned edges -- an unowned import (which may
raise under `[python-infer].unowned_dependency_behavior`, or must become an edge on the deleted-file
pseudo-target), an import that stays ambiguous (which warns) -- is moved to the per-target
partition, and with `[python-infer].assets` on the whole graph falls back to per-target. Each
batched target's dependencies still go through the `ValidateDependenciesRequest` implementations
(interpreter-constraint compatibility, visibility rules), as `resolve_dependencies` would do.
"""

from __future__ import annotations

import logging
import os
import re
import zlib
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePath
from typing import cast

from pants.backend.project_info.dependents import (
    AddressToDependents,
    MaybeReverseDependencyGraph,
    ReverseDependencyGraphImpl,
)
from pants.backend.python.dependency_inference.default_unowned_dependencies import (
    DEFAULT_UNOWNED_DEPENDENCIES,
)
from pants.backend.python.dependency_inference.module_mapper import (
    PythonModuleOwners,
    PythonModuleOwnersRequest,
    map_module_to_address,
)
from pants.backend.python.dependency_inference.parse_python_dependencies import (
    ParsedPythonImports,
    ParsePythonDependenciesRequest,
    parse_python_dependencies,
)
from pants.backend.python.dependency_inference.rules import (
    InferInitDependencies,
    InferPythonImportDependencies,
    InitDependenciesInferenceFieldSet,
    PythonImportDependenciesInferenceFieldSet,
    _remove_ignored_imports,
)
from pants.backend.python.dependency_inference.subsystem import (
    AmbiguityResolution,
    InitFilesInference,
    PythonInferSubsystem,
)
from pants.backend.python.subsystems.setup import PythonSetup
from pants.backend.python.target_types import PythonResolveField, PythonSourceField
from pants.core.util_rules.source_files import SourceFiles
from pants.engine.addresses import Address, Addresses
from pants.engine.environment import ChosenLocalEnvironmentName, EnvironmentName
from pants.engine.fs import PathGlobs
from pants.engine.internals.graph import resolve_dependencies, validate_dependencies
from pants.engine.intrinsics import digest_to_snapshot, get_digest_contents, path_globs_to_digest
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import (
    AllUnexpandedTargets,
    AlwaysTraverseDeps,
    Dependencies,
    DependenciesRequest,
    InferDependenciesRequest,
    SpecialCasedDependencies,
    Target,
    TargetTypesToGenerateTargetsRequests,
    ValidateDependenciesRequest,
)
from pants.engine.unions import UnionMembership, UnionRule
from pants.source.source_root import (
    SourceRootsRequest,
    get_optional_source_roots,
    get_source_roots,
)
from pants.util.frozendict import FrozenDict
from pants.util.ordered_set import FrozenOrderedSet

# Dependency-inference backends whose edges the batched pass reproduces. A target to which any other
# `InferDependenciesRequest` applies (conftest, pex entry points, distributions, plugins) is routed
# to the per-target partition instead.
_REPRODUCED_INFERENCE = frozenset({InferPythonImportDependencies, InferInitDependencies})


logger = logging.getLogger(__name__)

# Mean targets per memoized chunk of the batched pass: large enough to amortize a parse call, small
# enough to spread the work across cores and to keep an edit's recomputation small.
_CHUNK_SIZE = 1000
# Bounds the rare run of targets without a chunk boundary.
_MAX_CHUNK_SIZE = 4 * _CHUNK_SIZE

# Inverts `glob.escape`, which target generation applies to each generated source path (#15381).
_GLOB_ESCAPED_CHAR = re.compile(r"\[([*?\[])\]")


class PythonReverseDependencyGraphImpl(ReverseDependencyGraphImpl):
    pass


@dataclass(frozen=True)
class _InitFiles:
    """Each `__init__.py` or `__init__.pyi` that `__init__.py` inference can add, with its owners."""

    owners: FrozenDict[str, tuple[tuple[Address, str | None], ...]]


@dataclass(frozen=True)
class _BatchChunk:
    targets: tuple[Target, ...]
    init_files: _InitFiles


@dataclass(frozen=True)
class _BatchChunkResult:
    # (dependency, dependent) for each edge of the chunk's batched targets.
    edges: tuple[tuple[Address, Address], ...]
    # The chunk's targets that need the per-target rule: those the batch does not reproduce, and
    # batched targets whose inference does more than add owned edges.
    per_target: tuple[Target, ...]
    python_sources: int
    batched: int
    blocking_inference: tuple[tuple[str, int], ...]


def _source_path(tgt: Target) -> tuple[str, str] | None:
    """The file a target's source field names, and the glob that matches exactly that file."""
    glob = tgt.get(PythonSourceField).file_path
    if not glob:
        return None
    return _GLOB_ESCAPED_CHAR.sub(r"\1", glob), glob


def _resolve_of(tgt: Target, python_setup: PythonSetup) -> str | None:
    return (
        tgt[PythonResolveField].normalized_value(python_setup)
        if tgt.has_field(PythonResolveField)
        else None
    )


def _has_explicit_or_special_deps(tgt: Target) -> bool:
    return bool(tgt.get(Dependencies).value) or any(
        isinstance(f, SpecialCasedDependencies) for f in tgt.field_values.values()
    )


def _package_init_files(directory: str) -> list[str]:
    """The `__init__` files that `__init__.py` inference looks for, for a file in `directory`."""
    parts = PurePath(directory).parts
    packages = ["", *(os.path.join(*parts[: i + 1]) for i in range(len(parts)))]
    return [
        os.path.join(package, name)
        for package in packages
        for name in ("__init__.py", "__init__.pyi")
    ]


def _split_into_chunks(targets: Sequence[Target], init_files: _InitFiles) -> list[_BatchChunk]:
    """Chunks whose memoization keys survive adding or removing an unrelated target or `__init__`.

    A chunk ends after a target whose address hashes to a boundary, so a change moves only the
    boundaries next to it, and each chunk carries only the `__init__` owners its own files can use.
    """
    ancestors_by_dir: dict[str, list[str]] = {}

    def chunk_of(chunk_targets: list[Target]) -> _BatchChunk:
        owners = init_files.owners
        paths: set[str] = set()
        if owners:
            for tgt in chunk_targets:
                source = _source_path(tgt) if tgt.has_field(PythonSourceField) else None
                if not source:
                    continue
                directory = os.path.dirname(source[0])
                if directory not in ancestors_by_dir:
                    ancestors_by_dir[directory] = [
                        p for p in _package_init_files(directory) if p in owners
                    ]
                paths.update(ancestors_by_dir[directory])
        return _BatchChunk(
            tuple(chunk_targets), _InitFiles(FrozenDict({p: owners[p] for p in sorted(paths)}))
        )

    chunks: list[_BatchChunk] = []
    current: list[Target] = []
    for tgt in targets:
        current.append(tgt)
        if (
            zlib.crc32(tgt.address.spec.encode()) % _CHUNK_SIZE == 0
            or len(current) >= _MAX_CHUNK_SIZE
        ):
            chunks.append(chunk_of(current))
            current = []
    if current:
        chunks.append(chunk_of(current))
    return chunks


@rule
async def find_batchable_init_files(
    all_targets: AllUnexpandedTargets, python_infer: PythonInferSubsystem, python_setup: PythonSetup
) -> _InitFiles:
    if python_infer.init_files is InitFilesInference.never:
        return _InitFiles(FrozenDict())
    owners: defaultdict[str, list[tuple[Address, str | None]]] = defaultdict(list)
    globs: dict[str, str] = {}
    for tgt in all_targets:
        if not tgt.has_field(PythonSourceField):
            continue
        source = _source_path(tgt)
        if source and os.path.basename(source[0]) in ("__init__.py", "__init__.pyi"):
            owners[source[0]].append((tgt.address, _resolve_of(tgt, python_setup)))
            globs[source[0]] = source[1]
    if not owners:
        return _InitFiles(FrozenDict())
    # Like `find_ancestor_files`, count only files that exist (and, for `content_only`, are not
    # empty).
    path_globs = PathGlobs(sorted(globs.values()))
    if python_infer.init_files is InitFilesInference.content_only:
        contents = await get_digest_contents(**implicitly({path_globs: PathGlobs}))
        present = {fc.path for fc in contents if fc.content.strip()}
    else:
        snapshot = await digest_to_snapshot(await path_globs_to_digest(path_globs))
        present = set(snapshot.files)
    return _InitFiles(FrozenDict({p: tuple(o) for p, o in sorted(owners.items()) if p in present}))


@rule
async def batch_reverse_graph_chunk(
    chunk: _BatchChunk,
    union_membership: UnionMembership,
    python_infer: PythonInferSubsystem,
    python_setup: PythonSetup,
    target_types_to_generate_requests: TargetTypesToGenerateTargetsRequests,
    local_environment_name: ChosenLocalEnvironmentName,
) -> _BatchChunkResult:
    all_inference = cast(
        "Sequence[type[InferDependenciesRequest]]", union_membership.get(InferDependenciesRequest)
    )
    unreproduced = [req for req in all_inference if req not in _REPRODUCED_INFERENCE]
    blocking_inference: Counter[str] = Counter()

    def is_batchable(tgt: Target) -> bool:
        # A "simple" first-party python_source: its deps come only from import + __init__ inference,
        # both of which we reproduce. Parametrization is fine (the file is parsed once and resolved
        # per-resolve); explicit/special-cased deps are not (they go through `_fill_parameters` and
        # other handling), nor is any inference backend we don't reproduce.
        if not tgt.has_field(PythonSourceField):
            return False
        if _has_explicit_or_special_deps(tgt):
            return False
        blockers = [req for req in unreproduced if req.infer_from.is_applicable(tgt)]
        blocking_inference.update(req.__name__ for req in blockers)
        return not blockers

    def contributes_no_edges(tgt: Target) -> bool:
        # A target with no explicit/special-cased deps, to which no dependency inference applies, and
        # which is not a generator (generators inject deps on their generated targets), resolves to
        # zero dependencies -- so it contributes nothing to the reverse graph and can be skipped
        # entirely rather than paying for a `resolve_dependencies` call (e.g. `file`, `resource`,
        # and `python_requirement` targets, which dominate large repos).
        if _has_explicit_or_special_deps(tgt):
            return False
        if any(req.infer_from.is_applicable(tgt) for req in all_inference):
            return False
        if (
            target_types_to_generate_requests.is_generator(tgt)
            and not tgt.address.is_generated_target
        ):
            return False
        return True

    # Batched units: one (address, resolve, file_path) per batchable target. Several units can share
    # a file_path (parametrizations of the same source); the file is parsed once and each unit
    # contributes edges at its own resolve.
    batched_units: list[tuple[Address, str | None, str]] = []
    batched_tgts: dict[Address, Target] = {}
    source_glob: dict[str, str] = {}
    # A batchable target may still lack the fields one of the two reproduced inferences requires,
    # and `find_ancestor_files` only looks for the ancestors of `.py` and `.pyi` files.
    infers_imports: set[Address] = set()
    infers_inits: set[Address] = set()
    per_target_tgts: list[Target] = []
    # Edge-less targets still go through `validate_dependencies`, with no dependencies, as they
    # would in `resolve_dependencies`.
    edgeless_tgts: list[Target] = []
    python_source_count = 0
    for tgt in chunk.targets:
        if tgt.has_field(PythonSourceField):
            python_source_count += 1
        if is_batchable(tgt) and (source := _source_path(tgt)):
            fp, source_glob[fp] = source
            batched_units.append((tgt.address, _resolve_of(tgt, python_setup), fp))
            batched_tgts[tgt.address] = tgt
            if PythonImportDependenciesInferenceFieldSet.is_applicable(tgt):
                infers_imports.add(tgt.address)
            if InitDependenciesInferenceFieldSet.is_applicable(tgt) and fp.endswith(
                (".py", ".pyi")
            ):
                infers_inits.add(tgt.address)
        elif contributes_no_edges(tgt):
            edgeless_tgts.append(tgt)
        else:
            per_target_tgts.append(tgt)

    # Batched units whose inference has a side effect or an edge the batched pass does not
    # reproduce: an unowned import (which may raise under `unowned_dependency_behavior`, or must
    # become an edge on DELETED_ADDRESS when a deleted file provided it), an import that stays
    # ambiguous (which warns), or a file that is missing or outside every source root. They go to
    # the per-target rule instead.
    fallback: set[Address] = set()
    # Each batched unit's dependencies.
    batched_dependencies: defaultdict[Address, set[Address]] = defaultdict(set)

    # Group unique source files by source root: parsing strips source roots, and two files in
    # *different* roots can strip to the same path (e.g. top-level `__init__.py`), which would
    # collide when parsed together.
    unit_paths = sorted({fp for (_, _, fp) in batched_units})
    root_to_paths: defaultdict[str, list[str]] = defaultdict(list)
    if unit_paths:
        source_roots = await get_optional_source_roots(SourceRootsRequest.for_files(unit_paths))
        for path in unit_paths:
            optional_root = source_roots.path_to_optional_root[PurePath(path)].source_root
            if optional_root is not None:
                root_to_paths[str(optional_root.path)].append(path)
    roots = list(root_to_paths)
    digests = await concurrently(
        path_globs_to_digest(PathGlobs(tuple(source_glob[p] for p in root_to_paths[root])))
        for root in roots
    )
    snapshots = await concurrently(digest_to_snapshot(d) for d in digests)
    snapshot_by_root = dict(zip(roots, snapshots))
    # A source field can name a file that does not exist; per-target resolution then raises when
    # it hydrates the sources.
    existing_files = {f for snapshot in snapshots for f in snapshot.files}
    fallback.update(addr for (addr, _, fp) in batched_units if fp not in existing_files)

    import_units = [
        unit for unit in batched_units if unit[0] in infers_imports and unit[0] not in fallback
    ]
    if python_infer.imports and import_units:
        # Parse only the files import inference applies to: per-target resolution never reads the
        # others, which need not even be valid UTF-8.
        import_paths = {fp for (_, _, fp) in import_units}
        root_to_import_paths = {
            root: [p for p in root_to_paths[root] if p in import_paths] for root in roots
        }
        roots_to_snapshot = [
            root
            for root in roots
            if root_to_import_paths[root] and root_to_import_paths[root] != root_to_paths[root]
        ]
        import_digests = await concurrently(
            path_globs_to_digest(PathGlobs(tuple(source_glob[p] for p in root_to_import_paths[r])))
            for r in roots_to_snapshot
        )
        import_snapshots = dict(
            zip(
                roots_to_snapshot,
                await concurrently(digest_to_snapshot(d) for d in import_digests),
            )
        )
        parse_roots = [root for root in roots if root_to_import_paths[root]]
        parses = await concurrently(
            parse_python_dependencies(
                ParsePythonDependenciesRequest(
                    SourceFiles(import_snapshots.get(root, snapshot_by_root[root]), ())
                ),
                **implicitly(),
            )
            for root in parse_roots
        )

        # file_path -> parsed imports (the same for every parametrization of the file).
        path_to_imports: dict[str, ParsedPythonImports] = {}
        parsed_paths: set[str] = set()
        for root, parsed in zip(parse_roots, parses):
            stripped_to_path = {
                (path if root == "." else path[len(root) + 1 :]): path
                for path in root_to_import_paths[root]
            }
            for stripped, file_deps in parsed.path_to_deps.items():
                full_path = stripped_to_path.get(stripped)
                if full_path is None:
                    continue
                parsed_paths.add(full_path)
                if file_deps.imports:
                    path_to_imports[full_path] = file_deps.imports
        # A unit whose file is missing from the parse would otherwise silently get no import edges.
        fallback.update(addr for (addr, _, fp) in import_units if fp not in parsed_paths)
        # `resolve_parsed_dependencies` takes locality from the source root of the target's
        # address (its BUILD file's directory), which differs from the file's own source root when
        # a nested source root sits between them.
        address_locality: dict[Address, str] = {}
        if python_infer.ambiguity_resolution == AmbiguityResolution.by_source_root:
            spec_dirs = {PurePath(addr.spec_path) for (addr, _, _) in import_units}
            dir_roots = await get_source_roots(SourceRootsRequest((), spec_dirs))
            address_locality = {
                addr: str(dir_roots.path_to_root[PurePath(addr.spec_path)].path)
                for (addr, _, _) in import_units
            }

        # (importer_address, resolve, locality, imports) for every batched unit with imports.
        file_imports: list[tuple[Address, str | None, str, ParsedPythonImports]] = [
            (addr, resolve, address_locality.get(addr, ""), path_to_imports[fp])
            for (addr, resolve, fp) in import_units
            if fp in path_to_imports
        ]

        # Resolve each (module, resolve) once, ignoring locality.
        mr_list = sorted(
            {(m, r) for (_, r, _, mods) in file_imports for m in mods},
            key=lambda x: (x[0], x[1] or ""),
        )
        mr_owners = dict(
            zip(
                mr_list,
                await concurrently(
                    map_module_to_address(PythonModuleOwnersRequest(m, r), **implicitly())
                    for (m, r) in mr_list
                ),
            )
        )
        # Under `by_source_root`, ambiguous modules are then disambiguated using the importer's
        # source root as locality (matching `resolve_parsed_dependencies`).
        mrl_owners: dict[tuple[str, str | None, str], PythonModuleOwners] = {}
        if python_infer.ambiguity_resolution == AmbiguityResolution.by_source_root:
            mrl_list = sorted(
                {
                    (m, resolve, locality)
                    for (_, resolve, locality, mods) in file_imports
                    for m in mods
                    if (o := mr_owners.get((m, resolve))) is not None
                    and not o.unambiguous
                    and o.ambiguous
                },
                key=lambda x: (x[0], x[1] or "", x[2]),
            )
            mrl_owners = dict(
                zip(
                    mrl_list,
                    await concurrently(
                        map_module_to_address(PythonModuleOwnersRequest(m, r, l), **implicitly())
                        for (m, r, l) in mrl_list
                    ),
                )
            )

        # Mirrors `_get_imports_info`: an import with no unambiguous owner is either ignorable
        # (stdlib, weak, or listed in `ignored_unowned_imports`) or sends its importer per-target.
        for importer, resolve, locality, imports in file_imports:
            for module, info in imports.items():
                owners = mrl_owners.get((module, resolve, locality)) or mr_owners[(module, resolve)]
                if owners.unambiguous:
                    batched_dependencies[importer].update(owners.unambiguous)
                elif owners.ambiguous:
                    fallback.add(importer)
                elif module.split(".")[0] in DEFAULT_UNOWNED_DEPENDENCIES or info.weak:
                    continue
                elif _remove_ignored_imports(
                    frozenset((module,)), python_infer.ignored_unowned_imports
                ):
                    fallback.add(importer)

    # `__init__.py` inference for the batched units, per resolve.
    init_owners = chunk.init_files.owners
    if python_infer.init_files is not InitFilesInference.never and init_owners:
        for importer, importer_resolve, fp in batched_units:
            if importer in fallback or importer not in infers_inits:
                continue
            for init_path in _package_init_files(os.path.dirname(fp)):
                if init_path == fp:
                    continue
                # `infer_python_init_dependencies` only adds init owners in the same resolve.
                for owner_addr, owner_resolve in init_owners.get(init_path, ()):
                    if owner_resolve == importer_resolve and owner_addr != importer:
                        batched_dependencies[importer].add(owner_addr)

    validated = [
        *(
            (tgt, batched_dependencies.get(addr, ()))
            for addr, tgt in batched_tgts.items()
            if addr not in fallback
        ),
        *((tgt, ()) for tgt in edgeless_tgts),
    ]
    validate_request_types = union_membership.get(ValidateDependenciesRequest)
    await concurrently(
        validate_dependencies(
            **implicitly(
                {
                    vd_request_type(
                        vd_request_type.field_set_type.create(tgt),  # type: ignore[misc]
                        Addresses(sorted(dependencies)),
                    ): ValidateDependenciesRequest,
                    local_environment_name.val: EnvironmentName,
                }
            )
        )
        for tgt, dependencies in validated
        for vd_request_type in validate_request_types
        if vd_request_type.field_set_type.is_applicable(tgt)  # type: ignore[misc]
    )
    return _BatchChunkResult(
        edges=tuple(
            (dependency, addr)
            for addr in sorted(batched_dependencies)
            if addr not in fallback
            for dependency in sorted(batched_dependencies[addr])
        ),
        per_target=(*per_target_tgts, *(batched_tgts[addr] for addr in sorted(fallback))),
        python_sources=python_source_count,
        batched=len(batched_units),
        blocking_inference=tuple(sorted(blocking_inference.items())),
    )


@rule(desc="Map all targets to their dependents (batched, first-party Python)")
async def python_reverse_dependency_graph(
    request: PythonReverseDependencyGraphImpl,
    all_targets: AllUnexpandedTargets,
    python_infer: PythonInferSubsystem,
) -> MaybeReverseDependencyGraph:
    if python_infer.assets:
        return MaybeReverseDependencyGraph(None)

    # Each chunk is its own memoized node, so that after an edit only the chunks whose sources
    # changed run again.
    init_files = await find_batchable_init_files(**implicitly())
    targets = tuple(all_targets)
    chunks = await concurrently(
        batch_reverse_graph_chunk(chunk, **implicitly())
        for chunk in _split_into_chunks(targets, init_files)
    )

    python_sources = sum(c.python_sources for c in chunks)
    batched = sum(c.batched for c in chunks)
    # An inference backend that applies to every Python source (Django's, for example) makes the
    # option a silent no-op, so say which backends kept the sources out of the batch.
    if python_sources and batched < python_sources / 2:
        blocking_inference: Counter[str] = Counter()
        for c in chunks:
            blocking_inference.update(dict(c.blocking_inference))
        blockers_desc = ", ".join(
            f"{name} ({count})" for name, count in blocking_inference.most_common()
        )
        logger.warning(
            f"`[dependents-inference].use_batched_python` batched only {batched} of "
            f"{python_sources} Python source targets, so it saves little. The rest go "
            "through per-target dependency resolution"
            + (
                f", most because these inference backends, which the batched pass does not "
                f"reproduce, apply to them: {blockers_desc}."
                if blockers_desc
                else "."
            )
        )

    address_to_dependents: defaultdict[Address, set[Address]] = defaultdict(set)
    for c in chunks:
        for dependency, dependent in c.edges:
            address_to_dependents[dependency].add(dependent)

    per_target_tgts = [tgt for c in chunks for tgt in c.per_target]
    results = await concurrently(
        resolve_dependencies(
            DependenciesRequest(
                tgt.get(Dependencies), should_traverse_deps_predicate=AlwaysTraverseDeps()
            ),
            **implicitly(),
        )
        for tgt in per_target_tgts
    )
    for tgt, deps in zip(per_target_tgts, results):
        for dep in deps:
            address_to_dependents[dep].add(tgt.address)

    return MaybeReverseDependencyGraph(
        AddressToDependents(
            FrozenDict({a: FrozenOrderedSet(sorted(d)) for a, d in address_to_dependents.items()})
        )
    )


def rules():
    return [
        *collect_rules(),
        UnionRule(ReverseDependencyGraphImpl, PythonReverseDependencyGraphImpl),
    ]
