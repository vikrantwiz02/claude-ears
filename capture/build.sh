#!/bin/bash
# Builds ears-capture with plain swiftc (needs the Xcode Command Line Tools).
#   capture/build.sh <out>
# Prints the swiftc log and exits non-zero when the build fails.
set -euo pipefail

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
    echo "usage: $0 <output path>" >&2
    exit 2
fi

out="$1"
dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$(dirname "$out")"

log="$(mktemp -t ears-capture-build)"
trap 'rm -f "$log"' EXIT

# Swift 6 language mode (strict concurrency checking).
if ! swiftc -O -swift-version 6 -target arm64-apple-macos14.0 \
    "$dir"/*.swift -o "$out" >"$log" 2>&1; then
    echo "ears-capture build failed:" >&2
    cat "$log" >&2
    exit 1
fi
