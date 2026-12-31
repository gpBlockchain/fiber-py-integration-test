#!/bin/sh
set -eu

if [ "$#" -ne 2 ]; then
    printf 'Usage: %s FIBER_SOURCE OUTPUT_DIRECTORY\n' "$0" >&2
    exit 2
fi

root=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
fiber_source=$(CDPATH= cd "$1" && pwd -P)
fixture="$root/test_cases/fiber/devnet/lsp"
output=$(CDPATH= cd "$2" && pwd)
target=${CARGO_TARGET_DIR:-$fiber_source/target}
project="$root/download/fiber/lsp-sdk-driver-build"

copy_if_changed() {
    if ! cmp -s "$1" "$2"; then
        cp "$1" "$2"
    fi
}

# Keep Cargo's workspace path and source mtimes stable across local test runs.
mkdir -p "$project"
if [ "$(readlink "$project/fiber" || true)" != "$fiber_source" ]; then
    ln -sfn "$fiber_source" "$project/fiber"
fi
if ! cmp -s "$fiber_source/Cargo.lock" "$project/fiber.Cargo.lock"; then
    cp "$fiber_source/Cargo.lock" "$project/Cargo.lock"
    cp "$fiber_source/Cargo.lock" "$project/fiber.Cargo.lock"
fi
copy_if_changed "$fixture/lsp_sdk_driver.Cargo.toml" "$project/Cargo.toml"
copy_if_changed "$fixture/_sdk_driver.rs" "$project/_sdk_driver.rs"

install -m 600 "$fiber_source/tests/nodes/biscuit-test-private-key" "$output/biscuit-private-key"
(
    umask 077
    awk '/^[[:space:]]*LSP_OPERATOR_TOKEN[[:space:]]*:/ {
        sub(/^[^:]*:[[:space:]]*/, "")
        found = 1
        print
        exit
    } END { if (!found) exit 1 }' "$fiber_source/tests/bruno/environments/test.bru" > "$output/lsp-operator-token"
)

# Use the Fiber checkout's Rust toolchain and Cargo configuration.
cd "$fiber_source"
cargo build --release --manifest-path "$project/Cargo.toml" --target-dir "$target"
cp "$target/release/lsp-sdk-driver" "$output/lsp-sdk-driver"
