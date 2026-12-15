# Copyright 2021 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

from __future__ import annotations

import dataclasses
import hashlib
import io
import zipfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from textwrap import dedent

import pytest

from pants.backend.java.compile.javac import rules as javac_rules
from pants.backend.java.dependency_inference.rules import rules as java_dep_inf_rules
from pants.backend.java.target_types import JavaSourcesGeneratorTarget
from pants.backend.java.target_types import rules as target_types_rules
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.core.goals.run import RunRequest
from pants.core.util_rules.system_binaries import BashBinary, UnzipBinary
from pants.engine.fs import Digest, DigestContents, FileDigest, MergeDigests, Snapshot
from pants.engine.process import Process, ProcessResult
from pants.engine.target import InvalidFieldException, InvalidTargetException
from pants.jvm import jdk_rules
from pants.jvm.classpath import rules as classpath_rules
from pants.jvm.jar_tool import jar_tool
from pants.jvm.jdk_rules import InternalJdk, JvmProcess
from pants.jvm.package.deploy_jar import DeployJarFieldSet
from pants.jvm.package.deploy_jar import rules as deploy_jar_rules
from pants.jvm.resolve import jvm_tool
from pants.jvm.resolve.common import ArtifactRequirement
from pants.jvm.resolve.coordinate import Coordinate, Coordinates
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry, CoursierResolvedLockfile
from pants.jvm.resolve.coursier_test_util import EMPTY_JVM_LOCKFILE
from pants.jvm.resolve.lockfile_metadata import JVMLockfileMetadata
from pants.jvm.run_deploy_jar import rules as run_deploy_jar_rules
from pants.jvm.shading.rules import rules as shading_rules
from pants.jvm.strip_jar import strip_jar
from pants.jvm.target_types import (
    JVM_SHADING_RULE_TYPES,
    DeployJarDuplicateRule,
    DeployJarIncludeFirstPartyField,
    DeployJarIncludeThirdPartyField,
    DeployJarTarget,
    JvmArtifactJarSourceField,
    JvmArtifactTarget,
)
from pants.jvm.testutil import maybe_skip_jdk_test
from pants.jvm.util_rules import rules as util_rules
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, QueryRule, RuleRunner, engine_error
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _rule_runner()


