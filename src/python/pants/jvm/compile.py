# Copyright 2021 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import logging
import os
from abc import ABCMeta
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from functools import cached_property
from typing import Any, ClassVar

from pants.core.target_types import (
    FilesGeneratingSourcesField,
    FileSourceField,
    RelocatedFilesOriginalTargetsField,
)
from pants.engine.collection import Collection
from pants.engine.engine_aware import EngineAwareReturnType
from pants.engine.environment import EnvironmentName
from pants.engine.fs import Digest
from pants.engine.process import FallibleProcessResult
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import (
    CoarsenedTarget,
    Field,
    FieldSet,
    GenerateSourcesRequest,
    SourcesField,
    Target,
    TargetFilesGenerator,
)
from pants.engine.unions import UnionMembership, union
from pants.jvm.resolve.key import CoursierResolveKey
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel
from pants.util.ordered_set import FrozenOrderedSet
from pants.util.strutil import Simplifier

logger = logging.getLogger(__name__)


class ClasspathSourceMissing(Exception):
    """No compiler instances were compatible with a CoarsenedTarget."""


class ClasspathSourceAmbiguity(Exception):
    """Too many compiler instances were compatible with a CoarsenedTarget."""


class ClasspathRootOnlyWasInner(Exception):
    """A root_only request type was used as an inner node in a compile graph."""


class _ClasspathEntryRequestClassification(Enum):
    COMPATIBLE = auto()
    PARTIAL = auto()
    CONSUME_ONLY = auto()
    INCOMPATIBLE = auto()


@union(in_scope_types=[EnvironmentName])
@dataclass(frozen=True)
class ClasspathEntryRequest(metaclass=ABCMeta):
    """A request for a ClasspathEntry for the given CoarsenedTarget and resolve.

    TODO: Move to `classpath.py`.
    """

    component: CoarsenedTarget
    resolve: CoursierResolveKey
    # If this request contains some FieldSets which do _not_ match this request class's
    # FieldSets a prerequisite request will be set. When set, the provider of the
    # ClasspathEntry should recurse with this request first, and include it as a dependency.
    prerequisite: ClasspathEntryRequest | None = None

    # The FieldSet types that this request subclass can produce a ClasspathEntry for. A request
    # will only be constructed if it is compatible with all of the members of the CoarsenedTarget,
    # or if a `prerequisite` request will provide an entry for the rest of the members.
    field_sets: ClassVar[tuple[type[FieldSet], ...]]

    # Additional FieldSet types that this request subclass may consume (but not produce a
    # ClasspathEntry for) iff they are contained in a component with FieldSets matching
    # `cls.field_sets`.
    field_sets_consume_only: ClassVar[tuple[type[FieldSet], ...]] = ()

    # True if this request type is only valid at the root of a compile graph.
    root_only: ClassVar[bool] = False


