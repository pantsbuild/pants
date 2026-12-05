# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import pytest

from pants.option.bootstrap_options import LocalStoreBackend, LocalStoreOptions
from pants.option.errors import ParseError
from pants.option.option_value_container import OptionValueContainer
from pants.option.options_bootstrapper import OptionsBootstrapper


def parse_bootstrap_options(*args: str) -> OptionValueContainer:
    return OptionsBootstrapper.create(
        args=["pants", "--pants-config-files=[]", *args],
        env={},
        allow_pantsrc=False,
    ).bootstrap_options.for_global_scope()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((), LocalStoreBackend.LMDB),
        (("--local-store-backend=lmdb",), LocalStoreBackend.LMDB),
        (("--local-store-backend=heed",), LocalStoreBackend.HEED),
    ],
)
def test_local_store_backend(args: tuple[str, ...], expected: LocalStoreBackend) -> None:
    options = parse_bootstrap_options(*args)
    assert LocalStoreOptions.from_options(options).backend is expected


def test_local_store_backend_cli_rejects_sqlite() -> None:
    with pytest.raises(ParseError, match="sqlite"):
        parse_bootstrap_options("--local-store-backend=sqlite")