def _rule_runner(max_workunit_verbosity: LogLevel = LogLevel.DEBUG) -> RuleRunner:
    rule_runner = RuleRunner(
        rules=[
            *classpath_rules(),
            *jvm_tool.rules(),
            *strip_jar.rules(),
            *jar_tool.rules(),
            *deploy_jar_rules(),
            *run_deploy_jar_rules(),
            *javac_rules(),
            *jdk_rules.rules(),
            *java_dep_inf_rules(),
            *target_types_rules(),
            *util_rules(),
            *shading_rules(),
            QueryRule(BashBinary, ()),
            QueryRule(UnzipBinary, ()),
            QueryRule(InternalJdk, ()),
            QueryRule(BuiltPackage, (DeployJarFieldSet,)),
            QueryRule(RunRequest, (DeployJarFieldSet,)),
            QueryRule(ProcessResult, (JvmProcess,)),
            QueryRule(ProcessResult, (Process,)),
        ],
        target_types=[
            JavaSourcesGeneratorTarget,
            JvmArtifactTarget,
            DeployJarTarget,
        ],
        objects={
            DeployJarDuplicateRule.alias: DeployJarDuplicateRule,
            **{rule.alias: rule for rule in JVM_SHADING_RULE_TYPES},
        },
        max_workunit_verbosity=max_workunit_verbosity,
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


JAVA_LIB_SOURCE = dedent(
    """
    package org.pantsbuild.example.lib;

    public class ExampleLib {
        public static String hello() {
            return "Hello, World!";
        }
    }
    """
)


JAVA_JSON_MANGLING_LIB_SOURCE = dedent(
    """
    package org.pantsbuild.example.lib;

    import com.fasterxml.jackson.databind.ObjectMapper;

    public class ExampleLib {

        private String template = "{\\"contents\\": \\"Hello, World!\\"}";

        public String getGreeting() {
            ObjectMapper mapper = new ObjectMapper();
            try {
                SerializedThing thing = mapper.readValue(template, SerializedThing.class);
                return thing.contents;
            } catch (Exception e) {
                throw new RuntimeException(e);
            }
        }

        public static String hello() {
            return new ExampleLib().getGreeting();
        }
    }

    class SerializedThing {
        public String contents;
    }
    """
)


JAVA_MAIN_SOURCE = dedent(
    """
    package org.pantsbuild.example;

    import org.pantsbuild.example.lib.ExampleLib;

    public class Example {
        public static void main(String[] args) {
            System.out.println(ExampleLib.hello());
        }
    }
    """
)

JAVA_MAIN_SOURCE_NO_DEPS = dedent(
    """
    package org.pantsbuild.example;

    public class Example {
        public static void main(String[] args) {
            System.out.println("Hello, World!");
        }
    }
    """
)


COURSIER_LOCKFILE_SOURCE = dedent(
    """\
    # This lockfile was autogenerated by Pants. To regenerate, run:
    #
    #    ./pants generate-lockfiles
    #
    # --- BEGIN PANTS LOCKFILE METADATA: DO NOT EDIT OR REMOVE ---
    # {
    #   "version": 1,
    #   "generated_with_requirements": ["com.fasterxml.jackson.core:jackson-databind:2.12.5,url=not_provided,jar=not_provided"]
    # }
    # --- END PANTS LOCKFILE METADATA ---

    [[entries]]

    directDependencies = []
    dependencies = []
    file_name = "jackson-annotations-2.12.5.jar"

    [entries.coord]
    group = "com.fasterxml.jackson.core"
    artifact = "jackson-annotations"
    version = "2.12.5"
    packaging = "jar"

    [entries.file_digest]
    fingerprint = "517926d9fe04cadd55120790d0b5355e4f656ffe2969e4d480a0e7f95a983e9e"
    serialized_bytes_length = 75704

    [[entries]]

    directDependencies = []
    dependencies = []
    file_name = "jackson-core-2.12.5.jar"

    [entries.coord]
    group = "com.fasterxml.jackson.core"
    artifact = "jackson-core"
    version = "2.12.5"
    packaging = "jar"

    [entries.file_digest]
    fingerprint = "0c9860b8fb6f24f59e083e0b92a17c515c45312951fc272d093e4709faed6356"
    serialized_bytes_length = 365536

    [[entries]]

    file_name = "jackson-databind-2.12.5.jar"

    [entries.coord]
    group = "com.fasterxml.jackson.core"
    artifact = "jackson-databind"
    version = "2.12.5"
    packaging = "jar"

    [[entries.directDependencies]]
    group = "com.fasterxml.jackson.core"
    artifact = "jackson-annotations"
    version = "2.12.5"
    packaging = "jar"

    [[entries.directDependencies]]
    group = "com.fasterxml.jackson.core"
    artifact = "jackson-core"
    version = "2.12.5"
    packaging = "jar"

    [[entries.dependencies]]
    group = "com.fasterxml.jackson.core"
    artifact = "jackson-core"
    version = "2.12.5"
    packaging = "jar"

    [[entries.dependencies]]
    group = "com.fasterxml.jackson.core"
    artifact = "jackson-annotations"
    version = "2.12.5"
    packaging = "jar"

    [entries.file_digest]
    fingerprint = "d49cdfd82443fa5869d75fe53680012cef2dd74621b69d37da69087c40f1575a"
    serialized_bytes_length = 1515991
"""
)


@maybe_skip_jdk_test
def test_deploy_jar_no_deps(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                    deploy_jar(
                        name="example_app_deploy_jar",
                        main="org.pantsbuild.example.Example",
                        output_path="dave.jar",
                        dependencies=[
                            ":example",
                        ],
                    )

                    java_sources(
                        name="example",
                    )
                """
            ),
            "3rdparty/jvm/default.lock": CoursierResolvedLockfile(()).to_serialized().decode(),
            "Example.java": JAVA_MAIN_SOURCE_NO_DEPS,
        }
    )

    _deploy_jar_test(rule_runner, "example_app_deploy_jar")


@maybe_skip_jdk_test
def test_deploy_jar_local_deps(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                    deploy_jar(
                        name="example_app_deploy_jar",
                        main="org.pantsbuild.example.Example",
                        output_path="dave.jar",
                        dependencies=[
                            ":example",
                        ],
                    )

                    java_sources(
                        name="example",
                        sources=["**/*.java", ],
                    )
                """
            ),
            "3rdparty/jvm/default.lock": CoursierResolvedLockfile(()).to_serialized().decode(),
            "Example.java": JAVA_MAIN_SOURCE,
            "lib/ExampleLib.java": JAVA_LIB_SOURCE,
        }
    )

    _deploy_jar_test(rule_runner, "example_app_deploy_jar")


