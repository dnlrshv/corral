#!/bin/bash
# Builds dist/Corral.app, signed ad hoc for use on your own Macs.
# usage: build-app.sh [--arch arm64|x86_64] [--version X.Y.Z]
set -euo pipefail
cd "$(dirname "$0")"

arch=$(uname -m)
version=""
while [ $# -gt 0 ]; do
  case "$1" in
    --arch) arch=${2:?--arch needs a value}; shift 2 ;;
    --version) version=${2:?--version needs a value}; shift 2 ;;
    *) echo "usage: build-app.sh [--arch arm64|x86_64] [--version X.Y.Z]" >&2; exit 2 ;;
  esac
done
case "$arch" in arm64|x86_64) ;; *) echo "unknown architecture: $arch" >&2; exit 2 ;; esac
if [ -z "$version" ]; then
  version=$(sed -n 's/^version = "\(.*\)"$/\1/p' ../../pyproject.toml)
fi
[[ "$version" =~ ^[0-9]+(\.[0-9]+)*$ ]] || { echo "not a version number: $version" >&2; exit 2; }

swift build -c release --arch "$arch" --product CorralApp
binary=$(swift build -c release --arch "$arch" --show-bin-path)/CorralApp

app=dist/Corral.app
rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
cp "$binary" "$app/Contents/MacOS/Corral"
# NSAllowsArbitraryLoads: the aggregator is often plain HTTP on a tailnet address, which
# macOS cannot allow by address range. The app itself refuses HTTP to anywhere else
# (APP-50, AggregatorURL.swift).
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>io.github.dnlrshv.corral</string>
  <key>CFBundleName</key><string>Corral</string>
  <key>CFBundleExecutable</key><string>Corral</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
  <key>NSAppleEventsUsageDescription</key>
  <string>Corral opens Terminal with a provider’s own sign-in command when you choose Sign in.</string>
  <key>NSAppTransportSecurity</key>
  <dict><key>NSAllowsArbitraryLoads</key><true/></dict>
</dict>
</plist>
PLIST
plutil -lint -s "$app/Contents/Info.plist"
codesign --force --sign - "$app"
echo "$PWD/$app ($version, $arch)"
