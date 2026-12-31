#!/bin/bash
set -euo pipefail
base="$(cd "$(dirname "$0")" && pwd)"
project="$(dirname "$(dirname "$base")")"
out="$project/releases"
mkdir -p "$out"
stage="$(mktemp -d "$out/.native-build.XXXXXX")"
cache=""
output="$out/弦外屋.app"
cleanup() {
  if [[ -e "$stage/previous.app" && ! -e "$output" ]]; then
    mv "$stage/previous.app" "$output" || return 1
  fi
  rm -rf "$stage"
  if [[ -n "$cache" ]]; then rm -rf "$cache"; fi
}
trap cleanup EXIT
cache="$(mktemp -d /private/tmp/xianwaiwu-build.XXXXXXXX)"
python3 -B "$base/工程/generate_project.py"
xcodebuild -project "$base/弦外屋.xcodeproj" -scheme Xianwaiwu -configuration Release \
  -derivedDataPath "$cache" CODE_SIGNING_ALLOWED=NO build
/usr/bin/ditto "$cache/Build/Products/Release/弦外屋.app" "$stage/弦外屋.app"
/usr/bin/codesign --force --sign - --timestamp=none "$stage/弦外屋.app"
/usr/bin/codesign --verify --strict --deep "$stage/弦外屋.app"
if [[ -e "$output" ]]; then mv "$output" "$stage/previous.app"; fi
mv "$stage/弦外屋.app" "$output"
printf '\n%s\n' "$output"