@maybe_skip_jdk_test
def test_deploy_jar_coursier_deps(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                    deploy_jar(
                        name="example_app_deploy_jar",
                        main="org.pantsbuild.example.Example",
                        output_path="dave.jar",
                        dependencies=[
                            ":example",
                        ],
                    )

                    java_sources(
                        name="example",
                        sources=["**/*.java", ],
                        dependencies=[
                            ":com.fasterxml.jackson.core_jackson-databind",
                        ],
                    )

                    jvm_artifact(
                        name = "com.fasterxml.jackson.core_jackson-databind",
                        group = "com.fasterxml.jackson.core",
                        artifact = "jackson-databind",
                        version = "2.12.5",
                    )
                """
            ),
            "3rdparty/jvm/default.lock": COURSIER_LOCKFILE_SOURCE,
            "Example.java": JAVA_MAIN_SOURCE,
            "lib/ExampleLib.java": JAVA_JSON_MANGLING_LIB_SOURCE,
        }
    )

    _deploy_jar_test(rule_runner, "example_app_deploy_jar")


@maybe_skip_jdk_test
def test_deploy_jar_coursier_deps_duplicate_policy(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                    deploy_jar(
                        name="example_app_deploy_jar",
                        main="org.pantsbuild.example.Example",
                        output_path="dave.jar",
                        dependencies=[
                            ":example",
                        ],
                        duplicate_policy=[
                            duplicate_rule(pattern="^org/pantsbuild/example/lib", action="replace")
                        ]
                    )

                    java_sources(
                        name="example",
                        sources=["**/*.java", ],
                        dependencies=[
                            ":com.fasterxml.jackson.core_jackson-databind",
                        ],
                    )

                    jvm_artifact(
                        name = "com.fasterxml.jackson.core_jackson-databind",
                        group = "com.fasterxml.jackson.core",
                        artifact = "jackson-databind",
                        version = "2.12.5",
                    )
                """
            ),
            "3rdparty/jvm/default.lock": COURSIER_LOCKFILE_SOURCE,
            "Example.java": JAVA_MAIN_SOURCE,
            "lib/ExampleLib.java": JAVA_JSON_MANGLING_LIB_SOURCE,
        }
    )

    _deploy_jar_test(rule_runner, "example_app_deploy_jar")


