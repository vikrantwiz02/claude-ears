#!/bin/bash
# Runs ears.app against the mock API, end to end, without the plugin or a real recording.
#   app/dev/run.sh [--speed N]        (EARS_DEV_OPEN=settings,summary,preview,menu,stop opens windows at launch)
# Builds the app into a temporary folder, starts app/dev/mock_api.py with a scripted
# stand-up in a temporary ears home, and opens the app pointed at it. Ctrl-C stops both.
set -euo pipefail

dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d -t ears-app-dev)"
speed=1
[ "${1:-}" = "--speed" ] && speed="${2:-1}"
mock_pid=""
app_pid=""
cleanup() {
    [ -n "$app_pid" ] && kill "$app_pid" 2>/dev/null || true
    [ -n "$mock_pid" ] && kill "$mock_pid" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup EXIT INT TERM

"$dir/build.sh" "$work/ears.app"
python3 "$dir/dev/mock_api.py" --home "$work/home" --autostart --speed "$speed" &
mock_pid=$!
sleep 0.5
EARS_HOME="$work/home" EARS_NO_LAUNCH=1 EARS_NO_PERMISSION_PROMPTS=1 "$work/ears.app/Contents/MacOS/ears" &
app_pid=$!
wait "$app_pid"
