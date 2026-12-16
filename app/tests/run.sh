#!/bin/bash
# Builds and runs the app's self-test: unit tests, then the API client end to end
# against the mock API (app/dev/mock_api.py) in a temporary ears home.
#   app/tests/run.sh            # unit + integration
#   app/tests/run.sh --unit     # unit tests only
set -euo pipefail

dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d -t ears-app-tests)"
mock_pid=""
cleanup() {
    [ -n "$mock_pid" ] && kill "$mock_pid" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT

swiftc -swift-version 6 -target arm64-apple-macos14.0 \
    "$dir"/Sources/Core/*.swift "$dir"/tests/main.swift -o "$work/selftest"

if [ "${1:-}" = "--unit" ]; then
    "$work/selftest"
    exit $?
fi

home="$work/home"
mkdir -p "$home"
python3 "$dir/dev/mock_api.py" --home "$home" --autostart --speed 4 --heartbeat 2 >"$work/mock.log" 2>&1 &
mock_pid=$!
EARS_TEST_HOME="$home" "$work/selftest" || { echo "--- mock log ---" >&2; cat "$work/mock.log" >&2; exit 1; }
