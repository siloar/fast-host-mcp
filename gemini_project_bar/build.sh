#!/usr/bin/env bash
set -euo pipefail

RUN_TEST=0
FORCE_RESTART=0
for arg in "$@"; do
    case "${arg}" in
        --test) RUN_TEST=1 ;;
        --restart) FORCE_RESTART=1 ;;
        -h|--help)
            echo "Usage: $(basename "$0") [--test] [--restart]"
            exit 0
            ;;
        *)
            echo "Error: unknown argument: ${arg}" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${SCRIPT_DIR}/GeminiProjectBar.swift"
OUT="${SCRIPT_DIR}/GeminiProjectBar"
AGENT_LABEL="com.sakura.gemini-project-bar"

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
    -framework Carbon \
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
SIGN_IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null | awk '/Apple Development:/ {print $2; exit}')"
if [[ -n "${SIGN_IDENTITY}" ]]; then
    codesign --force --sign "${SIGN_IDENTITY}" --identifier com.sakura.gemini-project-bar "${APP_DIR}" 2>/dev/null || codesign --force --sign - --identifier com.sakura.gemini-project-bar "${APP_DIR}" 2>/dev/null || true
    codesign --force --sign "${SIGN_IDENTITY}" --identifier com.sakura.gemini-project-bar "${OUT}" 2>/dev/null || true
else
    codesign --force --sign - --identifier com.sakura.gemini-project-bar "${APP_DIR}" 2>/dev/null || true
fi
echo "Built successfully: ${OUT} and ${APP_DIR}"

if [[ "${RUN_TEST}" -eq 1 ]]; then
    echo "Running self-tests: ${OUT} --self-test"
    "${OUT}" --self-test
fi

AGENT_TARGET="gui/$(id -u)/${AGENT_LABEL}"
AGENT_LOADED=0
if launchctl print "${AGENT_TARGET}" >/dev/null 2>&1; then
    AGENT_LOADED=1
fi
PROC_RUNNING=0
if pgrep -x GeminiProjectBar >/dev/null 2>&1; then
    PROC_RUNNING=1
fi

if [[ "${FORCE_RESTART}" -eq 1 || "${AGENT_LOADED}" -eq 1 || "${PROC_RUNNING}" -eq 1 ]]; then
    echo "Restarting GeminiProjectBar..."
    if [[ "${AGENT_LOADED}" -eq 1 ]] && launchctl kickstart -k "${AGENT_TARGET}" >/dev/null 2>&1; then
        echo "Restarted via launchctl kickstart -k ${AGENT_TARGET}"
    else
        pkill -x GeminiProjectBar 2>/dev/null || true
        open "${APP_DIR}"
        echo "Restarted via pkill + open ${APP_DIR}"
    fi
fi
