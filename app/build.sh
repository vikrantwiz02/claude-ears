#!/bin/bash
# Builds ears.app (the meeting panel and menu-bar item) with plain swiftc and the
# installed Xcode or Command Line Tools, then ad-hoc signs it. No signing identity,
# Xcode project or network access needed.
#   app/build.sh                 # -> ~/Applications/ears.app
#   app/build.sh <path>.app      # -> that path
# Prints the swiftc log and exits non-zero when the build fails.
set -euo pipefail

dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$dir/.." && pwd)"
out="${1:-$HOME/Applications/ears.app}"
case "$out" in
    *.app) ;;
    *) echo "usage: $0 [<output path ending in .app>]" >&2; exit 2 ;;
esac

version="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$root/.claude-plugin/plugin.json" | head -1)"
[ -n "$version" ] || { echo "cannot read the plugin version" >&2; exit 1; }

work="$(mktemp -d -t ears-app-build)"
trap 'rm -rf "$work"' EXIT
log="$work/build.log"

# Swift 6 language mode (strict concurrency checking), Apple Silicon, macOS 14+.
if ! swiftc -O -swift-version 6 -target arm64-apple-macos14.0 -parse-as-library \
    -module-name ears \
    "$dir"/Sources/Core/*.swift "$dir"/Sources/App/*.swift \
    -o "$work/ears" >"$log" 2>&1; then
    echo "ears.app build failed:" >&2
    cat "$log" >&2
    exit 1
fi

app="$work/ears.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
mv "$work/ears" "$app/Contents/MacOS/ears"
cat >"$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>ears</string>
    <key>CFBundleDisplayName</key><string>ears</string>
    <key>CFBundleIdentifier</key><string>io.github.vikrantwiz02.ears</string>
    <key>CFBundleExecutable</key><string>ears</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleShortVersionString</key><string>$version</string>
    <key>CFBundleVersion</key><string>$version</string>
    <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
    <key>LSMinimumSystemVersion</key><string>14.0</string>
    <key>LSUIElement</key><true/>
    <key>LSApplicationCategoryType</key><string>public.app-category.productivity</string>
    <key>NSHighResolutionCapable</key><true/>
    <key>NSSupportsAutomaticTermination</key><false/>
    <key>NSHumanReadableCopyright</key><string>MIT License</string>
    <key>NSMicrophoneUsageDescription</key><string>ears records your microphone into a meeting transcript on this Mac when you press Start.</string>
    <key>NSAudioCaptureUsageDescription</key><string>ears records the meeting's sound (other people's voices) into the transcript when you press Start.</string>
</dict>
</plist>
PLIST
printf 'APPL????' >"$app/Contents/PkgInfo"

if ! codesign --force --sign - --timestamp=none "$app" >"$log" 2>&1; then
    echo "ad-hoc signing failed:" >&2
    cat "$log" >&2
    exit 1
fi

mkdir -p "$(dirname "$out")"
rm -rf "$out"
mv "$app" "$out"
echo "built $out ($version)"
