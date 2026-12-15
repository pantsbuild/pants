# Copyright 2026 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import hashlib
import shlex
import sys
import sysconfig
from dataclasses import dataclass
from textwrap import dedent  # noqa: PNT20

from pants.backend.python.subsystems.repos import PythonRepos
from pants.backend.python.subsystems.uv import DownloadedUv
from pants.backend.python.util_rules.interpreter_constraints import InterpreterConstraints
from pants.backend.python.util_rules.pex import PexRequest, VenvPexProcess, create_venv_pex
from pants.backend.python.util_rules.pex_environment import PythonExecutable
from pants.backend.python.util_rules.pex_requirements import (
    PexRequirements,
    generate_uv_index_config,
)
from pants.backend.python.util_rules.uv import UvEnvironment
from pants.core.util_rules.system_binaries import (
    BashBinary,
    MaybeFlockBinary,
    RealpathBinary,
    RmBinary,
)
from pants.engine.environment import EnvironmentName
from pants.engine.fs import CreateDigest, FileContent, MergeDigests
from pants.engine.intrinsics import create_digest, merge_digests
from pants.engine.pants_lock import pants_lock_bin
from pants.engine.process import Process, ProcessCacheScope, execute_process_or_raise
from pants.engine.rules import QueryRule, collect_rules, implicitly, rule
from pants.init.plugin_resolver import PluginsRequest, ResolvedPluginDistributions
from pants.option.bootstrap_options import PluginsResolverTool
from pants.option.global_options import GlobalOptions, ca_certs_path_to_file_content
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

_PRINT_SITE_PACKAGES = "import os, site; print(os.linesep.join(site.getsitepackages()))"


@dataclass(frozen=True)
class UvPluginsRequest:
    requirements: tuple[str, ...]
    constraints: tuple[str, ...]
    python: PythonExecutable
    # The fingerprint of `python` is only its version, which a free-threaded build, or one for
    # another libc or architecture, shares with an interpreter that cannot load its wheels.
    python_abi: str
    force: bool


_UV_PLUGINS_CACHE_NAME = "pants_plugins"
_UV_PLUGINS_CACHE_DIR = f".cache/{_UV_PLUGINS_CACHE_NAME}"


_UV_PLUGINS_CERTS_DIR = "certs"

# Named uniquely, so a reused PID can never pick the directory of a generation still in use.
_NEW_GENERATION = "import sys, tempfile; print(tempfile.mkdtemp('.venv', sys.argv[1]))"

# Swaps the link in one rename, so a reader sees the old venv or the new one and never neither.
# Readers load plugins from the generation the link named when they started, so the one being
# replaced is kept for any that are still running; older generations are deleted.
_PUBLISH_GENERATION = dedent(
    """\
    import os, shutil, sys
    generation, link = sys.argv[1:]
    previous = os.path.realpath(link) if os.path.lexists(link) else None
    os.symlink(generation, f"{generation}.link")
    os.replace(f"{generation}.link", link)
    cache_root, prefix = os.path.split(link)
    for name in os.listdir(cache_root):
        path = os.path.join(cache_root, name)
        if name.startswith(f"{prefix}.") and name.endswith(".venv") and path not in (generation, previous):
            shutil.rmtree(path, ignore_errors=True)
    """
)


def _venv_key(python_fingerprint: str, python_abi: str, input_fingerprint: str) -> str:
    # Everything that decides what lands in the venv, and nothing from the environment: an
    # inherited PATH differs between the machine that warmed this cache and the job reading it.
    entropy = hashlib.sha256()
    for part in (python_fingerprint, python_abi, input_fingerprint, "UV_NO_INSTALLER_METADATA"):
        entropy.update(part.encode())
        entropy.update(b"\0")
    return entropy.hexdigest()


