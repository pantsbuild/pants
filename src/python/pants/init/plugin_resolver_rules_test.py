# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent

import pytest

from pants.engine.pants_lock import pants_lock_bin
from pants.init.plugin_resolver_rules import (
    _UV_PLUGINS_CACHE_DIR,
    _uv_plugins_script,
    _venv_key,
)


def test_venv_key_separates_interpreter_abis() -> None:
    key = _venv_key("3.14.0", ".cpython-314-x86_64-linux-gnu.so", "abc", {})
    assert key == _venv_key("3.14.0", ".cpython-314-x86_64-linux-gnu.so", "abc", {})
    assert key != _venv_key("3.14.0", ".cpython-314t-x86_64-linux-gnu.so", "abc", {})
    assert key != _venv_key("3.14.1", ".cpython-314-x86_64-linux-gnu.so", "abc", {})
    assert key != _venv_key("3.14.0", ".cpython-314-x86_64-linux-gnu.so", "abd", {})


def test_venv_key_ignores_only_path_from_the_environment() -> None:
    def key(**env: str) -> str:
        return _venv_key("3.14.0", ".cpython-314-x86_64-linux-gnu.so", "abc", env)

    assert key(CFLAGS="-O2") == key(CFLAGS="-O2", PATH="/usr/bin")
    assert key(CFLAGS="-O2") != key(CFLAGS="-O3")
    assert key() != key(UV_RESOLUTION="lowest-direct")


@dataclass(frozen=True)
class ScriptHarness:
    sandbox: Path
    # Every tool lives under a directory with a space in its name, as a home directory can have.
    tools: Path
    uv_log: Path
    pip_args_log: Path

    def run(
        self, python: Path, *, force: bool = False, cert: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        def tool(name: str) -> str:
            found = shutil.which(name)
            assert found is not None
            linked = self.tools / name
            if not linked.exists():
                linked.symlink_to(found)
            return str(linked)

        script = _uv_plugins_script(
            venv_key="key",
            uv_args=(str(self.tools / "uv"), "--no-config"),
            python=str(python),
            realpath=tool("realpath"),
            rm=tool("rm"),
            flock=None,
            pants_lock=str(self.tools / "pants_lock"),
            force=force,
            cert=cert,
        )
        return subprocess.run(
            ["bash", "-c", script], cwd=self.sandbox, capture_output=True, text=True
        )

    def uv_calls(self) -> list[str]:
        return self.uv_log.read_text().splitlines() if self.uv_log.exists() else []

    def generations(self) -> list[Path]:
        return sorted((self.sandbox / _UV_PLUGINS_CACHE_DIR).glob("key.*.venv"))

    def interpreter(self, name: str) -> Path:
        python = self.sandbox / name / "python"
        python.parent.mkdir()
        python.symlink_to(sys.executable)
        return python


@pytest.fixture
def harness(tmp_path: Path) -> ScriptHarness:
    sandbox = tmp_path / "sandbox"
    (sandbox / _UV_PLUGINS_CACHE_DIR).mkdir(parents=True)
    tools = tmp_path / "tools with space"
    tools.mkdir()
    shutil.copy(pants_lock_bin(), tools / "pants_lock")
    uv_log = tmp_path / "uv.log"
    pip_args_log = tmp_path / "pip-args.log"
    # Stands in for uv: `venv` links the requested interpreter in, `pip install` can be made to
    # fail, and every call is recorded.
    uv = tools / "uv"
    uv.write_text(
        dedent(
            f"""\
            #!/usr/bin/env bash
            set -eu
            shift
            echo "$1" >> "{uv_log}"
            if [ "$1" = venv ]; then
                while [ $# -gt 1 ]; do
                    [ "$1" = --python ] && python="$2"
                    shift
                done
                mkdir -p "$1/bin"
                ln -s "${{python}}" "$1/bin/python"
            elif [ -e "{tmp_path}/fail-install" ]; then
                echo "No solution found" >&2
                exit 1
            else
                echo "$@" > "{pip_args_log}"
            fi
            """
        )
    )
    uv.chmod(0o755)
    return ScriptHarness(sandbox, tools, uv_log, pip_args_log)


def test_uv_plugins_script_builds_once_then_reuses(harness: ScriptHarness) -> None:
    python = harness.interpreter("py")

    first = harness.run(python)
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip()
    assert harness.uv_calls() == ["venv", "pip"]

    second = harness.run(python)
    assert second.returncode == 0, second.stderr
    assert second.stdout == first.stdout
    assert harness.uv_calls() == ["venv", "pip"]


def test_uv_plugins_script_force_rebuilds(harness: ScriptHarness) -> None:
    python = harness.interpreter("py")
    assert harness.run(python).returncode == 0
    forced = harness.run(python, force=True)
    assert forced.returncode == 0, forced.stderr
    assert harness.uv_calls() == ["venv", "pip", "venv", "pip"]


def test_uv_plugins_script_rebuilds_when_interpreter_is_gone(harness: ScriptHarness) -> None:
    old_python = harness.interpreter("old")
    assert harness.run(old_python).returncode == 0
    shutil.rmtree(old_python.parent)

    new_python = harness.interpreter("new")
    rebuilt = harness.run(new_python)
    assert rebuilt.returncode == 0, rebuilt.stderr
    assert harness.uv_calls() == ["venv", "pip", "venv", "pip"]
    venv_python = harness.sandbox / _UV_PLUGINS_CACHE_DIR / "key" / "bin" / "python"
    assert venv_python.readlink() == new_python


def test_uv_plugins_script_does_not_publish_a_failed_install(harness: ScriptHarness) -> None:
    python = harness.interpreter("py")
    fail_marker = harness.sandbox.parent / "fail-install"
    fail_marker.touch()

    failed = harness.run(python)
    assert failed.returncode != 0
    assert "No solution found" in failed.stderr
    assert not (harness.sandbox / _UV_PLUGINS_CACHE_DIR / "key").exists()
    assert harness.generations() == []

    fail_marker.unlink()
    retried = harness.run(python)
    assert retried.returncode == 0, retried.stderr
    assert harness.uv_calls() == ["venv", "pip", "venv", "pip"]


def test_uv_plugins_script_failed_force_keeps_the_published_venv(harness: ScriptHarness) -> None:
    python = harness.interpreter("py")
    first = harness.run(python)
    assert first.returncode == 0, first.stderr
    (harness.sandbox.parent / "fail-install").touch()

    forced = harness.run(python, force=True)
    assert forced.returncode != 0
    assert len(harness.generations()) == 1
    (harness.sandbox.parent / "fail-install").unlink()
    after = harness.run(python)
    assert after.returncode == 0, after.stderr
    assert after.stdout == first.stdout
    assert harness.uv_calls() == ["venv", "pip", "venv", "pip"]


def test_uv_plugins_script_force_keeps_replaced_generations(harness: ScriptHarness) -> None:
    python = harness.interpreter("py")
    link = harness.sandbox / _UV_PLUGINS_CACHE_DIR / "key"
    assert harness.run(python).returncode == 0
    first = link.resolve()
    assert harness.run(python, force=True).returncode == 0
    second = link.resolve()
    assert harness.run(python, force=True).returncode == 0
    third = link.resolve()
    assert len({first, second, third}) == 3
    assert harness.generations() == sorted([first, second, third])


def test_uv_plugins_script_passes_the_ca_bundle(harness: ScriptHarness) -> None:
    python = harness.interpreter("py")
    assert harness.run(python, cert="certs/ca.pem").returncode == 0
    assert "--cert certs/ca.pem" in harness.pip_args_log.read_text()
