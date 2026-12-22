#!/bin/zsh
# Fast model transfer tests, then exercise the signed release archives.
set -euo pipefail
cd "${0:A:h:h:h}"
sdk="$(xcrun --sdk macosx --show-sdk-path)"
xcrun swift -target arm64-apple-macos14 -sdk "$sdk" -module-cache-path "${TMPDIR:-/tmp}/bluerows-swiftcache" \
  packaging/tests/InputIcon.swift ime/Brand/YouxiawenMenu.pdf ime/Brand/YouxiawenPalette.pdf
tmp="$(mktemp -d "${TMPDIR:-/tmp}/bluerows-verify.XXXXXX")"
trap 'rm -f "$tmp/ModelStoreTests"; rmdir "$tmp"' EXIT
xcrun swiftc -swift-version 5 -sdk "$sdk" -target arm64-apple-macos14 \
  -module-cache-path "${TMPDIR:-/tmp}/bluerows-swiftcache" \
  ime/StandaloneAI.swift packaging/installer/Installation.swift packaging/installer/ModelStore.swift \
  packaging/tests/ModelStoreTests.swift -o "$tmp/ModelStoreTests"
"$tmp/ModelStoreTests" "$PWD/build/standalone/online/有下文安装器.app/Contents/Resources"
python3 -B packaging/tests/verify.py "$@"