@dataclass(frozen=True)
class ClasspathEntryRequestFactory:
    impls: tuple[type[ClasspathEntryRequest], ...]
    generator_sources: FrozenDict[type[ClasspathEntryRequest], frozenset[type[SourcesField]]]
    # Inverse of `generator_sources`: for each `SourcesField` that some codegen implementation
    # generates from, the impls whose codegen consumes it. When more than one impl shares an
    # input (e.g. both the Java and Scala protobuf codegen backends consume `ProtobufSourceField`),
    # `classify_impl` uses this to tell that a target is only ambiguous in the abstract -- a
    # concrete dependency edge can disambiguate by preferring whichever impl is doing the asking.
    impls_by_generator_source: FrozenDict[
        type[SourcesField], frozenset[type[ClasspathEntryRequest]]
    ]

    def for_targets(
        self,
        component: CoarsenedTarget,
        resolve: CoursierResolveKey,
        *,
        root: bool = False,
        preferred_impl: type[ClasspathEntryRequest] | None = None,
    ) -> ClasspathEntryRequest:
        """Constructs a subclass compatible with the members of the CoarsenedTarget.

        If the CoarsenedTarget is a root of a compile graph, pass `root=True` to allow usage of
        request types which are marked `root_only`.

        If this component is being resolved as the dependency of another JVM component (rather
        than as a root), pass that component's own request type as `preferred_impl`: it lets an
        otherwise-ambiguous codegen input (consumed by more than one JVM language's codegen) be
        resolved unambiguously, by preferring whichever language is actually asking for it.
        """

        compatible = []
        partial = []
        consume_only = []
        impls = self.impls
        for impl in impls:
            classification = self.classify_impl(impl, component, preferred_impl=preferred_impl)
            if classification == _ClasspathEntryRequestClassification.INCOMPATIBLE:
                continue
            elif classification == _ClasspathEntryRequestClassification.COMPATIBLE:
                compatible.append(impl)
            elif classification == _ClasspathEntryRequestClassification.PARTIAL:
                partial.append(impl)
            elif classification == _ClasspathEntryRequestClassification.CONSUME_ONLY:
                consume_only.append(impl)

        if len(compatible) == 1:
            if not root and compatible[0].root_only:
                raise ClasspathRootOnlyWasInner(
                    "The following targets had dependents, but can only be used as roots in a "
                    f"build graph:\n{component.bullet_list()}"
                )
            return compatible[0](component, resolve, None)

        # No single request can handle the entire component: see whether there are exactly one
        # partial and consume_only impl to handle it together.
        if not compatible and len(partial) == 1 and len(consume_only) == 1:
            # TODO: Precompute which requests might be partial for others?
            if set(partial[0].field_sets).issubset(set(consume_only[0].field_sets_consume_only)):
                return partial[0](component, resolve, consume_only[0](component, resolve, None))

        if compatible:
            impls_str = ", ".join(sorted(impl.__name__ for impl in compatible))
            raise ClasspathSourceAmbiguity(
                f"More than one JVM classpath provider ({impls_str}) was compatible with "
                f"the inputs:\n{component.bullet_list()}"
            )
        else:
            # TODO: There is more subtlety of error messages possible here if there are multiple
            # partial providers, but can cross that bridge when we have them (multiple Scala or Java
            # compiler implementations, for example).
            impls_str = ", ".join(sorted(impl.__name__ for impl in impls))
            raise ClasspathSourceMissing(
                f"No JVM classpath providers (from: {impls_str}) were compatible with the "
                f"combination of inputs:\n{component.bullet_list()}"
            )

    def classify_impl(
        self,
        impl: type[ClasspathEntryRequest],
        component: CoarsenedTarget,
        *,
        preferred_impl: type[ClasspathEntryRequest] | None = None,
    ) -> _ClasspathEntryRequestClassification:
        targets = component.members
        generator_sources = self.generator_sources.get(impl) or frozenset()

        def is_claimed_by(field: type[SourcesField]) -> bool:
            sharing_impls = self.impls_by_generator_source.get(field) or frozenset()
            if preferred_impl is not None and impl in sharing_impls and len(sharing_impls) > 1:
                # More than one impl's codegen can consume this field: only the preferred impl
                # (i.e. the concrete dependent that is asking) claims it.
                return impl == preferred_impl
            return True

        def is_compatible(target: Target) -> bool:
            return (
                # Is directly applicable.
                any(fs.is_applicable(target) for fs in impl.field_sets)
                or
                # Is applicable via generated sources.
                any(target.has_field(g) and is_claimed_by(g) for g in generator_sources)
                or
                # Is applicable via a generator.
                (
                    isinstance(target, TargetFilesGenerator)
                    and any(
                        field in target.generated_target_cls.core_fields and is_claimed_by(field)
                        for field in generator_sources
                    )
                )
            )

        compatible = sum(1 for t in targets if is_compatible(t))
        if compatible == 0:
            return _ClasspathEntryRequestClassification.INCOMPATIBLE
        if compatible == len(targets):
            return _ClasspathEntryRequestClassification.COMPATIBLE

        consume_only = sum(
            1 for t in targets for fs in impl.field_sets_consume_only if fs.is_applicable(t)
        )
        if compatible + consume_only == len(targets):
            return _ClasspathEntryRequestClassification.CONSUME_ONLY
        return _ClasspathEntryRequestClassification.PARTIAL


