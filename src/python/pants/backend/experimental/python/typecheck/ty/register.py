# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

"""An extremely fast Python type checker and language server, written in Rust.

See https://github.com/astral-sh/ty for details.
"""

from collections.abc import Iterable

from pants.backend.python.typecheck.ty import rules as ty_rules
from pants.backend.python.typecheck.ty import skip_field
from pants.engine.rules import Rule
from pants.engine.unions import UnionRule


def rules() -> Iterable[Rule | UnionRule]:
    return (*ty_rules.rules(), *skip_field.rules())
