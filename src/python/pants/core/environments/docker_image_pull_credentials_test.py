# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import base64
import json
import os
import socketserver
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from textwrap import dedent
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from pants.core.environments.rules import rules as environments_rules
from pants.core.environments.target_types import DockerEnvironmentTarget
from pants.engine.environment import EnvironmentName
from pants.engine.internals.native_engine import ProcessExecutionEnvironment
from pants.pantsd.pants_daemon import _PRESERVED_ENV_VARS
from pants.testutil.rule_runner import QueryRule, RuleRunner
from pants.util.contextutil import hermetic_environment_as

EXPECTED_USERNAME = "_json_key"
EXPECTED_SECRET = "gar-access-token-from-fakegcloud"
IMAGE_ID = "sha256:" + "a" * 64


@dataclass
class MockDockerDaemon:
    docker_host: str
    pulled_images: set[str] = field(default_factory=set)
    seen_pulls: list[dict[str, Any]] = field(default_factory=list)

    def reset(self) -> None:
        self.pulled_images.clear()
        self.seen_pulls.clear()


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


@pytest.fixture(scope="module")
def mock_docker_daemon() -> Iterator[MockDockerDaemon]:
    """Minimal mock Docker Engine HTTP API over a Unix socket for testing pull credentials.

    Module-scoped because the Rust `DOCKER` client is stored in a process-wide `OnceCell`, and
    uses a short `/tmp` directory to stay well within macOS's 104-byte Unix socket path limit.
    """
    state = MockDockerDaemon(docker_host="")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path.endswith("/version"):
                self._send_json(200, {"ApiVersion": "1.45", "Version": "27.0.0"})
                return

            if "/images/" in self.path and self.path.endswith("/json"):
                _prefix, _, rest = self.path.partition("/images/")
                image_name = unquote(rest.removesuffix("/json"))
                if image_name in state.pulled_images:
                    self._send_json(200, {"Id": IMAGE_ID})
                else:
                    self._send_json(404, {"message": f"No such image: {image_name}"})
                return

            self._send_json(404, {"message": f"Unhandled GET {self.path}"})

        def do_POST(self) -> None:
            if "/images/create" not in self.path:
                self._send_json(404, {"message": f"Unhandled POST {self.path}"})
                return

            query = parse_qs(urlparse(self.path).query)
            from_image = query.get("fromImage", [""])[0]
            auth_header = self.headers.get("X-Registry-Auth")
            decoded: dict[str, Any] | None = None
            if auth_header:
                decoded = json.loads(base64.b64decode(auth_header).decode())
            state.seen_pulls.append(
                {"from_image": from_image, "auth_header": auth_header, "decoded": decoded}
            )

            if (
                decoded is not None
                and decoded.get("username") == EXPECTED_USERNAME
                and decoded.get("password") == EXPECTED_SECRET
            ):
                state.pulled_images.add(from_image)
                self._send_json(200, {"status": "Status: Downloaded newer image"})
            else:
                self._send_json(
                    403,
                    {
                        "message": (
                            'Permission "artifactregistry.repositories.downloadArtifacts" '
                            "denied on resource"
                        )
                    },
                )

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="pd_") as sock_dir:
        sock_path = Path(sock_dir) / "d.sock"
        server = _UnixHTTPServer(str(sock_path), Handler)
        state.docker_host = f"unix://{sock_path}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            server.server_close()


def _setup_credential_helper(tmp_path: Path) -> tuple[Path, Path, Path]:
    docker_cfg = tmp_path / "docker_config"
    gcloud_cfg = tmp_path / "gcloud_config"
    helper_bin = tmp_path / "helper_bin"
    for directory in (docker_cfg, gcloud_cfg, helper_bin):
        directory.mkdir()

    helper_path = helper_bin / "docker-credential-fakegcloud"
    helper_path.write_text(
        dedent(
            f"""\
            #!/bin/sh
            set -eu
            if [ "${{CLOUDSDK_CONFIG:-}}" != "{gcloud_cfg}" ]; then
              echo "CLOUDSDK_CONFIG missing or unexpected" >&2
              exit 1
            fi
            server="$(cat)"
            if [ "$server" != "localhost:5000" ]; then
              echo "unexpected server: $server" >&2
              exit 1
            fi
            printf '{{"Username":"{EXPECTED_USERNAME}","Secret":"{EXPECTED_SECRET}"}}\\n'
            """
        )
    )
    helper_path.chmod(0o755)

    (docker_cfg / "config.json").write_text(
        json.dumps({"credHelpers": {"localhost:5000": "fakegcloud"}})
    )
    return docker_cfg, gcloud_cfg, helper_bin


def test_pull_uses_client_session_env_under_pantsd_scrubbing(
    mock_docker_daemon: MockDockerDaemon, tmp_path: Path
) -> None:
    mock_docker_daemon.reset()
    docker_cfg, gcloud_cfg, helper_bin = _setup_credential_helper(tmp_path)

    client_env = {
        "PATH": f"{helper_bin}:/usr/bin:/bin",
        "DOCKER_CONFIG": str(docker_cfg),
        "CLOUDSDK_CONFIG": str(gcloud_cfg),
    }
    pinned_image = f"localhost:5000/my-proj/pinned-img@{IMAGE_ID}"

    with hermetic_environment_as(*_PRESERVED_ENV_VARS, DOCKER_HOST=mock_docker_daemon.docker_host):
        os.environ.pop("DOCKER_CONFIG", None)
        os.environ.pop("CLOUDSDK_CONFIG", None)

        rule_runner = RuleRunner(
            rules=[
                *environments_rules(),
                QueryRule(ProcessExecutionEnvironment, [EnvironmentName]),
            ],
            target_types=[DockerEnvironmentTarget],
            inherent_environment=None,
        )
        rule_runner.write_files(
            {
                "BUILD": dedent(
                    f"""\
                    docker_environment(
                        name="tagged",
                        image="localhost:5000/my-proj/session-img:latest",
                    )
                    docker_environment(
                        name="pinned",
                        image="{pinned_image}",
                    )
                    docker_environment(
                        name="bare_id",
                        image="{IMAGE_ID}",
                    )
                    """
                ),
            }
        )
        rule_runner.set_options(
            [
                '--environments-preview-names={"tagged": "//:tagged", "pinned": "//:pinned", "bare_id": "//:bare_id"}',
            ],
            env=client_env,
        )

        tagged_result = rule_runner.request(
            ProcessExecutionEnvironment, [EnvironmentName("tagged")]
        )
        pinned_result = rule_runner.request(
            ProcessExecutionEnvironment, [EnvironmentName("pinned")]
        )
        bare_result = rule_runner.request(ProcessExecutionEnvironment, [EnvironmentName("bare_id")])

    assert tagged_result.docker_image == IMAGE_ID
    assert pinned_result.docker_image == pinned_image
    assert bare_result.docker_image == IMAGE_ID
    assert [pull["from_image"] for pull in mock_docker_daemon.seen_pulls] == [
        "localhost:5000/my-proj/session-img:latest",
        pinned_image,
    ]
    for pull in mock_docker_daemon.seen_pulls:
        assert pull["decoded"] is not None
        assert pull["decoded"]["username"] == EXPECTED_USERNAME
        assert pull["decoded"]["password"] == EXPECTED_SECRET