@rule
async def calculate_jvm_request_types(
    union_membership: UnionMembership,
) -> ClasspathEntryRequestFactory:
    cpe_impls = union_membership.get(ClasspathEntryRequest)

    impls_by_source: dict[type[Field], type[ClasspathEntryRequest]] = {}
    for impl in cpe_impls:
        for field_set in impl.field_sets:
            for field in field_set.required_fields:
                # Assume only one impl per field (normally sound)
                # (note that subsequently, we only check for `SourceFields`, so no need to filter)
                impls_by_source[field] = impl

    # Classify code generator sources by their CPE impl, and build the reverse mapping from a
    # generator's input field to every impl whose codegen consumes it.
    sources_by_impl_: dict[type[ClasspathEntryRequest], list[type[SourcesField]]] = defaultdict(
        list
    )
    impls_by_generator_source_: dict[type[SourcesField], set[type[ClasspathEntryRequest]]] = (
        defaultdict(set)
    )

    for g in union_membership.get(GenerateSourcesRequest):
        if g.output in impls_by_source:
            impl = impls_by_source[g.output]
            sources_by_impl_[impl].append(g.input)
            impls_by_generator_source_[g.input].add(impl)
    sources_by_impl = FrozenDict((key, frozenset(value)) for key, value in sources_by_impl_.items())
    impls_by_generator_source = FrozenDict(
        (key, frozenset(value)) for key, value in impls_by_generator_source_.items()
    )

    return ClasspathEntryRequestFactory(
        tuple(cpe_impls), sources_by_impl, impls_by_generator_source
    )