def _uv_plugins_script(
    *,
    venv_key: str,
    uv_args: tuple[str, ...],
    python: str,
    realpath: str,
    rm: str,
    flock: str | None,
    pants_lock: str,
    force: bool,
    cert: str | None = None,
) -> str:
    uv = shlex.join(uv_args)
    flock = shlex.quote(flock or "/flock/not/found")
    pants_lock = shlex.quote(pants_lock)
    force_flag = "1" if force else ""
    cert_args = f" --cert {shlex.quote(cert)}" if cert else ""
    py = f"{shlex.quote(python)} -I"
    # Each build goes into a fresh generation under a lock and is published by swapping the link,
    # so a reader never sees a half-built venv, and a failed rebuild leaves the old one in place.
    # A venv whose base interpreter has since been deleted counts as missing and is rebuilt.
    return dedent(
        f"""\
        set -eu
        cache_root="$({shlex.quote(realpath)} {_UV_PLUGINS_CACHE_DIR})"
        [ -n "${{cache_root}}" ] || exit 1
        link="${{cache_root}}/{venv_key}"
        if [ -n "{force_flag}" ] || [ ! -L "${{link}}" ] || [ ! -x "${{link}}/bin/python" ]; then
            (
            if [ -x {flock} ]; then
                {flock} 200
            elif [ -x {pants_lock} ]; then
                {pants_lock} 200
            else
                echo "ERROR: No flock or pants_lock binary found to resolve plugins with uv." >&2
                exit 1
            fi
            if [ -n "{force_flag}" ] || [ ! -L "${{link}}" ] || [ ! -x "${{link}}/bin/python" ]; then
                generation="$({py} -c {shlex.quote(_NEW_GENERATION)} "${{link}}.")"
                if ! {{
                    {uv} venv --quiet --no-progress --python {shlex.quote(python)} "${{generation}}" &&
                    {uv} pip install --quiet --no-progress --python "${{generation}}/bin/python" \\
                        -r requirements.txt -c constraints.txt{cert_args}
                }}; then
                    {shlex.quote(rm)} -rf "${{generation}}"
                    exit 1
                fi
                {py} -c {shlex.quote(_PUBLISH_GENERATION)} "${{generation}}" "${{link}}"
            fi
            ) 200>"${{link}}.lock"
        fi
        generation="$({shlex.quote(realpath)} "${{link}}")"
        exec "${{generation}}/bin/python" -c {shlex.quote(_PRINT_SITE_PACKAGES)}
        """
    )


@rule
async def resolve_plugins_with_uv(
    request: UvPluginsRequest,
    downloaded_uv: DownloadedUv,
    uv_env: UvEnvironment,
    python_repos: PythonRepos,
    bash: BashBinary,
    realpath_binary: RealpathBinary,
    rm_binary: RmBinary,
    maybe_flock_binary: MaybeFlockBinary,
    global_options: GlobalOptions,
) -> ResolvedPluginDistributions:
    # Plugins have no `sources` pinning them to an index, so a named index must stay in the
    # search; its name is kept for uv's `UV_INDEX_<NAME>_USERNAME` credential lookup.
    index_config = "\n".join(
        generate_uv_index_config(
            python_repos.indexes, python_repos.find_links, "index", explicit_named=False
        )
    )
    config_digest = await create_digest(
        CreateDigest(
            (
                FileContent("uv.toml", index_config.encode()),
                FileContent("requirements.txt", "\n".join(request.requirements).encode()),
                FileContent("constraints.txt", "\n".join(request.constraints).encode()),
            )
        )
    )
    keyed_digest = await merge_digests(MergeDigests((downloaded_uv.digest, config_digest)))
    input_digest = keyed_digest
    cert: str | None = None
    if global_options.ca_certs_path:
        # Kept out of the venv key: which CA vouches for an index does not change what it serves.
        ca_certs = ca_certs_path_to_file_content(global_options.ca_certs_path)
        cert = f"{_UV_PLUGINS_CERTS_DIR}/{ca_certs.path}"
        cert_digest = await create_digest(CreateDigest((FileContent(cert, ca_certs.content),)))
        input_digest = await merge_digests(MergeDigests((keyed_digest, cert_digest)))

    script = _uv_plugins_script(
        venv_key=_venv_key(
            request.python.fingerprint, request.python_abi, keyed_digest.fingerprint
        ),
        uv_args=downloaded_uv.args(),
        python=request.python.path,
        realpath=realpath_binary.path,
        rm=rm_binary.path,
        flock=maybe_flock_binary.flock_binary.path if maybe_flock_binary.flock_binary else None,
        pants_lock=pants_lock_bin(),
        force=request.force,
        cert=cert,
    )

    result = await execute_process_or_raise(
        **implicitly(
            Process(
                argv=(bash.path, "-c", script),
                input_digest=input_digest,
                description=f"Resolving plugins with uv: {', '.join(request.requirements)}",
                env=FrozenDict(
                    {
                        **uv_env.env,
                        "UV_NO_INSTALLER_METADATA": "1",
                        "UV_PYTHON_DOWNLOADS": "never",
                    }
                ),
                append_only_caches={
                    **downloaded_uv.append_only_caches(),
                    _UV_PLUGINS_CACHE_NAME: _UV_PLUGINS_CACHE_DIR,
                },
                level=LogLevel.INFO,
                # The result is a path into the named caches, which the process cache cannot
                # vouch for across restarts; the venv path itself is the durable cache.
                cache_scope=(
                    ProcessCacheScope.PER_SESSION
                    if request.force
                    else ProcessCacheScope.PER_RESTART_SUCCESSFUL
                ),
            )
        )
    )
    return ResolvedPluginDistributions(result.stdout.decode().strip().split("\n"))


