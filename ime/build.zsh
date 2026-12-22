#!/bin/zsh
set -eu
script_dir="${0:A:h}"
repo_root="${script_dir:h}"
cd "$script_dir"
: "${RIME_HEADERS:=$repo_root/build/deps/librime-1.16.0}"
[[ -f "$RIME_HEADERS/src/rime_api_stdbool.h" ]] || {
  print -u2 "Set RIME_HEADERS to the extracted librime 1.16.0 sources. For a standalone installer run packaging/build.py."
  exit 1
}
target="${1:?Specify the output .app directory}"
flavor="${2:-system}"
sdk="$(xcrun --sdk macosx --show-sdk-path)"
original="${RIME_RUNTIME_APP:-$HOME/Library/Input Methods/有下文.app}/Contents"
if [[ ! -f "$original/Frameworks/librime.1.dylib" && -z "${RIME_RUNTIME_APP:-}" ]]; then
  original="$HOME/Library/Input Methods/BlueRows.app/Contents"
fi
if [[ ! -f "$original/Frameworks/librime.1.dylib" && -z "${RIME_RUNTIME_APP:-}" ]]; then
  original="/Library/Input Methods/Squirrel.app/Contents"
fi
[[ -f "$original/Frameworks/librime.1.dylib" ]] || { print -u2 "Set RIME_RUNTIME_APP to an installed input method with librime"; exit 1; }
mkdir -p "$target/Contents/"{MacOS,Resources,Frameworks,SharedSupport}
cp "$original/Frameworks/librime.1.dylib" "$target/Contents/Frameworks/"
ditto "$original/Frameworks/rime-plugins" "$target/Contents/Frameworks/rime-plugins"
ditto "$original/SharedSupport/opencc" "$target/Contents/SharedSupport/opencc"
cp LICENSE.txt Brand/Youxiawen.icns "$target/Contents/Resources/"
case "$flavor" in
  system|--standalone)
    binary=Youxiawen
    sources=(*.swift)
    if [[ -n "${RIME_TEMPLATE:-}" ]]; then
      cp "$RIME_TEMPLATE" "$target/Contents/Resources/rime_ice.dict.yaml"
    elif [[ -f "$original/Resources/rime_ice.dict.yaml" ]]; then
      cp "$original/Resources/rime_ice.dict.yaml" "$target/Contents/Resources/"
    elif [[ -f Dictionary/rime_ice.dict.yaml ]]; then
      cp Dictionary/rime_ice.dict.yaml "$target/Contents/Resources/"
    else
      print -u2 "Missing rime_ice.dict.yaml in $original/Resources or Dictionary/"
      exit 1
    fi
    cp Info.plist "$target/Contents/"
    if [[ "$flavor" == --standalone ]]; then
      /usr/libexec/PlistBuddy -c "Add :BlueRowsStandalone bool true" "$target/Contents/Info.plist"
      /usr/libexec/PlistBuddy -c "Add :LSMinimumSystemVersion string 14.0" "$target/Contents/Info.plist"
    else
      ctl_script="${repo_root}/tools/ime_ctl.sh"
      [[ -x "$ctl_script" ]] || { print -u2 "Missing executable AI control script: $ctl_script"; exit 1; }
      /usr/libexec/PlistBuddy -c "Add :BlueRowsAICtlScript string ${ctl_script}" "$target/Contents/Info.plist"
    fi
    for lang in zh-Hans en; do
      mkdir -p "$target/Contents/Resources/$lang.lproj"
      cp InfoPlist.strings "$target/Contents/Resources/$lang.lproj/"
    done
    cp Brand/YouxiawenMenu.pdf Brand/YouxiawenPalette.pdf "$target/Contents/Resources/"
    ;;
  --preview)
    binary=YouxiawenTrial
    sources=(BridgingFunctions.swift FloatingLayoutCoordinator.swift Panel.swift preview/Preview.swift)
    cp preview/Info.plist "$target/Contents/"
    ;;
  *) print -u2 "Expected system, --standalone or --preview"; exit 1 ;;
esac
xcrun swiftc -O -swift-version 5 -enable-bare-slash-regex -DHAS_FLOATING_LAYOUT_COORDINATOR -sdk "$sdk" -target arm64-apple-macos14 \
  -module-cache-path "${TMPDIR:-/tmp}/bluerows-swiftcache" -module-name "$binary" -file-prefix-map "$repo_root=." \
  -import-objc-header Squirrel-Bridging-Header.h -I "$RIME_HEADERS/src" -I "$RIME_HEADERS/include" \
  "${sources[@]}" "$target/Contents/Frameworks/librime.1.dylib" -Xlinker -rpath -Xlinker '@executable_path/../Frameworks' \
  -o "$target/Contents/MacOS/$binary"
identity="${SIGN_IDENTITY:--}"
for library in "$target/Contents/Frameworks/"*.dylib "$target/Contents/Frameworks/rime-plugins/"*.dylib; do
  codesign --force --sign "$identity" --timestamp=none "$library"
done
codesign --force --sign "$identity" --timestamp=none "$target"
codesign --verify --strict "$target"
