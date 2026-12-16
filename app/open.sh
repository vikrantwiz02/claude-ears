#!/bin/bash
# Opens ears.app, building it first when it is missing or older than this plugin.
#   app/open.sh             # ~/Applications/ears.app (EARS_APP overrides the path)
#   app/open.sh --rebuild   # build again even if it is current
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
app="${EARS_APP:-$HOME/Applications/ears.app}"
version="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$root/.claude-plugin/plugin.json" | head -1)"
built="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Contents/Info.plist" 2>/dev/null || true)"

if [ "${1:-}" = "--rebuild" ] || [ "$built" != "$version" ] || [ ! -x "$app/Contents/MacOS/ears" ]; then
    # /usr/bin/swiftc exists even without the tools (it is a stub), so ask for the real one.
    if ! xcode-select -p >/dev/null 2>&1 || ! xcrun --find swiftc >/dev/null 2>&1; then
        echo "ears.app needs the Xcode Command Line Tools to build. Install them with: xcode-select --install" >&2
        exit 1
    fi
    echo "Building ears.app $version (takes about a minute)..."
    # A running older copy would keep the old code: quit it first.
    pkill -f "$app/Contents/MacOS/ears" 2>/dev/null && sleep 0.5 || true
    "$root/app/build.sh" "$app"
fi

if pgrep -f "$app/Contents/MacOS/ears" >/dev/null 2>&1; then
    echo "ears is already running: click ears in the menu bar, or press ⌥⌘E to show the panel."
    exit 0
fi
open --env "EARS_PLUGIN_ROOT=$root" "$app"
echo "ears is open: the panel floats over your meeting and ears in the menu bar has the controls."
echo "Suggested answers still come from the meeting window (see \"Live answers\" in the README)."
