# Copyright 2022 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from textwrap import dedent

import pytest

from pants.testutil.pants_integration_test import PantsResult, run_pants_with_workdir
from pants.util.contextutil import temporary_dir
from pants.vcs.changed import DependentsOption


def _isolated_git_env() -> dict[str, str]:
    # Inherited `GIT_DIR` and friends (e.g. when run from a git hook) override `cwd`. The Pants
    # subprocess does not need the same scrubbing because its hermetic env drops them already.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(_GIT_CONFIG_ISOLATION)
    return env


# Keeps the user's git config out of the tests, e.g. `diff.mnemonicPrefix` breaks `--changed-since`.
_GIT_CONFIG_ISOLATION = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def _run_git(root: str, command: list[str]) -> None:
    subprocess.run(
        ["git", *command],
        cwd=root,
        env=_isolated_git_env(),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _init_repo(root: str, project: dict[str, str]) -> None:
    _run_git(root, ["init"])
    _run_git(root, ["config", "user.email", "you@example.com"])
    _run_git(root, ["config", "user.name", "Your Name"])
    _run_git(root, ["config", "commit.gpgsign", "false"])
    _run_git(root, ["config", "core.excludesFile", "/dev/null"])
    for fp, content in {"BUILDROOT": "", **project}.items():
        create_file(root, fp, content)
    _run_git(root, ["add", "."])
    _run_git(root, ["commit", "-m", "blah"])


_GITIGNORE = dedent(
    """\
    .pants.d/
    __pycache__
    .coverage.*  # For some reason, CI adds these files
    """
)

_SHELL_PROJECT = {
    ".gitignore": _GITIGNORE,
    "app.sh": "source dep.sh",
    "dep.sh": "source transitive.sh",
    "transitive.sh": "",
    "standalone.sh": "",
    "BUILD": dedent(
        """\
        # Use a target generator to test some of its semantics.
        shell_sources(
            name="lib",
            sources=["app.sh", "dep.sh", "transitive.sh", "!standalone.sh"],
            tags=["a"],
            overrides={
                "dep.sh": {"tags": ["b"]},
            },
        )

        shell_source(
            name="standalone",
            source="standalone.sh",
            tags=["a"],
        )
        """
    ),
}


@contextmanager
def _temporary_repo(project: dict[str, str]) -> Iterator[str]:
    # The project lives outside the caller's checkout so that running this module directly
    # cannot touch the surrounding repository.
    with temporary_dir() as tmp:
        # Pants and git report the resolved path, which differs from `tmp` where /tmp is a symlink.
        root = os.path.realpath(tmp)
        _init_repo(root, project)
        yield root


@pytest.fixture
def repo() -> Iterator[str]:
    with _temporary_repo(_SHELL_PROJECT) as root:
        yield root


def create_file(root: str, fp: str, content: str) -> None:
    full_fp = Path(root, fp)
    full_fp.parent.mkdir(parents=True, exist_ok=True)
    full_fp.write_text(content)


def append_to_file(root: str, fp: str, content: str) -> None:
    with Path(root, fp).open("a") as f:
        f.write(content)


def delete_file(root: str, fp: str) -> None:
    Path(root, fp).unlink()


def reset_edits(root: str) -> None:
    _run_git(root, ["checkout", "--", "."])


def _run_pants_goal(
    root: str,
    goal: str,
    dependents: DependentsOption = DependentsOption.NONE,
    *,
    extra_args: list[str] | None = None,
) -> PantsResult:
    return run_pants_with_workdir(
        [
            *(extra_args or ()),
            "--changed-since=HEAD",
            "--print-stacktrace",
            f"--changed-dependents={dependents.value}",
            goal,
        ],
        workdir=str(Path(root, ".pants.d", "workdir")),
        cwd=root,
        use_pantsd=False,
        extra_env=_GIT_CONFIG_ISOLATION,
        config={
            "GLOBAL": {"backend_packages": ["pants.backend.python", "pants.backend.shell"]},
            "python": {"interpreter_constraints": ["==3.14.*"]},
        },
    )


def assert_list_stdout(
    root: str,
    expected: list[str],
    dependents: DependentsOption = DependentsOption.NONE,
    *,
    extra_args: list[str] | None = None,
) -> None:
    result = _run_pants_goal(root, "list", dependents=dependents, extra_args=extra_args)
    result.assert_success()
    assert sorted(result.stdout.strip().splitlines()) == sorted(expected)


def assert_count_loc(
    root: str,
    dependents: DependentsOption = DependentsOption.NONE,
    *,
    expected_num_files: int,
    extra_args: list[str] | None = None,
) -> None:
    result = _run_pants_goal(root, "count-loc", dependents=dependents, extra_args=extra_args)
    result.assert_success()
    if expected_num_files:
        assert f"Total                        {expected_num_files}" in result.stdout
    else:
        assert not result.stdout


def test_fixture_does_not_touch_surrounding_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for https://github.com/pantsbuild/pants/issues/23824."""
    outer = tmp_path / "outer"
    outer.mkdir()
    # Built without the helpers under test, and with config values that differ from theirs, so a
    # leaked `git config` shows up in the snapshot.
    for cmd in (
        ["init"],
        ["config", "user.email", "outer@example.com"],
        ["config", "user.name", "Outer"],
        ["config", "commit.gpgsign", "false"],
    ):
        subprocess.run(["git", *cmd], cwd=outer, env=_isolated_git_env(), check=True)
    (outer / "BUILDROOT").write_text("")
    (outer / "sentinel.txt").write_text("keep")
    for cmd in (["add", "."], ["commit", "-m", "outer"]):
        subprocess.run(
            ["git", *cmd], cwd=outer, env=_isolated_git_env(), check=True, capture_output=True
        )
    (outer / "untracked.txt").write_text("keep")

    def snapshot() -> tuple[str, ...]:
        return tuple(
            subprocess.run(
                ["git", *cmd],
                cwd=outer,
                env=_isolated_git_env(),
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            for cmd in (
                ["rev-parse", "HEAD"],
                ["status", "--porcelain"],
                ["config", "--local", "-l"],
            )
        )

    before = snapshot()
    monkeypatch.chdir(outer)
    monkeypatch.setenv("GIT_DIR", str(outer / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(outer))
    with _temporary_repo(_SHELL_PROJECT) as root:
        assert not Path(root).is_relative_to(outer.resolve())
        append_to_file(root, "standalone.sh", "# foo")
        assert_list_stdout(root, ["//:standalone"])
        reset_edits(root)
        assert_list_stdout(root, [])
    assert snapshot() == before
    assert (outer / "untracked.txt").read_text() == "keep"
    assert not (outer / ".pants.d").exists()


def test_no_changes(repo: str) -> None:
    assert_list_stdout(repo, [])
    assert_count_loc(repo, expected_num_files=0)


def test_change_no_deps(repo: str) -> None:
    append_to_file(repo, "standalone.sh", "# foo")
    for dependents in DependentsOption:
        assert_list_stdout(repo, ["//:standalone"], dependents)
        assert_count_loc(repo, expected_num_files=1)


def test_change_transitive_dep(repo: str) -> None:
    append_to_file(repo, "transitive.sh", "# foo")
    assert_list_stdout(repo, ["//transitive.sh:lib"])
    assert_count_loc(repo, expected_num_files=1)

    assert_list_stdout(repo, ["//dep.sh:lib", "//transitive.sh:lib"], DependentsOption.DIRECT)
    assert_count_loc(repo, DependentsOption.DIRECT, expected_num_files=2)

    assert_list_stdout(
        repo, ["//app.sh:lib", "//dep.sh:lib", "//transitive.sh:lib"], DependentsOption.TRANSITIVE
    )

    assert_count_loc(repo, DependentsOption.TRANSITIVE, expected_num_files=3)


def test_unowned_file(repo: str) -> None:
    """Unowned files should still work with target-less goals like `count-loc`.

    If a file was removed, the target-less goals should simply ignore it.
    """
    create_file(repo, "dir/some_file.sh", "# blah")
    assert_count_loc(repo, expected_num_files=1)
    assert_list_stdout(repo, [])

    delete_file(repo, "dir/some_file.sh")
    assert_count_loc(repo, expected_num_files=0)


def test_delete_generated_target(repo: str) -> None:
    """If a generated target is deleted, we claim the target generator was modified.

    It's unlikely these are actually the semantics we want...See:
    * https://github.com/pantsbuild/pants/issues/13232
    * https://github.com/pantsbuild/pants/issues/14975
    """
    delete_file(repo, "transitive.sh")
    for dependents in DependentsOption:
        assert_list_stdout(repo, ["//:lib"], dependents)
        assert_count_loc(repo, dependents, expected_num_files=2)

    # Make sure that our fix for https://github.com/pantsbuild/pants/issues/15544 does not break
    # this test when using `--tag`.
    for dependents in (DependentsOption.NONE, DependentsOption.TRANSITIVE):
        assert_list_stdout(repo, ["//:lib"], dependents, extra_args=["--tag=a"])
        assert_count_loc(repo, dependents, expected_num_files=1, extra_args=["--tag=a"])

    # If we also edit a sibling generated target, we should still (for now at least) include the
    # target generator.
    append_to_file(repo, "app.sh", "# foo")
    for dependents in DependentsOption:
        assert_list_stdout(repo, ["//:lib", "//app.sh:lib"], dependents)
        assert_count_loc(repo, dependents, expected_num_files=2)


def test_delete_atom_target(repo: str) -> None:
    delete_file(repo, "standalone.sh")
    assert_list_stdout(repo, ["//:standalone"])

    # The target-less goal code path will trigger checking that `sources` are valid.
    result = _run_pants_goal(repo, "count-loc")
    result.assert_failure()
    assert "must have 1 file, but it had 0 files." in result.stderr


def test_change_build_file(repo: str) -> None:
    """Testing BUILD file invalidation with and without block-level tracking.

    By default, we are overly conservative and assume any BUILD file change affects all targets.
    With --enable-target-origin-sources-blocks=True, we use AST block tracking to precisely map changes.
    """
    append_to_file(repo, "BUILD", "# foo")

    # Default behavior: Overly conservative (Flag is False)
    # Note that the target generator `//:lib` does not show up.
    assert_list_stdout(
        repo, ["//app.sh:lib", "//dep.sh:lib", "//transitive.sh:lib", "//:standalone"]
    )
    assert_count_loc(repo, expected_num_files=4)

    # Smart Behavior: Block-level tracking (Flag is True)
    # Since we only added a comment, no targets are invalidated.
    assert_list_stdout(repo, [], extra_args=["--enable-target-origin-sources-blocks=True"])


def test_different_build_file_changed(repo: str) -> None:
    """Only invalidate if the BUILD file where a target is defined has changed, even if the changed
    BUILD file is in the same directory."""
    create_file(repo, "BUILD.txt", "")
    assert_list_stdout(repo, [])
    assert_count_loc(repo, expected_num_files=1)


def test_tag_filtering(repo: str) -> None:
    append_to_file(repo, "dep.sh", "# foo")
    append_to_file(repo, "standalone.sh", "# foo")

    assert_list_stdout(repo, ["//dep.sh:lib", "//:standalone"])
    assert_count_loc(repo, expected_num_files=2)

    assert_list_stdout(repo, ["//dep.sh:lib"], extra_args=["--tag=+b"])
    assert_count_loc(repo, expected_num_files=1, extra_args=["--tag=+b"])

    assert_list_stdout(repo, ["//:standalone"], extra_args=["--tag=-b"])
    assert_count_loc(repo, expected_num_files=1, extra_args=["--tag=-b"])

    assert_list_stdout(repo, ["//dep.sh:lib"], DependentsOption.TRANSITIVE, extra_args=["--tag=+b"])
    assert_count_loc(
        repo, DependentsOption.TRANSITIVE, expected_num_files=1, extra_args=["--tag=+b"]
    )

    # Regression test for https://github.com/pantsbuild/pants/issues/14977: make sure a generated
    # target w/ different tags via `overrides` is excluded no matter what.
    reset_edits(repo)
    append_to_file(repo, "transitive.sh", "# foo")
    assert_list_stdout(
        repo,
        ["//app.sh:lib", "//transitive.sh:lib"],
        DependentsOption.TRANSITIVE,
        extra_args=["--tag=-b"],
    )
    assert_count_loc(
        repo, DependentsOption.TRANSITIVE, expected_num_files=2, extra_args=["--tag=-b"]
    )

    # Regression test for https://github.com/pantsbuild/pants/issues/15544. Don't filter
    # `--changed-since` roots until the very end if using `--changed-dependents`.
    #
    # We change `dep.sh`, which has the tag `b`. When we filter for only tag `a`, we should still
    # find the dependents of `dep.sh`, like `app.sh`, and only then apply the filter.
    reset_edits(repo)
    append_to_file(repo, "dep.sh", "# foo")
    assert_list_stdout(repo, [], DependentsOption.NONE, extra_args=["--tag=a"])
    assert_count_loc(repo, DependentsOption.NONE, expected_num_files=0, extra_args=["--tag=a"])

    assert_list_stdout(repo, ["//app.sh:lib"], DependentsOption.TRANSITIVE, extra_args=["--tag=a"])
    assert_count_loc(
        repo, DependentsOption.TRANSITIVE, expected_num_files=1, extra_args=["--tag=a"]
    )


def test_pants_ignored_file(repo: str) -> None:
    """Regression test for
    https://github.com/pantsbuild/pants/issues/15655#issuecomment-1140081185."""
    create_file(repo, ".ignored/f.txt", "")
    for dependents in (DependentsOption.NONE, DependentsOption.DIRECT):
        assert_list_stdout(repo, [], dependents)
        assert_count_loc(repo, dependents, expected_num_files=0)


def test_deleted_file() -> None:
    # Currently only the python backend supports deleted file deps properly,
    # so we use a python example.
    project = {
        ".gitignore": _GITIGNORE,
        "src/python/top/foo.py": "",
        "src/python/top/bar.py": "import top.foo",
        "src/python/top/bar_test.py": "import top.bar",
        "src/python/top/BUILD": dedent(
            """\
            python_sources()
            python_tests(name="tests")
            """
        ),
    }
    with _temporary_repo(project) as root:
        delete_file(root, "src/python/top/foo.py")
        result = _run_pants_goal(root, "list", DependentsOption.TRANSITIVE)
        result.assert_success()
        assert sorted(result.stdout.strip().splitlines()) == [
            "src/python/top/bar.py",
            "src/python/top/bar_test.py:tests",
            "src/python/top:tests",
            "src/python/top:top",
        ]
