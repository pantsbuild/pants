# Copyright 2021 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

from dataclasses import dataclass

from pants.engine.fs import FileDigest
from pants.engine.process import ProcessCacheScope
from pants.jvm.resolve.coordinate import Coordinate, InvalidCoordinateString
from pants.option.option_types import BoolOption, DictOption, IntOption, StrListOption, StrOption
from pants.option.subsystem import Subsystem
from pants.util.memo import memoized_property
from pants.util.strutil import help_text, softwrap


@dataclass(frozen=True)
class NailgunServer:
    coordinate: Coordinate
    main_class: str
    file_digest: FileDigest

    @property
    def file_name(self) -> str:
        c = self.coordinate
        return f"{c.group}_{c.artifact}_{c.version}.jar"


class JvmSubsystem(Subsystem):
    options_scope = "jvm"
    help = help_text(
        """
        Options for general JVM functionality.

        JDK strings will be passed to Coursier's `--jvm` parameter, except that a legacy `1.`
        prefix on the version is dropped, so `temurin:1.11` is passed as `temurin:11`. If
        `[coursier].jvm_index` is set, the string is tried as written first.
        Run `cs java --available` to see a list of available JVM versions on your platform.

        If the string `'system'` is passed, Coursier's `--system-jvm` option will be used
        instead, but note that this can lead to inconsistent behavior since the JVM version
        will be whatever happens to be found first on the system's PATH.
        """
    )

    class EnvironmentAware:
        global_options = StrListOption(
            help=softwrap(
                """
                List of JVM options to pass to all JVM processes.

                Options set here will be used by any JVM processes required by Pants, with
                the exception of heap memory settings like `-Xmx`, which need to be set
                using `[GLOBAL].process_total_child_memory_usage` and `[GLOBAL].process_per_child_memory_usage`.
                """
            ),
            advanced=True,
        )

    tool_jdk = StrOption(
        default="temurin:11",
        help=softwrap(
            """
            The JDK to use when building and running Pants' internal JVM support code and other
            non-compiler tools. See `jvm` help for supported values.
            """
        ),
        advanced=True,
    )
    jdk = StrOption(
        default="temurin:11",
        help=softwrap(
            """
            The JDK to use.

            This string will be passed to Coursier's `--jvm` parameter, except that a legacy
            `1.` prefix on the version is dropped, so `temurin:1.11` is passed as `temurin:11`.
            If `[coursier].jvm_index` is set, the string is tried as written first.
            Run `cs java --available` to see a list of available JVM versions on your platform.

            If the string `'system'` is passed, Coursier's `--system-jvm` option will be used
            instead, but note that this can lead to inconsistent behavior since the JVM version
            will be whatever happens to be found first on the system's PATH.
            """
        ),
        advanced=True,
    )
    resolves = DictOption(
        default={"jvm-default": "3rdparty/jvm/default.lock"},
        # TODO: expand help message
        help="A dictionary mapping resolve names to the path of their lockfile.",
    )
    default_resolve = StrOption(
        default="jvm-default",
        help=softwrap(
            """
            The default value used for the `resolve` and `compatible_resolves` fields.

            The name must be defined as a resolve in `[jvm].resolves`.
            """
        ),
    )
    debug_args = StrListOption(
        help=softwrap(
            """
            Extra JVM arguments to use when running tests in debug mode.

            For example, if you want to attach a remote debugger, use something like
            `['-agentlib:jdwp=transport=dt_socket,server=y,suspend=y,address=5005']`.
            """
        ),
    )
    reproducible_jars = BoolOption(
        default=False,
        help=softwrap(
            """
            When enabled, JAR files produced by JVM tools will have timestamps stripped.

            Because some compilers do not support this step as a native operation, it can have a
            performance cost, and is not enabled by default.
            """
        ),
        advanced=True,
    )
    deploy_jar_exclude_files = StrListOption(
        default=[
            # Signature files.
            r"^META-INF/[^/]+\.SF$",
            r"^META-INF/[^/]+\.DSA$",
            r"^META-INF/[^/]+\.RSA$",
            # interferes with Class-Path: see man jar for i option.
            "META-INF/INDEX.LIST$",
            r"^module-info\.class$",
            r"^META-INF/versions/\d+/module-info\.class$",
        ],
        help=softwrap(
            """
            A list of patterns to exclude from all deploy jars.
            An individual deploy_jar target can also exclude other files, in addition to these,
            by setting its `exclude_files` field.
            """
        ),
    )

    # See https://github.com/pantsbuild/pants/issues/14937 for discussion of one way to improve
    # our behavior around cancellation with nailgun.
    nailgun_remote_cache_speculation_delay = IntOption(
        default=1000,
        help=softwrap(
            """
            The time in milliseconds to delay speculation of nailgun processes while reading
            from the remote cache.

            When speculating, a remote cache hit will cancel the local copy of a process. But
            because nailgun does not natively support cancellation, that requires killing a
            nailgun server, which will mean that future processes take longer to warm up.

            This setting allows for trading off waiting for potentially slow cache entries
            against potentially having to warm up a new nailgun server.
            """
        ),
        advanced=True,
    )

    intermediate_jars_remote_cache = BoolOption(
        default=False,
        help=softwrap(
            """
            If intermediate jars produced by compiling jvm targets should be remote cached.

            This is a trade off between forking short-lived processes for each compiled target
            and remote cache overhead.
            """
        ),
        advanced=True,
    )

    intermediate_jars_remote_cache_speculation_delay = IntOption(
        default=100,
        help=softwrap(
            """
            The time in milliseconds to delay speculation of creating intermediate jars while
            reading from the remote cache.

            Tuning this can allow for reducing the amount of short-lived processes forked for
            each compiled target when they are cached remotely.
            """
        ),
        advanced=True,
    )

    @property
    def intermediate_jar_cache_scope(self) -> ProcessCacheScope:
        return self.intermediate_jar_cache_scope_for(eligible=True)

    def intermediate_jar_cache_scope_for(self, *, eligible: bool) -> ProcessCacheScope:
        """Derives the correct cache scope based on global config and local eligibility."""
        if eligible and self.intermediate_jars_remote_cache:
            return ProcessCacheScope.SUCCESSFUL
        return ProcessCacheScope.LOCAL_SUCCESSFUL

    _nailgun_server = StrOption(
        default="com.martiansoftware:nailgun-server:0.9.1#com.martiansoftware.nailgun.NGServer",
        help=softwrap(
            """
            The Nailgun server artifact to run, as `group:artifact:version#main.class.Name`.

            The portion before `#` is a standard Maven coordinate; the portion after `#`
            is the fully-qualified main class used to start the server.
            """
        ),
        advanced=True,
    )

    nailgun_jar_digest = StrOption(
        default="4518faa6bf4bd26fccdc4d85e1625dc679381a08d56872d8ad12151dda9cef25:32927",
        help=softwrap(
            """
            The digest of the Nailgun server JAR, as `sha256:length_in_bytes`,
            used to verify the artifact fetched for `[jvm].nailgun_server`.
            """
        ),
        advanced=True,
    )

    nailgun_enable_agent = BoolOption(
        default=False,
        help="If enabled, start the Nailgun server with itself as a Java Agent.",
        advanced=True,
    )

    @memoized_property
    def nailgun_server(self) -> NailgunServer:
        raw = self._nailgun_server
        coord_str, sep, main_class = raw.partition("#")
        main_class = main_class.strip()
        if not sep or not main_class:
            raise ValueError(
                softwrap(
                    f"""
                    The `[jvm].nailgun_server` option value {raw!r} is missing the main class.
                    Expected the form `group:artifact:version#main.class.Name`.
                    """
                )
            )
        try:
            coordinate = Coordinate.from_coord_str(coord_str)
        except InvalidCoordinateString as e:
            raise ValueError(
                softwrap(
                    f"""
                    The `[jvm].nailgun_server` option value {raw!r} is invalid: {e}.
                    Expected the form `group:artifact:version#main.class.Name`.
                    """
                )
            ) from e

        digest = self.nailgun_jar_digest
        fingerprint, dsep, length = digest.partition(":")
        if not fingerprint or not dsep or not length.isdigit():
            raise ValueError(
                softwrap(
                    f"""
                    The `[jvm].nailgun_jar_digest` option value {digest!r} is invalid.
                    Expected the form `sha256:length_in_bytes`.
                    """
                )
            )

        return NailgunServer(
            coordinate=coordinate,
            main_class=main_class,
            file_digest=FileDigest(fingerprint=fingerprint, serialized_bytes_length=int(length)),
        )
