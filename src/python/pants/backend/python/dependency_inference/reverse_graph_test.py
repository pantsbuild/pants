# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import pytest

from pants.backend.project_info.dependents import DependentsGoal
from pants.backend.project_info.dependents import rules as dependents_rules
from pants.backend.python import target_types_rules
from pants.backend.python.dependency_inference import reverse_graph
from pants.backend.python.dependency_inference import rules as dependency_inference_rules
from pants.backend.python.target_types import (
    PythonResolveField,
    PythonSourceField,
    PythonSourcesGeneratorTarget,
    PythonSourceTarget,
)
from pants.backend.visibility.rules import rules as visibility_rules
from pants.core.target_types import ResourceTarget
from pants.core.target_types import rules as core_target_types_rules
from pants.engine.addresses import Address
from pants.engine.internals.parametrize import Parametrize
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import rule
from pants.engine.target import (
    COMMON_TARGET_FIELDS,
    Dependencies,
    FieldSet,
    InferDependenciesRequest,
    InferredDependencies,
    Tags,
    Target,
    ValidatedDependencies,
    ValidateDependenciesRequest,
)
from pants.engine.unions import UnionRule
from pants.testutil.python_rule_runner import PythonRuleRunner
from pants.util.frozendict import FrozenDict

# Edges exercised below: import inference, `__init__.py` inference, explicit `dependencies=[...]`,
# and target-generator -> generated-target edges.
_FILES = {
    "pkg/__init__.py": "VERSION = 1\n",
    "pkg/a.py": "X = 1\n",
    "pkg/b.py": "from pkg.a import X\n",  # import edge b -> a
    "pkg/BUILD": "python_sources()",
    "app/main.py": "from pkg.b import X\n",  # import edge main -> b
    # explicit edge main -> pkg/a.py, plus inferred main -> b
    "app/BUILD": "python_sources(dependencies=['pkg/a.py'])",
}


class _ScriptDependencies(Dependencies):
    pass


class _ScriptWithoutConstraints(Target):
    """Has a Python source and resolve, but none of the fields import inference requires."""

    alias = "script_without_constraints"
    core_fields = (
        *COMMON_TARGET_FIELDS,
        _ScriptDependencies,
        PythonSourceField,
        PythonResolveField,
    )
    help = "test"


def _make_rule_runner(*, extra_rules: tuple = ()) -> PythonRuleRunner:
    return PythonRuleRunner(
        rules=[
            *dependents_rules(),
            *reverse_graph.rules(),
            *dependency_inference_rules.rules(),
            *target_types_rules.rules(),
            *core_target_types_rules(),
            *extra_rules,
        ],
        target_types=[
            PythonSourcesGeneratorTarget,
            PythonSourceTarget,
            ResourceTarget,
            _ScriptWithoutConstraints,
        ],
        objects={"parametrize": Parametrize},
    )


@pytest.fixture
def rule_runner() -> PythonRuleRunner:
    return _make_rule_runner()


def _dependents(
    rule_runner: PythonRuleRunner,
    target: str,
    *,
    batched: bool,
    transitive: bool,
    extra_global_args: tuple[str, ...] = (),
) -> list[str]:
    global_args = ["--source-root-patterns=['/']", *extra_global_args]
    if batched:
        global_args.append("--dependents-inference-use-batched-python")
    args = (["--transitive"] if transitive else []) + [target]
    result = rule_runner.run_goal_rule(
        DependentsGoal,
        global_args=global_args,
        args=args,
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )
    return sorted(result.stdout.splitlines())


def _assert_equivalent(rule_runner: PythonRuleRunner, targets: list[str]) -> None:
    for target in targets:
        for transitive in (False, True):
            per_target = _dependents(rule_runner, target, batched=False, transitive=transitive)
            batched = _dependents(rule_runner, target, batched=True, transitive=transitive)
            assert per_target == batched, (
                f"Divergence for {target} (transitive={transitive}):\n"
                f"  per-target: {per_target}\n"
                f"  batched:    {batched}"
            )


