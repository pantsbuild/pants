# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

from collections.abc import Iterable

from pants.backend.python.util_rules.interpreter_constraints import (
    InterpreterConstraints,
)
from pants.core.goals.resolves import ExportableTool
from pants.core.util_rules.config_files import ConfigFilesRequest
from pants.core.util_rules.external_tool import TemplatedExternalTool
from pants.engine.platform import Platform
from pants.engine.rules import Rule, collect_rules
from pants.engine.unions import UnionRule
from pants.option.option_types import ArgsListOption, SkipOption, StrListOption
from pants.util.strutil import softwrap


class Pyrefly(TemplatedExternalTool):
    options_scope = "pyrefly"
    name = "Pyrefly"
    help = softwrap(
        """A fast type checker and language server for Python (https://github.com/facebook/pyrefly)."""
    )

    default_version = "1.5.3"
    default_known_versions = [
        "1.5.3|linux_arm64|935e4189a97ae137746fe92c4e60099a4cc3dd3c09aa4a6bb4e1ac3a48c64d2b|15917836",
        "1.5.3|linux_x86_64|249cd42414923d4bf3df7db7f2f1d6bb7b2fd4d101389a1bf50844b10bd21f4f|17375143",
        "1.5.3|macos_arm64|2b56872d1041d012c9cb996559035c2a33a7a08b9667e8ac456c552b385b490f|15553173",
        "1.5.3|macos_x86_64|7063d85e94203a1469f00fbcd2b2f8a6843eefffc11245e3a529a9a84017b00a|16260401",
    ]

    default_url_template = "https://github.com/pyrefly-org/pyrefly/releases/download/{version}/pyrefly-{platform}.tar.gz"

    default_url_platform_mapping = {
        "linux_arm64": "linux-arm64",
        "linux_x86_64": "linux-x86_64",
        "macos_arm64": "macos-arm64",
        "macos_x86_64": "macos-x86_64",
    }

    def generate_exe(self, plat: Platform) -> str:
        return "pyrefly"

    skip = SkipOption("check")
    args = ArgsListOption(example="--version")

    _interpreter_constraints = StrListOption(
        advanced=True,
        default=["CPython>=3.8,<3.15"],
        help="Python interpreter constraints for Pyrefly.",
    )

    @property
    def interpreter_constraints(self) -> InterpreterConstraints:
        """The interpreter constraints to use when installing and running the tool.

        This assumes you have set the class property `register_interpreter_constraints = True`.
        """
        return InterpreterConstraints(self._interpreter_constraints)

    def config_request(self) -> ConfigFilesRequest:
        """Pyrefly will look for a `pyproject.toml` (with a `[tool.pyrefly]` section) in the project root."""

        # TODO: Add support for pyrefly.toml, and scanning parent directories
        return ConfigFilesRequest(
            discovery=True,
            check_content={"pyproject.toml": b"[tool.pyrefly"},
        )


def rules() -> Iterable[Rule | UnionRule]:
    return (
        *collect_rules(),
        *Pyrefly.rules(),
        UnionRule(ExportableTool, Pyrefly),
    )
