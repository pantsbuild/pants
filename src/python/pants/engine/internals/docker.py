# Copyright 2022 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).
from dataclasses import dataclass

from pants.util.frozendict import FrozenDict


@dataclass(frozen=True)
class DockerResolveImageRequest:
    image_name: str
    platform: str
    env: FrozenDict[str, str] = FrozenDict()


@dataclass(frozen=True)
class DockerResolveImageResult:
    image_id: str
