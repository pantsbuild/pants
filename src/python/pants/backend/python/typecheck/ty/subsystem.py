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


class Ty(TemplatedExternalTool):
    options_scope = "ty"
    name = "Ty"
    help = softwrap("""An extremely fast Python type checker (https://github.com/astral-sh/ty).""")

    default_version = "1.5.0"
    default_known_versions = [
        "1.5.0|linux_arm64|c36bc9968dcc9dd8788bd220eef0b3d988e9e160cb4326ef43fb2796466eddd2|15333801",
        "1.5.0|linux_x86_64|de0fbbcdecc1de7c6afc6f27719e342786113836ee1dc493c998b5a311e95e2e|17659351",
        "1.5.0|macos_arm64|96d7d389ffea673a1e5e2c4123a47eb59ea5726af0ffa120f9f7e3925afc2d0b|14851018",
        "1.5.0|macos_x86_64|64919a4531c11e0af258d966fd0f87cb8e9db60d708885be50be695f2dce80ca|15171226",
    ]

    default_url_template = (
        "https://github.com/astral-sh/ty/releases/download/{version}/ty-{platform}.tar.gz"
    )

    default_url_platform_mapping = {
        "linux_arm64": "aarch64-unknown-linux-gnu",
        "linux_x86_64": "x86_64-unknown-linux-gnu",
        "macos_arm64": "aarch64-apple-darwin",
        "macos_x86_64": "x86_64-apple-darwin",
    }

    def generate_exe(self, plat: Platform) -> str:
        return f"ty-{self.default_url_platform_mapping[plat.value]}/ty"

    skip = SkipOption("check")
    args = ArgsListOption(example="--version")

    _interpreter_constraints = StrListOption(
        advanced=True,
        default=["CPython>=3.8,<3.15"],
        help="Python interpreter constraints for Ty.",
    )

    @property
    def interpreter_constraints(self) -> InterpreterConstraints:
        """The interpreter constraints to use when installing and running the tool.

        This assumes you have set the class property `register_interpreter_constraints = True`.
        """
        return InterpreterConstraints(self._interpreter_constraints)

    def config_request(self) -> ConfigFilesRequest:
        """Ty will look for a `pyproject.toml` (with a `[tool.ty]` section) in the project root."""

        # TODO: Add support for ty.toml, and scanning parent directories
        # TODO: Should XDG config also be supported? Ty handles it - but that would make for non-reproducible results across systems
        return ConfigFilesRequest(
            discovery=True,
            check_content={"pyproject.toml": b"[tool.ty"},
        )


def rules() -> Iterable[Rule | UnionRule]:
    return (
        *collect_rules(),
        *Ty.rules(),
        UnionRule(ExportableTool, Ty),
    )