_QUERY_TARGETS = [
    "pkg/a.py",
    "pkg/b.py",
    "pkg/__init__.py",
    "app/main.py",
    "pkg:pkg",
]


def test_batched_matches_per_target(rule_runner: PythonRuleRunner) -> None:
    """The batched fast path must produce identical results to the per-target algorithm."""
    rule_runner.write_files(_FILES)
    _assert_equivalent(rule_runner, _QUERY_TARGETS)


def test_batched_matches_per_target_empty_init(rule_runner: PythonRuleRunner) -> None:
    """An empty `__init__.py` produces no init dependency (content_only), in both paths."""
    files = dict(_FILES)
    files["pkg/__init__.py"] = ""  # empty -> no init dependency under the default content_only mode
    rule_runner.write_files(files)
    _assert_equivalent(rule_runner, _QUERY_TARGETS)


def test_batched_matches_per_target_parametrized_resolves(rule_runner: PythonRuleRunner) -> None:
    """Targets parametrized across resolves are batched (parsed once, owners resolved per-resolve).

    `use.py`'s import of `lib.core` must resolve to `core@resolve=a` from `use@resolve=a` and to
    `core@resolve=b` from `use@resolve=b`, and the `__init__.py` edges must likewise be
    resolve-matched -- exactly as the per-target algorithm produces them.
    """
    rule_runner.write_files(
        {
            "lib/__init__.py": "VERSION = 1\n",
            "lib/core.py": "X = 1\n",
            "lib/use.py": "from lib.core import X\n",  # import edge use -> core (within each resolve)
            "lib/BUILD": "python_sources(resolve=parametrize('a', 'b'))",
            "app/main.py": "import lib.use\n",  # import edge main -> use, only in resolve 'a'
            "app/BUILD": "python_sources(resolve='a')",
        }
    )
    resolve_args = (
        "--python-enable-resolves",
        "--python-resolves={'a': '', 'b': ''}",
        "--python-default-resolve=a",
    )
    targets = [
        "lib/core.py@resolve=a",
        "lib/core.py@resolve=b",
        "lib/use.py@resolve=a",
        "lib/__init__.py@resolve=a",
        "app/main.py",
    ]
    for target in targets:
        for transitive in (False, True):
            per_target = _dependents(
                rule_runner,
                target,
                batched=False,
                transitive=transitive,
                extra_global_args=resolve_args,
            )
            batched = _dependents(
                rule_runner,
                target,
                batched=True,
                transitive=transitive,
                extra_global_args=resolve_args,
            )
            assert per_target == batched, (
                f"Divergence for {target} (transitive={transitive}):\n"
                f"  per-target: {per_target}\n"
                f"  batched:    {batched}"
            )


def test_falls_back_when_ineligible(rule_runner: PythonRuleRunner) -> None:
    """When the batched path can't reproduce a feature (here, asset inference) it must decline and
    the caller's per-target fallback must still produce identical results."""
    rule_runner.write_files(_FILES)
    for target in _QUERY_TARGETS:
        for transitive in (False, True):
            per_target = _dependents(
                rule_runner,
                target,
                batched=False,
                transitive=transitive,
                extra_global_args=("--python-infer-assets",),
            )
            batched = _dependents(
                rule_runner,
                target,
                batched=True,
                transitive=transitive,
                extra_global_args=("--python-infer-assets",),
            )
            assert per_target == batched, (
                f"{target} (transitive={transitive}) diverged via fallback"
            )


_UNOWNED_FILES = {
    "pkg/__init__.py": "",
    "pkg/a.py": "X = 1\n",
    "pkg/b.py": "from pkg.a import X\nimport gone_mod\n",  # gone_mod has no owner
    "pkg/BUILD": "python_sources()",
}


def test_unowned_import_errors_like_per_target(rule_runner: PythonRuleRunner) -> None:
    """An importer with an unowned import goes per-target, so `error` raises in both paths."""
    rule_runner.write_files(_UNOWNED_FILES)
    for batched in (False, True):
        with pytest.raises(ExecutionError, match="gone_mod"):
            _dependents(
                rule_runner,
                "pkg/a.py",
                batched=batched,
                transitive=False,
                extra_global_args=("--python-infer-unowned-dependency-behavior=error",),
            )


