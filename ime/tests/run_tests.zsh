#!/bin/zsh
set -euo pipefail
root="${0:A:h:h}"
sdk="$(xcrun --sdk macosx --show-sdk-path)"
tmpbin="$(mktemp "${TMPDIR:-/tmp}/bluerows-ime-tests.XXXXXX")"
tmpbin_layout="$(mktemp "${TMPDIR:-/tmp}/bluerows-layout-tests.XXXXXX")"
trap 'rm -f "$tmpbin" "$tmpbin_layout"' EXIT
xcrun swiftc -swift-version 5 -DHAS_FLOATING_LAYOUT_COORDINATOR -sdk "$sdk" -target arm64-apple-macos14 \
  -module-cache-path "${TMPDIR:-/tmp}/bluerows-swiftcache" \
  "$root/InputClientIdentity.swift" "$root/FloatingLayoutCoordinator.swift" "$root/GhostPanel.swift" \
  "$root/StandaloneAI.swift" "$root/AICompletionClient.swift" "$root/AIPresetMenu.swift" \
  "$root/tests/AICompletionClientTests.swift" \
  -o "$tmpbin"
"$tmpbin"

xcrun swiftc -swift-version 5 -DHAS_FLOATING_LAYOUT_COORDINATOR -sdk "$sdk" -target arm64-apple-macos14 \
  -module-cache-path "${TMPDIR:-/tmp}/bluerows-swiftcache" \
  -import-objc-header "$root/tests/RimeStub.h" \
  "$root/FloatingLayoutCoordinator.swift" "$root/Panel.swift" "$root/GhostPanel.swift" "$root/tests/FloatingLayoutTests.swift" \
  -o "$tmpbin_layout"
"$tmpbin_layout"