@maybe_skip_jdk_test
def test_deploy_jar_shaded(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                    deploy_jar(
                        name="example_app_deploy_jar",
                        main="org.pantsbuild.example.Example",
                        output_path="dave.jar",
                        dependencies=[
                            ":example",
                        ],
                        shading_rules=[
                            shading_rename(
                                pattern="com.fasterxml.jackson.core.**",
                                replacement="jackson.core.@1",
                            )
                        ]
                    )

                    java_sources(
                        name="example",
                        sources=["**/*.java", ],
                        dependencies=[
                            ":com.fasterxml.jackson.core_jackson-databind",
                        ],
                    )

                    jvm_artifact(
                        name = "com.fasterxml.jackson.core_jackson-databind",
                        group = "com.fasterxml.jackson.core",
                        artifact = "jackson-databind",
                        version = "2.12.5",
                    )
                """
            ),
            "3rdparty/jvm/default.lock": COURSIER_LOCKFILE_SOURCE,
            "Example.java": JAVA_MAIN_SOURCE,
            "lib/ExampleLib.java": JAVA_JSON_MANGLING_LIB_SOURCE,
        }
    )

    _deploy_jar_test(rule_runner, "example_app_deploy_jar")


@maybe_skip_jdk_test
def test_deploy_jar_shaded_in_subdir(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "subdir/BUILD": dedent(
                """\
                    deploy_jar(
                        name="example_app_deploy_jar",
                        main="org.pantsbuild.example.Example",
                        output_path="subdir/dave.jar",
                        dependencies=[
                            ":example",
                        ],
                        shading_rules=[
                            shading_rename(
                                pattern="com.fasterxml.jackson.core.**",
                                replacement="jackson.core.@1",
                            )
                        ]
                    )

                    java_sources(
                        name="example",
                        sources=["**/*.java", ],
                        dependencies=[
                            ":com.fasterxml.jackson.core_jackson-databind",
                        ],
                    )

                    jvm_artifact(
                        name = "com.fasterxml.jackson.core_jackson-databind",
                        group = "com.fasterxml.jackson.core",
                        artifact = "jackson-databind",
                        version = "2.12.5",
                    )
                """
            ),
            "3rdparty/jvm/default.lock": COURSIER_LOCKFILE_SOURCE,
            "subdir/Example.java": JAVA_MAIN_SOURCE,
            "subdir/lib/ExampleLib.java": JAVA_JSON_MANGLING_LIB_SOURCE,
        }
    )

    _deploy_jar_test(rule_runner, "example_app_deploy_jar", path="subdir")


@maybe_skip_jdk_test
def test_deploy_jar_reproducible(rule_runner: RuleRunner) -> None:
    rule_runner.set_options(args=["--jvm-reproducible-jars"], env_inherit=PYTHON_BOOTSTRAP_ENV)
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                    deploy_jar(
                        name="example_app_deploy_jar",
                        main="org.pantsbuild.example.Example",
                        output_path="dave.jar",
                        dependencies=[
                            ":example",
                        ],
                    )

                    java_sources(
                        name="example",
                    )
                """
            ),
            "3rdparty/jvm/default.lock": EMPTY_JVM_LOCKFILE,
            "Example.java": JAVA_MAIN_SOURCE_NO_DEPS,
        }
    )

    tgt = rule_runner.get_target(Address("", target_name="example_app_deploy_jar"))
    fat_jar = rule_runner.request(
        BuiltPackage,
        [DeployJarFieldSet.create(tgt)],
    )

    bash = rule_runner.request(BashBinary, [])
    unzip = rule_runner.request(UnzipBinary, [])

    process_result = rule_runner.request(
        ProcessResult,
        [
            Process(
                argv=[
                    bash.path,
                    "-c",
                    f"{unzip.path} -qq {fat_jar.artifacts[0].relpath} && /bin/date -Idate -r META-INF/MANIFEST.MF && /bin/date -Idate -r org/pantsbuild/example/Example.class",
                ],
                input_digest=fat_jar.digest,
                description="Unzip jar and get date of classfile",
                level=LogLevel.TRACE,
            )
        ],
    )

    assert process_result.stdout.decode() == "2000-01-01\n2000-01-01\n"