def test_unowned_import_matches_per_target(rule_runner: PythonRuleRunner) -> None:
    """The importer's other edges survive its move to the per-target partition."""
    rule_runner.write_files(_UNOWNED_FILES)
    args = ("--python-infer-unowned-dependency-behavior=ignore",)
    for transitive in (False, True):
        per_target = _dependents(
            rule_runner, "pkg/a.py", batched=False, transitive=transitive, extra_global_args=args
        )
        batched = _dependents(
            rule_runner, "pkg/a.py", batched=True, transitive=transitive, extra_global_args=args
        )
        assert per_target == batched
        assert "pkg/b.py" in batched


def test_ambiguous_import_matches_per_target(rule_runner: PythonRuleRunner) -> None:
    """An import that stays ambiguous sends its importer per-target: no edge, as per-target."""
    rule_runner.write_files(
        {
            "one/dup.py": "",
            "one/BUILD": "python_sources()",
            "two/dup.py": "",
            "two/BUILD": "python_sources()",
            "app/main.py": "import dup\n",
            "app/BUILD": "python_sources()",
        }
    )
    args = ("--source-root-patterns=['/one', '/two', '/app']",)
    for target in ("one/dup.py", "two/dup.py"):
        per_target = _dependents(
            rule_runner, target, batched=False, transitive=False, extra_global_args=args
        )
        batched = _dependents(
            rule_runner, target, batched=True, transitive=False, extra_global_args=args
        )
        assert per_target == batched


def test_no_init_edges_for_files_without_python_extension(rule_runner: PythonRuleRunner) -> None:
    """Per-target `__init__.py` inference only looks for ancestors of `.py` and `.pyi` files."""
    rule_runner.write_files(
        {
            "tools/__init__.py": "T = 1\n",
            "tools/tool": "import os\n",
            "tools/BUILD": 'python_sources()\npython_source(name="tool", source="tool")',
        }
    )
    _assert_equivalent(rule_runner, ["tools/__init__.py"])


def test_no_import_edges_without_import_inference_fields(rule_runner: PythonRuleRunner) -> None:
    """A target lacking the import-inference field set gets no import edges, batched or not."""
    rule_runner.write_files(
        {
            "pkg/__init__.py": "",
            "pkg/a.py": "X = 1\n",
            "pkg/BUILD": "python_sources()",
            "scripts/s.py": "from pkg.a import X\n",
            "scripts/BUILD": 'script_without_constraints(name="s", source="s.py")',
        }
    )
    _assert_equivalent(rule_runner, ["pkg/a.py"])


def test_interpreter_constraint_mismatch_raises_like_per_target(
    rule_runner: PythonRuleRunner,
) -> None:
    rule_runner.write_files(
        {
            "lib/a.py": "X = 1\n",
            "lib/BUILD": "python_sources(interpreter_constraints=['==3.12.*'])",
            "app/main.py": "from lib.a import X\n",
            "app/BUILD": "python_sources(interpreter_constraints=['==3.11.*'])",
        }
    )
    for batched in (False, True):
        with pytest.raises(ExecutionError, match="not a subset"):
            _dependents(rule_runner, "lib/a.py", batched=batched, transitive=False)


def test_visibility_violation_raises_like_per_target() -> None:
    rule_runner = _make_rule_runner(extra_rules=tuple(visibility_rules()))
    rule_runner.write_files(
        {
            "lib/a.py": "X = 1\n",
            "lib/BUILD": "python_sources()",
            "app/main.py": "from lib.a import X\n",
            "app/BUILD": '__dependencies_rules__(("*", "!//lib/**", "*"))\npython_sources()',
        }
    )
    for batched in (False, True):
        with pytest.raises(ExecutionError, match="DependencyRuleActionDeniedError"):
            _dependents(rule_runner, "lib/a.py", batched=batched, transitive=False)