@dataclass(frozen=True)
class ClasspathEntry:
    """A JVM classpath entry represented as a series of JAR files, and their dependencies.

    `exports` are entries that are part of this one, when a node and some of its dependencies are
    indistinguishable (such as a target without sources, or a `jvm_artifact` and its transitive
    jars). `digest` and `filenames` exclude them; `export_closure`, `args`,
    `immutable_inputs(_args)` and `closure` include them.

    `third_party` is true for an entry fetched from a resolve's lockfile.

    This class additionally keeps filenames in order to preserve classpath ordering for the
    `classpath_arg` method: although Digests encode filenames, they are stored sorted.

    If `[jvm].reproducible_jars`, then all JARs in a classpath entry must have had timestamps
    stripped -- either natively, or via the `pants.jvm.strip_jar` rules.

    TODO: Move to `classpath.py`.
    TODO: Generalize via https://github.com/pantsbuild/pants/issues/13112.

    Note: Non-jar artifacts (e.g., executables with "exe" packaging) may end up on the classpath if
    they are dependencies.
    TODO: Does there need to be a filtering mechanism to exclude non-jar artifacts in the default case?
    """

    digest: Digest
    filenames: tuple[str, ...]
    dependencies: FrozenOrderedSet[ClasspathEntry]
    exports: FrozenOrderedSet[ClasspathEntry]
    third_party: bool

    def __init__(
        self,
        digest: Digest,
        filenames: Iterable[str] = (),
        dependencies: Iterable[ClasspathEntry] = (),
        exports: Iterable[ClasspathEntry] = (),
        third_party: bool = False,
    ):
        object.__setattr__(self, "digest", digest)
        object.__setattr__(self, "filenames", tuple(filenames))
        object.__setattr__(self, "dependencies", FrozenOrderedSet(dependencies))
        object.__setattr__(self, "exports", FrozenOrderedSet(exports))
        object.__setattr__(self, "third_party", third_party)

    @classmethod
    def merge(cls, digest: Digest, entries: Iterable[ClasspathEntry]) -> ClasspathEntry:
        """After merging the Digests for entries, merge their filenames, dependencies and exports."""
        entries = tuple(entries)
        return cls(
            digest,
            (f for cpe in entries for f in cpe.filenames),
            (d for cpe in entries for d in cpe.dependencies),
            (e for cpe in entries for e in cpe.exports),
            third_party=all(cpe.third_party for cpe in entries),
        )

    @classmethod
    def args(
        cls, entries: Iterable[ClasspathEntry], *, prefix: str = "", transitive: bool = False
    ) -> Iterator[str]:
        """Returns the filenames for the given entries and their exports.

        TODO: See whether this method can be completely eliminated in favor of
        `immutable_inputs(_args)`.

        To compute transitive filenames, pass `transitive=True`.
        """
        return iter(
            FrozenOrderedSet(
                os.path.join(prefix, f)
                for cpe in cls._walk(entries, follow_dependencies=transitive)
                for f in cpe.filenames
            )
        )

    @classmethod
    def immutable_inputs(
        cls, entries: Iterable[ClasspathEntry], *, prefix: str = "", transitive: bool = False
    ) -> Iterator[tuple[str, Digest]]:
        """Returns (relpath, Digest) tuples for use with `Process.immutable_input_digests`.

        Includes the entries' exports. To compute transitive input tuples, pass `transitive=True`.
        """
        return iter(
            FrozenOrderedSet(
                (os.path.join(prefix, cpe._immutable_input_dir), cpe.digest)
                for cpe in cls._walk(entries, follow_dependencies=transitive)
            )
        )

    @classmethod
    def immutable_inputs_args(
        cls, entries: Iterable[ClasspathEntry], *, prefix: str = "", transitive: bool = False
    ) -> Iterator[str]:
        """Returns the relative filenames for the given entries to be used as immutable_inputs.

        Includes the entries' exports. To compute transitive filenames, pass `transitive=True`.
        """
        return iter(
            FrozenOrderedSet(
                os.path.join(prefix, cpe._immutable_input_dir, filename)
                for cpe in cls._walk(entries, follow_dependencies=transitive)
                for filename in cpe.filenames
            )
        )

    @classmethod
    def export_closure(cls, entries: Iterable[ClasspathEntry]) -> Iterator[ClasspathEntry]:
        """The given entries, each followed by its transitive exports."""
        return cls._walk(entries, follow_dependencies=False)

    @classmethod
    def closure(cls, roots: Iterable[ClasspathEntry]) -> Iterator[ClasspathEntry]:
        """All ClasspathEntries reachable from the given roots, including exports."""
        return cls._walk(roots, follow_dependencies=True)

    @staticmethod
    def _walk(
        roots: Iterable[ClasspathEntry], *, follow_dependencies: bool
    ) -> Iterator[ClasspathEntry]:
        visited: set[ClasspathEntry] = set()
        queue = deque(roots)
        while queue:
            stack = [queue.popleft()]
            while stack:
                cpe = stack.pop()
                if cpe in visited:
                    continue
                visited.add(cpe)
                yield cpe
                stack.extend(reversed(cpe.exports))
                if follow_dependencies:
                    queue.extend(cpe.dependencies)

    @cached_property
    def _immutable_input_dir(self) -> str:
        return self.digest.fingerprint[:12]

    @cached_property
    def _hashcode(self) -> int:
        return hash(
            (self.digest, self.filenames, self.dependencies, self.exports, self.third_party)
        )

    def _eq_helper(self, other: ClasspathEntry, equal_items: set[tuple[int, int]]) -> bool:
        key = (id(self), id(other))
        if key[0] == key[1] or key in equal_items:
            return True

        is_eq = (
            self.__class__ is other.__class__
            and self._hashcode == other._hashcode
            and self.digest == other.digest
            and self.filenames == other.filenames
            and self.third_party == other.third_party
            and len(self.dependencies) == len(other.dependencies)
            and len(self.exports) == len(other.exports)
            and all(
                self._child_eq(l, r, equal_items)
                for l, r in zip(self.dependencies, other.dependencies)
            )
            and all(self._child_eq(l, r, equal_items) for l, r in zip(self.exports, other.exports))
        )

        # NB: We only track equal items because any non-equal item will cause the entire
        # operation to shortcircuit.
        if is_eq:
            equal_items.add(key)
        return is_eq

    @staticmethod
    def _child_eq(
        left: ClasspathEntry, right: ClasspathEntry, equal_items: set[tuple[int, int]]
    ) -> bool:
        if type(left) is type(right) and type(left).__eq__ is ClasspathEntry.__eq__:
            return left._eq_helper(right, equal_items)
        return left == right

    def __eq__(self, other: Any) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return self._eq_helper(other, set())

    def __hash__(self) -> int:
        return self._hashcode

    def __repr__(self):
        return (
            f"ClasspathEntry({self.filenames}, dependencies={len(self.dependencies)}, "
            f"exports={len(self.exports)})"
        )

    def __str__(self) -> str:
        return repr(self)