def _jar_bytes(entries: Mapping[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as jar:
        for path, content in entries.items():
            jar.writestr(path, content)
    return buffer.getvalue()


def _local_artifacts_lockfile(
    jars: Mapping[str, bytes], dependencies: Mapping[str, Sequence[str]] = FrozenDict()
) -> str:
    coords = {
        name: Coordinate(group="org.pantsbuild.example", artifact=name, version="1.0")
        for name in jars
    }
    entries = []
    requirements = []
    for name, jar in jars.items():
        coord = coords[name]
        deps = Coordinates(coords[dep] for dep in dependencies.get(name, ()))
        entries.append(
            CoursierLockfileEntry(
                coord=coord,
                file_name=f"{coord.group}_{coord.artifact}_{coord.version}.jar",
                direct_dependencies=deps,
                dependencies=deps,
                file_digest=FileDigest(hashlib.sha256(jar).hexdigest(), len(jar)),
                pants_address=f"//:{name}",
            )
        )
        requirements.append(
            ArtifactRequirement(
                coord,
                jar=JvmArtifactJarSourceField(f"{name}.jar", Address("", target_name=name)),
            )
        )
    metadata = JVMLockfileMetadata.new(requirements)
    return metadata.add_header_to_lockfile(
        CoursierResolvedLockfile(tuple(entries)).to_serialized(),
        regenerate_command="N/A",
        delimeter="#",
    ).decode()


def _jar_names(rule_runner: RuleRunner, digest: Digest, relpath: str) -> list[str]:
    contents = {fc.path: fc.content for fc in rule_runner.request(DigestContents, [digest])}
    with zipfile.ZipFile(io.BytesIO(contents[relpath])) as jar:
        return jar.namelist()


@maybe_skip_jdk_test
def test_deploy_jar_module_descriptors(rule_runner: RuleRunner) -> None:
    modular_jar = _jar_bytes(
        {
            "module-info.class": "",
            "META-INF/versions/9/module-info.class": "",
            "org/pantsbuild/modular/modular.txt": "modular",
        }
    )
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                deploy_jar(
                    name="example_app_deploy_jar",
                    main="org.pantsbuild.example.Example",
                    output_path="dave.jar",
                    dependencies=[":modular"],
                )

                jvm_artifact(
                    name="modular",
                    group="org.pantsbuild.example",
                    artifact="modular",
                    version="1.0",
                    jar="modular.jar",
                )
                """
            ),
            "modular.jar": modular_jar,
            "3rdparty/jvm/default.lock": _local_artifacts_lockfile({"modular": modular_jar}),
        }
    )

    tgt = rule_runner.get_target(Address("", target_name="example_app_deploy_jar"))
    fat_jar = rule_runner.request(BuiltPackage, [DeployJarFieldSet.create(tgt)])
    names = _jar_names(rule_runner, fat_jar.digest, "dave.jar")
    assert "org/pantsbuild/modular/modular.txt" in names
    assert "module-info.class" not in names
    assert "META-INF/versions/9/module-info.class" not in names


def _run_jar(rule_runner: RuleRunner, digest: Digest) -> str:
    jdk = rule_runner.request(InternalJdk, [])
    result = rule_runner.request(
        ProcessResult,
        [
            JvmProcess(
                jdk=jdk,
                argv=("-jar", "dave.jar"),
                classpath_entries=[],
                description="Run the deploy jar",
                input_digest=digest,
                use_nailgun=False,
            )
        ],
    )
    return result.stdout.decode().strip()


GREETING_MAIN_SOURCE = dedent(
    """
    package org.pantsbuild.example;

    import java.io.InputStream;
    import java.nio.charset.StandardCharsets;

    public class Example {
        public static void main(String[] args) throws Exception {
            try (InputStream in = Example.class.getResourceAsStream("/greeting.txt")) {
                System.out.println(new String(in.readAllBytes(), StandardCharsets.UTF_8));
            }
        }
    }
    """
)


@maybe_skip_jdk_test
def test_deploy_jar_multi_release(rule_runner: RuleRunner) -> None:
    greeting_jar = _jar_bytes(
        {"greeting.txt": "base", "META-INF/versions/9/greeting.txt": "versioned"}
    )
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                deploy_jar(
                    name="example_app_deploy_jar",
                    main="org.pantsbuild.example.Example",
                    output_path="dave.jar",
                    dependencies=[":example"],
                    multi_release=True,
                )

                java_sources(
                    name="example",
                    dependencies=[":greeting"],
                )

                jvm_artifact(
                    name="greeting",
                    group="org.pantsbuild.example",
                    artifact="greeting",
                    version="1.0",
                    jar="greeting.jar",
                )
                """
            ),
            "Example.java": GREETING_MAIN_SOURCE,
            "greeting.jar": greeting_jar,
            "3rdparty/jvm/default.lock": _local_artifacts_lockfile({"greeting": greeting_jar}),
        }
    )

    tgt = rule_runner.get_target(Address("", target_name="example_app_deploy_jar"))
    fat_jar = rule_runner.request(BuiltPackage, [DeployJarFieldSet.create(tgt)])
    assert _run_jar(rule_runner, fat_jar.digest) == "versioned"


def _deploy_jar_test(
    rule_runner: RuleRunner,
    target_name: str,
    args: Iterable[str] | None = None,
    path: str = "",
) -> None:
    rule_runner.set_options(args=(args or ()), env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(path, target_name=target_name))
    jdk = rule_runner.request(InternalJdk, [])
    fat_jar = rule_runner.request(
        BuiltPackage,
        [DeployJarFieldSet.create(tgt)],
    )

    digest_files = rule_runner.request(Snapshot, [fat_jar.digest]).files
    assert len(digest_files) == 1
    process_result = rule_runner.request(
        ProcessResult,
        [
            JvmProcess(
                jdk=jdk,
                argv=("-jar", digest_files[0]),
                classpath_entries=[],
                description="Run that test jar",
                input_digest=fat_jar.digest,
                use_nailgun=False,
            )
        ],
    )

    assert process_result.stdout.decode("utf-8").strip() == "Hello, World!"