def test_file_name_with_glob_metacharacters(rule_runner: PythonRuleRunner) -> None:
    """Generated targets store their source glob-escaped; the batched pass must still match it."""
    rule_runner.write_files(
        {
            "pkg/__init__.py": "VERSION = 1\n",
            "pkg/a.py": "X = 1\n",
            "pkg/we[ird].py": "from pkg.a import X\n",
            "pkg/BUILD": "python_sources()",
        }
    )
    _assert_equivalent(rule_runner, ["pkg/a.py", "pkg/__init__.py"])
    assert "pkg/we[[]ird].py" in _dependents(
        rule_runner, "pkg/a.py", batched=True, transitive=False
    )


class _EverySourceFieldSet(FieldSet):
    required_fields = (PythonSourceField,)


class _InferFromEverySource(InferDependenciesRequest):
    infer_from = _EverySourceFieldSet


@rule
async def _infer_nothing_from_every_source(request: _InferFromEverySource) -> InferredDependencies:
    return InferredDependencies([])


def test_warns_when_another_inference_keeps_sources_out_of_the_batch(caplog) -> None:
    rule_runner = _make_rule_runner(
        extra_rules=(
            _infer_nothing_from_every_source,
            UnionRule(InferDependenciesRequest, _InferFromEverySource),
        )
    )
    rule_runner.write_files(_FILES)
    caplog.set_level(logging.WARNING)
    _assert_equivalent(rule_runner, ["pkg/a.py"])
    assert "_InferFromEverySource" in caplog.text
    assert "batched only 0 of" in caplog.text


def test_no_warning_when_most_sources_are_batched(rule_runner: PythonRuleRunner, caplog) -> None:
    rule_runner.write_files(_FILES)
    caplog.set_level(logging.WARNING)
    _dependents(rule_runner, "pkg/a.py", batched=True, transitive=False)
    assert "use_batched_python" not in caplog.text


def _outcome(rule_runner: PythonRuleRunner, target: str, *, batched: bool, args: tuple[str, ...]):
    try:
        return _dependents(
            rule_runner, target, batched=batched, transitive=False, extra_global_args=args
        )
    except ExecutionError as e:
        return "must have 1 file" in str(e)


@pytest.mark.parametrize("infer_imports", [True, False])
def test_source_file_missing_matches_per_target(
    rule_runner: PythonRuleRunner, infer_imports: bool
) -> None:
    rule_runner.write_files(
        {
            "pkg/a.py": "X = 1\n",
            "pkg/BUILD": 'python_sources()\npython_source(name="init", source="__init__.py")',
        }
    )
    args = (
        "--python-infer-init-files=always",
        f"--python-infer-imports={infer_imports}",
    )
    for target in ("pkg/a.py", "pkg:init"):
        per_target = _outcome(rule_runner, target, batched=False, args=args)
        batched = _outcome(rule_runner, target, batched=True, args=args)
        assert per_target == batched, f"{target}: per-target {per_target}, batched {batched}"


def test_init_file_outside_source_roots(rule_runner: PythonRuleRunner) -> None:
    """`find_ancestor_files` also returns `__init__.py` files above a source root."""
    rule_runner.write_files(
        {
            "src/__init__.py": "TOP = 1\n",
            "src/BUILD": "python_sources()",
            "src/python/pkg/__init__.py": "",
            "src/python/pkg/a.py": "X = 1\n",
            "src/python/pkg/BUILD": "python_sources()",
        }
    )
    args = ("--source-root-patterns=['/src/python']", "--python-infer-init-files=always")
    for target in ("src/__init__.py", "src/python/pkg/__init__.py"):
        per_target = _outcome(rule_runner, target, batched=False, args=args)
        batched = _outcome(rule_runner, target, batched=True, args=args)
        assert per_target == batched, f"{target}: per-target {per_target}, batched {batched}"


@dataclass(frozen=True)
class _TagFieldSet(FieldSet):
    required_fields = (Tags,)

    tags: Tags


class _RejectForbiddenTag(ValidateDependenciesRequest):
    field_set_type = _TagFieldSet


@rule
async def _reject_forbidden_tag(request: _RejectForbiddenTag) -> ValidatedDependencies:
    if "forbidden" in (request.field_set.tags.value or ()):
        raise ValueError(f"{request.field_set.address} is forbidden")
    return ValidatedDependencies()


