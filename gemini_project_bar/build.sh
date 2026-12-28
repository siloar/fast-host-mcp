#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${SCRIPT_DIR}/GeminiProjectBar.swift"
OUT="${SCRIPT_DIR}/GeminiProjectBar"

if [[ ! -f "${SRC}" ]]; then
    echo "Error: source file not found: ${SRC}" >&2
    exit 1
fi

SWIFT_VER="$(/usr/bin/swiftc --version 2>&1 | head -n 1)"
echo "Building ${OUT} with ${SWIFT_VER}..."
/usr/bin/swiftc \
    -O \
    -parse-as-library \
    -framework Cocoa \
    -framework SwiftUI \
    -framework ApplicationServices \
    -framework Foundation \
    -framework Combine \
    "${SRC}" \
    -o "${OUT}"

chmod +x "${OUT}"

APP_DIR="${SCRIPT_DIR}/GeminiProjectBar.app"
mkdir -p "${APP_DIR}/Contents/MacOS"
cp -f "${OUT}" "${APP_DIR}/Contents/MacOS/GeminiProjectBar"
cat > "${APP_DIR}/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleExecutable</key>
  <string>GeminiProjectBar</string>
  <key>CFBundleIdentifier</key>
  <string>com.sakura.gemini-project-bar</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>GeminiProjectBar</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST
codesign --force --sign - --identifier com.sakura.gemini-project-bar "${APP_DIR}" 2>/dev/null || true
echo "Built successfully: ${OUT} and ${APP_DIR}"
