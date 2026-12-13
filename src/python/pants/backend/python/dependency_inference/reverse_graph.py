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
from collections import Counter, defaultdict
from collections.abc import Sequence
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

# Large enough to amortize a parse call, small enough to spread a big source root across cores.
_PARSE_CHUNK_SIZE = 1000

# Inverts `glob.escape`, which target generation applies to each generated source path (#15381).
_GLOB_ESCAPED_CHAR = re.compile(r"\[([*?\[])\]")


class PythonReverseDependencyGraphImpl(ReverseDependencyGraphImpl):
    pass


@rule(desc="Map all targets to their dependents (batched, first-party Python)")
async def python_reverse_dependency_graph(
    request: PythonReverseDependencyGraphImpl,
    all_targets: AllUnexpandedTargets,
    union_membership: UnionMembership,
    python_infer: PythonInferSubsystem,
    python_setup: PythonSetup,
    target_types_to_generate_requests: TargetTypesToGenerateTargetsRequests,
    local_environment_name: ChosenLocalEnvironmentName,
) -> MaybeReverseDependencyGraph:
    if python_infer.assets:
        return MaybeReverseDependencyGraph(None)

    all_inference = cast(
        "Sequence[type[InferDependenciesRequest]]", union_membership.get(InferDependenciesRequest)
    )
    unreproduced = [req for req in all_inference if req not in _REPRODUCED_INFERENCE]

    def has_explicit_or_special_deps(tgt) -> bool:
        return bool(tgt.get(Dependencies).value) or any(
            isinstance(f, SpecialCasedDependencies) for f in tgt.field_values.values()
        )

    def is_batchable(tgt) -> bool:
        # A "simple" first-party python_source: its deps come only from import + __init__ inference,
        # both of which we reproduce. Parametrization is fine (the file is parsed once and resolved
        # per-resolve); explicit/special-cased deps are not (they go through `_fill_parameters` and
        # other handling), nor is any inference backend we don't reproduce.
        if not tgt.has_field(PythonSourceField):
            return False
        if has_explicit_or_special_deps(tgt):
            return False
        blockers = [req for req in unreproduced if req.infer_from.is_applicable(tgt)]
        blocking_inference.update(req.__name__ for req in blockers)
        return not blockers

    def contributes_no_edges(tgt) -> bool:
        # A target with no explicit/special-cased deps, to which no dependency inference applies, and
        # which is not a generator (generators inject deps on their generated targets), resolves to
        # zero dependencies -- so it contributes nothing to the reverse graph and can be skipped
        # entirely rather than paying for a `resolve_dependencies` call (e.g. `file`, `resource`,
        # and `python_requirement` targets, which dominate large repos).
        if has_explicit_or_special_deps(tgt):
            return False
        if any(req.infer_from.is_applicable(tgt) for req in all_inference):
            return False
        if (
            target_types_to_generate_requests.is_generator(tgt)
            and not tgt.address.is_generated_target
        ):
            return False
        return True

    # The file a target's source field names, and the glob that matches exactly that file.
    source_glob: dict[str, str] = {}

    def source_path(tgt) -> str | None:
        glob = tgt.get(PythonSourceField).file_path
        if not glob:
            return None
        path = _GLOB_ESCAPED_CHAR.sub(r"\1", glob)
        source_glob[path] = glob
        return path

    def resolve_of(tgt) -> str | None:
        return (
            tgt[PythonResolveField].normalized_value(python_setup)
            if tgt.has_field(PythonResolveField)
            else None
        )

    # Batched units: one (address, resolve, file_path) per batchable target. Several units can share
    # a file_path (parametrizations of the same source); the file is parsed once and each unit
    # contributes edges at its own resolve.
    batched_units: list[tuple[Address, str | None, str]] = []
    batched_tgts: dict[Address, Target] = {}
    # A batchable target may still lack the fields one of the two reproduced inferences requires,
    # and `find_ancestor_files` only looks for the ancestors of `.py` and `.pyi` files.
    infers_imports: set[Address] = set()
    infers_inits: set[Address] = set()
    per_target_tgts = []
    blocking_inference: Counter[str] = Counter()
    python_source_count = 0
    for tgt in all_targets:
        if tgt.has_field(PythonSourceField):
            python_source_count += 1
        if is_batchable(tgt) and (fp := source_path(tgt)):
            batched_units.append((tgt.address, resolve_of(tgt), fp))
            batched_tgts[tgt.address] = tgt
            if PythonImportDependenciesInferenceFieldSet.is_applicable(tgt):
                infers_imports.add(tgt.address)
            if InitDependenciesInferenceFieldSet.is_applicable(tgt) and fp.endswith(
                (".py", ".pyi")
            ):
                infers_inits.add(tgt.address)
        elif not contributes_no_edges(tgt):
            # Targets that contribute no edges (no deps, no inference, not a generator) are dropped.
            per_target_tgts.append(tgt)

    # An inference backend that applies to every Python source (Django's, for example) makes the
    # option a silent no-op, so say which backends kept the sources out of the batch.
    if python_source_count and len(batched_units) < python_source_count / 2:
        blockers_desc = ", ".join(
            f"{name} ({count})" for name, count in blocking_inference.most_common()
        )
        logger.warning(
            f"`[dependents-inference].use_batched_python` batched only {len(batched_units)} of "
            f"{python_source_count} Python source targets, so it saves little. The rest go "
            "through per-target dependency resolution"
            + (
                f", most because these inference backends, which the batched pass does not "
                f"reproduce, apply to them: {blockers_desc}."
                if blockers_desc
                else "."
            )
        )

    address_to_dependents: defaultdict[Address, set[Address]] = defaultdict(set)
    # Each batched unit's dependencies, which must also pass `validate_dependencies` as they would
    # in `resolve_dependencies`.
    batched_dependencies: defaultdict[Address, set[Address]] = defaultdict(set)

    async def add_per_target_edges(tgts: list[Target]) -> None:
        results = await concurrently(
            resolve_dependencies(
                DependenciesRequest(
                    tgt.get(Dependencies), should_traverse_deps_predicate=AlwaysTraverseDeps()
                ),
                **implicitly(),
            )
            for tgt in tgts
        )
        for tgt, deps in zip(tgts, results):
            for dep in deps:
                address_to_dependents[dep].add(tgt.address)

    def result() -> MaybeReverseDependencyGraph:
        return MaybeReverseDependencyGraph(
            AddressToDependents(
                FrozenDict(
                    {a: FrozenOrderedSet(sorted(d)) for a, d in address_to_dependents.items()}
                )
            )
        )

    if not batched_units:
        await add_per_target_edges(per_target_tgts)
        return result()

    # Batched units whose inference has a side effect or an edge the batched pass does not
    # reproduce: an unowned import (which may raise under `unowned_dependency_behavior`, or must
    # become an edge on DELETED_ADDRESS when a deleted file provided it), an import that stays
    # ambiguous (which warns), or an asset reference. They go to the per-target rule instead.
    fallback: set[Address] = set()

    # Every first-party python_source file -> the (address, resolve) of each target owning it
    # (across parametrizations), for `__init__.py` ownership resolution.
    py_source_info: defaultdict[str, list[tuple[Address, str | None]]] = defaultdict(list)
    for tgt in all_targets:
        if tgt.has_field(PythonSourceField):
            fp = source_path(tgt)
            if fp:
                py_source_info[fp].append((tgt.address, resolve_of(tgt)))

    # Group unique source files by source root: parsing strips source roots, and two files in
    # *different* roots can strip to the same path (e.g. top-level `__init__.py`), which would
    # collide when parsed together. Each root's files are then split into chunks that are
    # snapshotted and parsed concurrently, since one parse call runs on one thread.
    unit_paths = sorted({fp for (_, _, fp) in batched_units})
    source_roots = await get_optional_source_roots(SourceRootsRequest.for_files(unit_paths))
    root_to_paths: defaultdict[str, list[str]] = defaultdict(list)
    rootless_paths: set[str] = set()
    for path in unit_paths:
        optional_root = source_roots.path_to_optional_root[PurePath(path)].source_root
        if optional_root is None:
            rootless_paths.add(path)
        else:
            root_to_paths[str(optional_root.path)].append(path)
    # The per-target rule decides what a file outside every source root means.
    fallback.update(addr for (addr, _, fp) in batched_units if fp in rootless_paths)
    chunks = [
        (root, paths[i : i + _PARSE_CHUNK_SIZE])
        for root, paths in root_to_paths.items()
        for i in range(0, len(paths), _PARSE_CHUNK_SIZE)
    ]
    init_candidates = [
        p for p in py_source_info if os.path.basename(p) in ("__init__.py", "__init__.pyi")
    ]
    unit_path_set = set(unit_paths)
    unchunked_paths = sorted(
        rootless_paths.union(p for p in init_candidates if p not in unit_path_set)
    )
    digests = await concurrently(
        path_globs_to_digest(PathGlobs(tuple(source_glob[p] for p in paths)))
        for paths in (*(paths for (_, paths) in chunks), unchunked_paths)
    )
    snapshots = await concurrently(digest_to_snapshot(d) for d in digests)
    chunk_snapshots = snapshots[: len(chunks)]

    # A source field can name a file that does not exist. Per-target resolution then raises when it
    # hydrates the sources, and `find_ancestor_files` only returns `__init__.py` files that exist.
    existing_files = {f for snapshot in snapshots for f in snapshot.files}
    fallback.update(addr for (addr, _, fp) in batched_units if fp not in existing_files)
    init_candidates = [p for p in init_candidates if p in existing_files]

    import_units = [
        unit for unit in batched_units if unit[0] in infers_imports and unit[0] not in fallback
    ]
    if python_infer.imports and import_units:
        parses = await concurrently(
            parse_python_dependencies(
                ParsePythonDependenciesRequest(SourceFiles(snapshot, ())), **implicitly()
            )
            for snapshot in chunk_snapshots
        )

        # file_path -> parsed imports (the same for every parametrization of the file).
        path_to_imports: dict[str, ParsedPythonImports] = {}
        parsed_paths: set[str] = set()
        for (root, paths), parsed in zip(chunks, parses):
            stripped_to_path = {
                (path if root == "." else path[len(root) + 1 :]): path for path in paths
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
    if python_infer.init_files is not InitFilesInference.never:
        if python_infer.init_files is InitFilesInference.content_only and init_candidates:
            contents = await get_digest_contents(
                **implicitly({PathGlobs(source_glob[p] for p in init_candidates): PathGlobs})
            )
            init_paths = {fc.path for fc in contents if fc.content.strip()}
        else:
            init_paths = set(init_candidates)
        for importer, importer_resolve, fp in batched_units:
            if importer in fallback or importer not in infers_inits:
                continue
            package = ""
            chain = [""]
            for component in os.path.dirname(fp).split(os.sep):
                package = os.path.join(package, component) if package else component
                chain.append(package)
            for pkg in chain:
                for name in ("__init__.py", "__init__.pyi"):
                    init_path = os.path.join(pkg, name) if pkg else name
                    if init_path == fp or init_path not in init_paths:
                        continue
                    # `infer_python_init_dependencies` only adds init owners in the same resolve.
                    for owner_addr, owner_resolve in py_source_info.get(init_path, ()):
                        if owner_resolve == importer_resolve and owner_addr != importer:
                            batched_dependencies[importer].add(owner_addr)

    validated_tgts = [tgt for addr, tgt in batched_tgts.items() if addr not in fallback]
    await concurrently(
        validate_dependencies(
            **implicitly(
                {
                    vd_request_type(
                        vd_request_type.field_set_type.create(tgt),  # type: ignore[misc]
                        Addresses(sorted(batched_dependencies.get(tgt.address, ()))),
                    ): ValidateDependenciesRequest,
                    local_environment_name.val: EnvironmentName,
                }
            )
        )
        for tgt in validated_tgts
        for vd_request_type in union_membership.get(ValidateDependenciesRequest)
        if vd_request_type.field_set_type.is_applicable(tgt)  # type: ignore[misc]
    )
    for tgt in validated_tgts:
        for dependency in batched_dependencies.get(tgt.address, ()):
            address_to_dependents[dependency].add(tgt.address)

    await add_per_target_edges(
        [*per_target_tgts, *(batched_tgts[addr] for addr in sorted(fallback))]
    )
    return result()


def rules():
    return [
        *collect_rules(),
        UnionRule(ReverseDependencyGraphImpl, PythonReverseDependencyGraphImpl),
    ]
