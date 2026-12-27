# Copyright 2023 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).
import os
from pathlib import Path
from typing import Any

import pytest

from pants.backend.docker.target_types import DockerImageBuildSecretsOptionField
from pants.engine.internals.native_engine import Address
from pants.engine.target import InvalidFieldException, InvalidFieldTypeException


@pytest.mark.parametrize(
    "src, expected",
    [
        (
            "/absolute/path",
            "/absolute/path",
        ),
        (
            "./relative/path",
            str(Path.cwd().joinpath("./relative/path")),
        ),
        (
            "~/home/path",
            os.path.expanduser("~/home/path"),
        ),
    ],
    ids=[
        "absolute_path",
        "relative_path",
        "homedir_path",
    ],
)
def test_secret_path_resolvement(src: str, expected: str):
    Path.cwd().joinpath("pants.toml").write_text("")
    secrets_option_field = DockerImageBuildSecretsOptionField(
        {"mysecret": src}, address=Address("")
    )
    values = list(secrets_option_field.option_values())

    assert values == [f"id=mysecret,src={expected}"]
    assert secrets_option_field.env_vars == ()


@pytest.mark.parametrize(
    "src, expected",
    [
        (
            "/absolute/path",
            "/absolute/path",
        ),
        (
            "./relative/path",
            str(Path.cwd().joinpath("subdir/relative/path")),
        ),
        (
            "repo/relative/path",
            str(Path.cwd().joinpath("repo/relative/path")),
        ),
        (
            "~/home/path",
            os.path.expanduser("~/home/path"),
        ),
    ],
    ids=[
        "absolute_path",
        "target_relative_path",
        "repo_relative_path",
        "homedir_path",
    ],
)
def test_secret_dict_src_path_resolvement(src: str, expected: str) -> None:
    Path.cwd().joinpath("pants.toml").write_text("")
    secrets_option_field = DockerImageBuildSecretsOptionField(
        {"mysecret": {"src": src}}, address=Address("subdir")
    )
    values = list(secrets_option_field.option_values())

    assert values == [f"id=mysecret,src={expected}"]
    assert secrets_option_field.env_vars == ()


def test_secret_dict_env_and_mixed() -> None:
    Path.cwd().joinpath("pants.toml").write_text("")
    secrets_option_field = DockerImageBuildSecretsOptionField(
        {
            "file-shorthand": "/var/secrets/a",
            "file-explicit": {"src": "./secret.txt"},
            "token-1": {"env": "GITHUB_TOKEN"},
            "token-2": {"env": "NPM_TOKEN"},
            "token-dup": {"env": "GITHUB_TOKEN"},
        },
        address=Address("pkg"),
    )

    assert list(secrets_option_field.option_values()) == [
        "id=file-shorthand,src=/var/secrets/a",
        f"id=file-explicit,src={Path.cwd().joinpath('pkg/secret.txt')}",
        "id=token-1,env=GITHUB_TOKEN",
        "id=token-2,env=NPM_TOKEN",
        "id=token-dup,env=GITHUB_TOKEN",
    ]
    assert secrets_option_field.env_vars == ("GITHUB_TOKEN", "NPM_TOKEN")


@pytest.mark.parametrize(
    "raw_value",
    [
        ["not-a-dict"],
        {123: "/path"},
        {"mysecret": 123},
        {"mysecret": {"env": 123}},
        {"mysecret": {123: "MY_TOKEN"}},
    ],
    ids=[
        "not_a_mapping",
        "non_str_key",
        "non_str_or_dict_value",
        "non_str_nested_value",
        "non_str_nested_key",
    ],
)
def test_secret_invalid_types(raw_value: Any) -> None:
    with pytest.raises(InvalidFieldTypeException):
        DockerImageBuildSecretsOptionField(raw_value, address=Address("pkg"))


@pytest.mark.parametrize(
    "raw_value",
    [
        {"mysecret": {}},
        {"mysecret": {"src": "/path", "env": "MY_TOKEN"}},
        {"mysecret": {"unknown": "value"}},
        {"mysecret": {"env": ""}},
        {"mysecret": {"env": "MY_TOKEN=inline-value"}},
        {"mysecret": {"env": "MY_TOKEN_*"}},
        {"mysecret": {"env": "1INVALID"}},
        {"mysecret": {"env": "HAS SPACE"}},
        {"mysecret": {"src": ""}},
    ],
    ids=[
        "empty_dict",
        "both_src_and_env",
        "unknown_key",
        "empty_env",
        "env_with_value",
        "env_with_glob",
        "env_leading_digit",
        "env_with_space",
        "empty_src",
    ],
)
def test_secret_invalid_dict_values(raw_value: dict[str, Any]) -> None:
    with pytest.raises(InvalidFieldException):
        DockerImageBuildSecretsOptionField(raw_value, address=Address("pkg"))
