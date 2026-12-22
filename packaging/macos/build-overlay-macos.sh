#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
MACOS_DIR="${ROOT_DIR}/macos"
OUT_DIR="${MACOS_DIR}/build"
APP_BUNDLE="${OUT_DIR}/SkyGravityOverlay.app"
CONTENTS_DIR="${APP_BUNDLE}/Contents"
MACOS_BIN_DIR="${CONTENTS_DIR}/MacOS"
RESOURCES_DIR="${CONTENTS_DIR}/Resources"
SIGN_IDENTITY="${SIGN_IDENTITY:--}"

if ! command -v swift >/dev/null 2>&1; then
    echo "Error: swift compiler not found. Run this script on macOS 14+ with Xcode Command Line Tools." >&2
    exit 1
fi

echo "==> Building SkyGravityOverlay (release)..."
swift build --package-path "${MACOS_DIR}" -c release

BIN_DIR="$(swift build --package-path "${MACOS_DIR}" -c release --show-bin-path)"
BIN_PATH="${BIN_DIR}/SkyGravityOverlay"

if [[ ! -f "${BIN_PATH}" ]]; then
    echo "Error: built binary not found at ${BIN_PATH}" >&2
    exit 1
fi

echo "==> Assembling app bundle at ${APP_BUNDLE}..."
rm -rf "${APP_BUNDLE}"
mkdir -p "${MACOS_BIN_DIR}" "${RESOURCES_DIR}"
cp "${BIN_PATH}" "${MACOS_BIN_DIR}/SkyGravityOverlay"
chmod +x "${MACOS_BIN_DIR}/SkyGravityOverlay"

cat > "${CONTENTS_DIR}/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>ja</string>
    <key>CFBundleExecutable</key>
    <string>SkyGravityOverlay</string>
    <key>CFBundleIdentifier</key>
    <string>com.3peta.skygravity.overlay</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>SkyGravityOverlay</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>0.3.0a1</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSMinimumSystemVersion</key>
    <string>14.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key>
        <true/>
    </dict>
</dict>
</plist>
PLIST

if command -v codesign >/dev/null 2>&1; then
    echo "==> Signing bundle with identity '${SIGN_IDENTITY}'..."
    codesign --force --deep --sign "${SIGN_IDENTITY}" "${APP_BUNDLE}"
fi

cat <<EOF
==> Done: ${APP_BUNDLE}

使い方:
  1. ボードサーバー起動:
     skygravity board serve --port 8787
  2. オーバーレイ起動:
     open "${APP_BUNDLE}"
     (接続先変更: SKYGRAVITY_BOARD_URL=http://127.0.0.1:8787 open "${APP_BUNDLE}")
  3. テスト:
     swift test --package-path "${MACOS_DIR}"
EOF
