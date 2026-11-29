# Copyright 2023 Pants project contributors (see CONTRIBUTORS.md).
# Licensed under the Apache License, Version 2.0 (see LICENSE).

files(
    name="rust_sources",
    sources=[
        "Cargo.lock",
        "sharded_heed/LICENSES.txt",
        "build.rs",
        "VERSION",
        "**/Cargo.toml",
        "**/*.rs",
        "!**/*tests.rs",
        "**/*.proto",
        ".cargo/config.toml",
    ],
)

file(
    name="rust-toolchain",
    source="rust-toolchain",
)

_RELTYPE_FLAG = "" if env("MODE") == "debug" else "--release"

shell_command(
    name="engine-and-client",
    command=f"""
        PATH="${{PATH}}:{{chroot}}/3rdparty/tools/python3/python/bin";
        PATH="${{PATH}}:{{chroot}}/3rdparty/tools/protoc/protoc/bin";
        PATH="${{PATH}}:{{chroot}}/3rdparty/tools/rust/cargo/bin";

        cargo build {_RELTYPE_FLAG} --features=extension-module -p engine -p client
    """,
    execution_dependencies=[
        ":rust_sources",
        "3rdparty/tools/protoc:protoc",
        "3rdparty/tools/python3:python3",
        "3rdparty/tools/rust:cargo",
    ],
    tools=["bash", "cc", "ld", "as", "ar"],
    output_files=[
        f"target/debug/libengine.so",
        f"target/debug/libengine.dylib",
        f"target/debug/pants",
        f"target/release/libengine.so",
        f"target/release/libengine.dylib",
        f"target/release/pants",
    ],
    timeout=600,
)

files(
    name="all_rust_source_files",
    sources=["**/*.rs"],
)

# NB: This should be in `lint` when we implement `lint` in https://github.com/pantsbuild/pants/issues/17729
test_shell_command(
    name="checks-rust-banned-imports",
    command=f"""
        BAD_FILES=$(grep -r -l -E "^use std::sync::.*(Mutex|RwLock)" {build_file_dir()});
        if [ -n "$BAD_FILES" ]; then
            echo "The following files contained banned \\`std::sync\\` imports (\\`Mutex\\` and \\`RWLock\\`).";
            echo "(Hint: Use the \\`parking_lot::\\` equivalent)";
            echo "";
            echo "$BAD_FILES";
            exit 1;
        else
            exit 0;
        fi
    """,
    tools=["grep", "echo"],
    execution_dependencies=[":all_rust_source_files"],
    workdir="/",
)

files(
    name="rust_test_sources",
    sources=["**/*tests.rs"],
)

# Use the repository wrapper for its pinned Rust toolchain and bootstrap Python.
# Running in the checkout also lets the steps share Cargo's incremental build outputs.
run_shell_command(
    name="check-local-store",
    workdir="/",
    execution_dependencies=[":rust_sources", ":rust_test_sources", ":rust-toolchain"],
    command="""
        set -e
        ./cargo fmt --all --check
        ./cargo clippy --locked -p store -p cache -p sharded_lmdb -p sharded_heed --all-targets -- -D warnings
        ./cargo check --locked -p engine -p fs_util --features engine/extension-module
        ./cargo test --locked -p store -p cache -p sharded_lmdb -p sharded_heed
    """,
)