def test_validation_runs_for_targets_without_edges() -> None:
    rule_runner = _make_rule_runner(
        extra_rules=(
            _reject_forbidden_tag,
            UnionRule(ValidateDependenciesRequest, _RejectForbiddenTag),
        )
    )
    rule_runner.write_files(
        {
            **_FILES,
            "data/r.txt": "",
            "data/BUILD": 'resource(name="r", source="r.txt", tags=["forbidden"])',
        }
    )
    for batched in (False, True):
        with pytest.raises(ExecutionError, match="is forbidden"):
            _dependents(rule_runner, "pkg/a.py", batched=batched, transitive=False)


def test_files_without_import_inference_are_not_parsed(rule_runner: PythonRuleRunner) -> None:
    """Per-target resolution never reads a source that import inference does not apply to."""
    rule_runner.write_files(
        {
            "pkg/__init__.py": "",
            "pkg/a.py": "X = 1\n",
            "pkg/BUILD": "python_sources()",
            "scripts/s.py": "name = '\xe9'\n".encode("latin-1"),
            "scripts/BUILD": 'script_without_constraints(name="s", source="s.py")',
        }
    )
    _assert_equivalent(rule_runner, ["pkg/a.py"])


def test_file_outside_source_roots_reports_the_same_error(rule_runner: PythonRuleRunner) -> None:
    rule_runner.write_files(
        {
            "src/__init__.py": "TOP = 1\n",
            "src/BUILD": "python_sources()",
            "src/python/pkg/a.py": "X = 1\n",
            "src/python/pkg/BUILD": "python_sources()",
        }
    )
    args = ("--source-root-patterns=['/src/python']",)
    for batched in (False, True):
        with pytest.raises(ExecutionError, match="No source root found for `src/__init__.py`"):
            _dependents(
                rule_runner,
                "src/python/pkg/a.py",
                batched=batched,
                transitive=False,
                extra_global_args=args,
            )


def _source_targets(names: list[str]) -> list[Target]:
    return [
        PythonSourceTarget({PythonSourceField.alias: "f.py"}, Address(f"pkg/{name}"))
        for name in names
    ]


def _changed_chunks(
    before: list[Target],
    after: list[Target],
    init_before: tuple[str, ...] = (),
    init_after: tuple[str, ...] = (),
) -> int:
    """How many chunks of `after` are not chunks of `before`, so would run again under pantsd."""

    def chunks(
        targets: list[Target], init_paths: tuple[str, ...]
    ) -> list[reverse_graph._BatchChunk]:
        owners: FrozenDict[str, tuple[tuple[Address, str | None], ...]] = FrozenDict(
            {p: ((Address(os.path.dirname(p)), None),) for p in init_paths}
        )
        return reverse_graph._split_into_chunks(targets, reverse_graph._InitFiles(owners))

    before_chunks = set(chunks(before, init_before))
    return sum(chunk not in before_chunks for chunk in chunks(after, init_after))


def test_adding_or_removing_a_target_changes_few_chunks() -> None:
    targets = _source_targets([f"d{i:05}" for i in range(20_000)])
    chunks = reverse_graph._split_into_chunks(targets, reverse_graph._InitFiles(FrozenDict()))
    assert [tgt for chunk in chunks for tgt in chunk.targets] == targets
    assert len(chunks) > 5

    # The new target sorts before every other one, so it shifts the position of all of them.
    assert _changed_chunks(targets, _source_targets(["a_new"]) + targets) <= 2
    assert _changed_chunks(targets, targets[1:]) <= 1
    assert _changed_chunks(targets, targets[:10_000] + targets[10_001:]) <= 1


def test_adding_an_init_file_changes_only_the_chunks_below_it() -> None:
    targets = _source_targets([f"d{i:05}" for i in range(20_000)])
    inits = ("pkg/__init__.py", "pkg/d00007/__init__.py")
    assert _changed_chunks(targets, targets, inits[:1], inits) == 1
    assert _changed_chunks(targets, targets, (), inits[:1]) > 5