def _split_example_files() -> dict[str, str | bytes]:
    greeting_jar = _jar_bytes({"greeting.txt": "Hello"})
    farewell_jar = _jar_bytes({"farewell.txt": "World"})
    return {
        "BUILD": dedent(
            """\
            deploy_jar(
                name="app",
                main="org.pantsbuild.example.Example",
                output_path="dave.jar",
                dependencies=[":example"],
                include_third_party=False,
                manifest_class_path=["lib/dave deps.jar"],
            )

            deploy_jar(
                name="app-deps",
                output_path="lib/dave deps.jar",
                dependencies=[":example"],
                include_first_party=False,
            )

            java_sources(
                name="example",
                dependencies=[":greeting"],
            )

            jvm_artifact(
                name="greeting",
                group="org.pantsbuild.example",
                artifact="greeting",
                version="1.0",
                jar="greeting.jar",
            )

            jvm_artifact(
                name="farewell",
                group="org.pantsbuild.example",
                artifact="farewell",
                version="1.0",
                jar="farewell.jar",
            )
            """
        ),
        "greeting.jar": greeting_jar,
        "farewell.jar": farewell_jar,
        "3rdparty/jvm/default.lock": _local_artifacts_lockfile(
            {"greeting": greeting_jar, "farewell": farewell_jar},
            {"greeting": ["farewell"]},
        ),
        "Example.java": GREETING_MAIN_SOURCE,
    }


def _deploy_jar_field_set(rule_runner: RuleRunner, name: str) -> DeployJarFieldSet:
    return DeployJarFieldSet.create(rule_runner.get_target(Address("", target_name=name)))


@maybe_skip_jdk_test
def test_deploy_jar_first_and_third_party_jars(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(_split_example_files())

    first_party, third_party = (
        rule_runner.request(BuiltPackage, [_deploy_jar_field_set(rule_runner, name)])
        for name in ("app", "app-deps")
    )
    assert sorted(_jar_names(rule_runner, first_party.digest, "dave.jar")) == [
        "META-INF/",
        "META-INF/MANIFEST.MF",
        "org/",
        "org/pantsbuild/",
        "org/pantsbuild/example/",
        "org/pantsbuild/example/Example.class",
    ]
    assert sorted(_jar_names(rule_runner, third_party.digest, "lib/dave deps.jar")) == [
        "META-INF/",
        "META-INF/MANIFEST.MF",
        "farewell.txt",
        "greeting.txt",
    ]

    both_jars = rule_runner.request(
        Digest, [MergeDigests([first_party.digest, third_party.digest])]
    )
    assert _run_jar(rule_runner, both_jars) == "Hello"


def test_run_deploy_jar_without_main(rule_runner: RuleRunner) -> None:
    rule_runner.write_files({"BUILD": 'deploy_jar(name="app", include_first_party=False)\n'})
    with engine_error(InvalidFieldException, contains="has no `main`"):
        rule_runner.request(RunRequest, [_deploy_jar_field_set(rule_runner, "app")])


@pytest.mark.parametrize(
    "fields, error",
    [
        ("include_first_party=False, include_third_party=False", "so the jar would be empty"),
        ("", "must set `main` unless `include_first_party=False`"),
    ],
)
def test_deploy_jar_field_validation(rule_runner: RuleRunner, fields: str, error: str) -> None:
    rule_runner.write_files({"BUILD": f'deploy_jar(name="app", {fields})\n'})
    with engine_error(InvalidTargetException, contains=error):
        rule_runner.get_target(Address("", target_name="app"))


@maybe_skip_jdk_test
def test_deploy_jar_split_shares_the_classpath_work() -> None:
    rule_runner = _rule_runner(max_workunit_verbosity=LogLevel.TRACE)
    rule_runner.write_files(_split_example_files())
    first_party = _deploy_jar_field_set(rule_runner, "app")
    third_party = dataclasses.replace(
        first_party,
        include_first_party=DeployJarIncludeFirstPartyField(False, first_party.address),
        include_third_party=DeployJarIncludeThirdPartyField(True, first_party.address),
    )

    rule_runner.scheduler.enable_streaming_workunits()
    rule_runner.request(BuiltPackage, [first_party])
    rule_runner.request(BuiltPackage, [third_party])
    workunits = rule_runner.scheduler.poll_workunits(LogLevel.TRACE)["completed"]
    runs = Counter(workunit["name"] for workunit in workunits)

    classpath = "pants.jvm.classpath.classpath"
    walk = "pants.engine.internals.graph.transitive_dependency_mapping"
    assert {name: runs[name] for name in (classpath, walk)} == {classpath: 1, walk: 1}