@rule
async def resolve_plugins(
    request: PluginsRequest,
    global_options: GlobalOptions,
) -> ResolvedPluginDistributions:
    """This rule resolves plugins using a VenvPex, and exposes the absolute paths of their dists.

    NB: This relies on the fact that PEX constructs venvs in a stable location (within the
    `named_caches` directory), but consequently needs to disable the process cache: see the
    ProcessCacheScope reference in the body.
    """
    req_strings = sorted(global_options.plugins + request.requirements)

    requirements = PexRequirements(
        req_strings_or_addrs=req_strings,
        constraints_strings=request.constraints,
        description_of_origin="configured Pants plugins",
    )
    if not requirements:
        return ResolvedPluginDistributions()

    python: PythonExecutable | None = None
    if not request.interpreter_constraints:
        python = PythonExecutable.fingerprinted(
            sys.executable, ".".join(map(str, sys.version_info[:3])).encode("utf8")
        )
        if global_options.plugins_resolver == PluginsResolverTool.uv:
            return await resolve_plugins_with_uv(
                UvPluginsRequest(
                    requirements=tuple(req_strings),
                    constraints=request.constraints,
                    python=python,
                    python_abi=sysconfig.get_config_var("EXT_SUFFIX") or "",
                    force=global_options.plugins_force_resolve,
                ),
                **implicitly(),
            )

    plugins_pex = await create_venv_pex(
        **implicitly(
            PexRequest(
                output_filename="pants_plugins.pex",
                internal_only=True,
                python=python,
                requirements=requirements,
                interpreter_constraints=request.interpreter_constraints or InterpreterConstraints(),
                additional_args=("--preserve-pip-download-log", "pex-pip-download.log"),
                description=f"Resolving plugins: {', '.join(req_strings)}",
            )
        )
    )

    # NB: We run this Process per-restart because it (intentionally) leaks named cache
    # paths in a way that invalidates the Process-cache. See the method doc.
    cache_scope = (
        ProcessCacheScope.PER_SESSION
        if global_options.plugins_force_resolve
        else ProcessCacheScope.PER_RESTART_SUCCESSFUL
    )

    plugins_process_result = await execute_process_or_raise(
        **implicitly(
            VenvPexProcess(
                plugins_pex,
                argv=("-c", _PRINT_SITE_PACKAGES),
                description="Extracting plugin locations",
                level=LogLevel.DEBUG,
                cache_scope=cache_scope,
            )
        )
    )
    return ResolvedPluginDistributions(plugins_process_result.stdout.decode().strip().split("\n"))


def rules():
    return [
        QueryRule(ResolvedPluginDistributions, [PluginsRequest, EnvironmentName]),
        *collect_rules(),
    ]