class CompileResult(Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEPENDENCY_FAILED = "dependency failed"


@dataclass(frozen=True)
class FallibleClasspathEntry(EngineAwareReturnType):
    description: str
    result: CompileResult
    output: ClasspathEntry | None
    exit_code: int
    stdout: str | None = None
    stderr: str | None = None

    @classmethod
    def from_fallible_process_result(
        cls,
        description: str,
        process_result: FallibleProcessResult,
        output: ClasspathEntry | None,
        *,
        output_simplifier: Simplifier = Simplifier(),
    ) -> FallibleClasspathEntry:
        exit_code = process_result.exit_code
        stderr = output_simplifier.simplify(process_result.stderr)
        return cls(
            description=description,
            result=(CompileResult.SUCCEEDED if exit_code == 0 else CompileResult.FAILED),
            output=output,
            exit_code=exit_code,
            stdout=output_simplifier.simplify(process_result.stdout),
            stderr=stderr,
        )

    @classmethod
    def if_all_succeeded(
        cls, fallible_classpath_entries: Sequence[FallibleClasspathEntry]
    ) -> tuple[ClasspathEntry, ...] | None:
        """If all given FallibleClasspathEntries succeeded, return them as ClasspathEntries."""
        classpath_entries = tuple(fcc.output for fcc in fallible_classpath_entries if fcc.output)
        if len(classpath_entries) != len(fallible_classpath_entries):
            return None
        return classpath_entries

    def level(self) -> LogLevel:
        return LogLevel.ERROR if self.result == CompileResult.FAILED else LogLevel.DEBUG

    def message(self) -> str:
        message = self.description
        message += (
            " succeeded." if self.exit_code == 0 else f" failed (exit code {self.exit_code})."
        )
        if self.stdout:
            message += f"\n{self.stdout}"
        if self.stderr:
            message += f"\n{self.stderr}"
        return message

    def cacheable(self) -> bool:
        # Failed compile outputs should be re-rendered in every run.
        return self.exit_code == 0


@rule(polymorphic=True)
async def get_fallible_classpath_entry(
    req: ClasspathEntryRequest,
    environment_name: EnvironmentName,
) -> FallibleClasspathEntry:
    raise NotImplementedError()


class ClasspathEntryRequests(Collection[ClasspathEntryRequest]):
    pass


class FallibleClasspathEntries(Collection[FallibleClasspathEntry]):
    def if_all_succeeded(self) -> tuple[ClasspathEntry, ...] | None:
        return FallibleClasspathEntry.if_all_succeeded(self)


@dataclass(frozen=True)
class ClasspathDependenciesRequest:
    request: ClasspathEntryRequest
    ignore_generated: bool = False


@rule
async def required_classfiles(fallible_result: FallibleClasspathEntry) -> ClasspathEntry:
    if fallible_result.result == CompileResult.SUCCEEDED:
        assert fallible_result.output
        return fallible_result.output
    # NB: The compile outputs will already have been streamed as FallibleClasspathEntries finish.
    raise Exception(
        f"Compile failed:\nstdout:\n{fallible_result.stdout}\nstderr:\n{fallible_result.stderr}"
    )


@rule
async def classpath_dependency_requests(
    classpath_entry_request: ClasspathEntryRequestFactory, request: ClasspathDependenciesRequest
) -> ClasspathEntryRequests:
    def ignore_because_generated(coarsened_dep: CoarsenedTarget) -> bool:
        if not request.ignore_generated:
            return False
        if len(coarsened_dep.members) != 1:
            # Do not ignore a dependency which is involved in a cycle.
            return False
        us = request.request.component.representative.address
        them = coarsened_dep.representative.address
        return us.spec_path == them.spec_path and us.target_name == them.target_name

    def ignore_because_file(coarsened_dep: CoarsenedTarget) -> bool:
        return sum(
            1
            for t in coarsened_dep.members
            if t.has_field(FileSourceField)
            or t.has_field(FilesGeneratingSourcesField)
            or t.has_field(RelocatedFilesOriginalTargetsField)
        ) == len(coarsened_dep.members)

    return ClasspathEntryRequests(
        classpath_entry_request.for_targets(
            component=coarsened_dep,
            resolve=request.request.resolve,
            preferred_impl=type(request.request),
        )
        for coarsened_dep in request.request.component.dependencies
        if not ignore_because_generated(coarsened_dep) and not ignore_because_file(coarsened_dep)
    )


@rule
async def compile_classpath_entries(requests: ClasspathEntryRequests) -> FallibleClasspathEntries:
    return FallibleClasspathEntries(
        await concurrently(
            get_fallible_classpath_entry(**implicitly({request: ClasspathEntryRequest}))
            for request in requests
        )
    )


def rules():
    return collect_rules()
