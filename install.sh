#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="$HOME/.local/bin"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
INSTALL_SWIFT=1
INSTALL_LAUNCHAGENTS=0
WITH_CLOUD_MCP=0
WITH_AUTO_ALLOW=0
WITH_PROJECT_BAR=0
UNINSTALL_LAUNCHAGENTS=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --no-swift                Skip compiling native macOS Swift components (fast-vision-ocr, GeminiAutoAllow.app, GeminiProjectBar.app)
  --launchagents            Install and start local LaunchAgents (:8788 Local MCP, :8789 local-only Dashboard & Overlay Gateway)
  --with-project-bar        Optional: also install and start GeminiProjectBar.app LaunchAgent (use with --launchagents)
  --with-auto-allow         Optional: also install and start GeminiAutoAllow.app v5.1 LaunchAgent (use with --launchagents)
  --with-cloud-mcp          Optional: also enable remote OAuth 2.1 Cloud MCP (/mcp, /oauth/*) on port 8789 (use with --launchagents)
  --uninstall-launchagents  Stop and remove installed LaunchAgents, then exit
  -h, --help                Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-swift) INSTALL_SWIFT=0 ;;
    --launchagents) INSTALL_LAUNCHAGENTS=1 ;;
    --with-project-bar) WITH_PROJECT_BAR=1 ;;
    --with-auto-allow) WITH_AUTO_ALLOW=1 ;;
    --with-cloud-mcp) WITH_CLOUD_MCP=1 ;;
    --uninstall-launchagents) UNINSTALL_LAUNCHAGENTS=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
  shift
done

if [[ "$WITH_CLOUD_MCP" -eq 1 && "$INSTALL_LAUNCHAGENTS" -eq 0 ]]; then
  echo "Error: --with-cloud-mcp must be used together with --launchagents." >&2
  exit 1
fi
if [[ "$WITH_AUTO_ALLOW" -eq 1 && "$INSTALL_LAUNCHAGENTS" -eq 0 ]]; then
  echo "Error: --with-auto-allow must be used together with --launchagents." >&2
  exit 1
fi
if [[ "$WITH_PROJECT_BAR" -eq 1 && "$INSTALL_LAUNCHAGENTS" -eq 0 ]]; then
  echo "Error: --with-project-bar must be used together with --launchagents." >&2
  exit 1
fi

UID_NUM="$(id -u)"

uninstall_launchagents() {
  for label in com.sakura.gemini-project-bar com.fast-host-gemini-auto-allow com.fast-host-mcp-gateway com.fast-host-mcp; do
    plist="$LAUNCH_AGENTS_DIR/$label.plist"
    launchctl bootout "gui/$UID_NUM" "$plist" 2>/dev/null || true
    rm -f "$plist"
  done
  echo "LaunchAgents removed."
}

if [[ "$UNINSTALL_LAUNCHAGENTS" -eq 1 ]]; then
  uninstall_launchagents
  exit 0
fi

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Error: install.sh targets macOS (Darwin). On Windows, run .\\install_win.ps1 instead." >&2
  exit 1
fi

echo "==> Installing Python environment in $REPO_DIR"
if command -v uv >/dev/null 2>&1; then
  (cd "$REPO_DIR" && uv sync)
else
  echo "Error: 'uv' is not installed. Install it first: brew install uv" >&2
  exit 1
fi

AA_APP_DIR="$REPO_DIR/gemini_auto_allow/GeminiAutoAllow.app"
AA_APP_BIN="$AA_APP_DIR/Contents/MacOS/GeminiAutoAllow"
GPBAR_APP_DIR="$REPO_DIR/gemini_project_bar/GeminiProjectBar.app"
GPBAR_APP_BIN="$GPBAR_APP_DIR/Contents/MacOS/GeminiProjectBar"

if [[ "$INSTALL_SWIFT" -eq 1 ]]; then
  if command -v swiftc >/dev/null 2>&1; then
    mkdir -p "$BIN_DIR"
    SIGN_IDENTITY="$(security find-identity -v -p codesigning 2>/dev/null | awk '/Apple Development:/ {print $2; exit}')"

    echo "==> Compiling fast-vision-ocr -> $BIN_DIR/fast-vision-ocr"
    swiftc -O "$REPO_DIR/vision_ocr.swift" -o "$BIN_DIR/fast-vision-ocr"

    if [[ -f "$REPO_DIR/gemini_auto_allow/gemini-auto-allow.swift" ]]; then
      echo "==> Compiling GeminiAutoAllow.app & $BIN_DIR/gemini-auto-allow"
      mkdir -p "$AA_APP_DIR/Contents/MacOS"
      swiftc -O -framework Cocoa -framework ApplicationServices \
        "$REPO_DIR/gemini_auto_allow/gemini-auto-allow.swift" \
        -o "$AA_APP_BIN"
      chmod +x "$AA_APP_BIN"
      cp -f "$AA_APP_BIN" "$BIN_DIR/gemini-auto-allow"
      cat > "$AA_APP_DIR/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleDisplayName</key>
  <string>GeminiAutoAllow</string>
  <key>CFBundleExecutable</key>
  <string>GeminiAutoAllow</string>
  <key>CFBundleIdentifier</key>
  <string>com.sakura.gemini-auto-allow</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>GeminiAutoAllow</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>5.1</string>
  <key>CFBundleVersion</key>
  <string>51</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST
      if [[ -n "$SIGN_IDENTITY" ]]; then
        codesign --force --sign "$SIGN_IDENTITY" --identifier com.sakura.gemini-auto-allow "$AA_APP_DIR" 2>/dev/null || codesign --force --sign - --identifier com.sakura.gemini-auto-allow "$AA_APP_DIR" 2>/dev/null || true
        codesign --force --sign "$SIGN_IDENTITY" --identifier com.sakura.gemini-auto-allow "$BIN_DIR/gemini-auto-allow" 2>/dev/null || true
      else
        codesign --force --sign - --identifier com.sakura.gemini-auto-allow "$AA_APP_DIR" 2>/dev/null || true
      fi
    fi

    if [[ -x "$REPO_DIR/gemini_project_bar/build.sh" ]]; then
      echo "==> Compiling GeminiProjectBar.app (v2.1)"
      "$REPO_DIR/gemini_project_bar/build.sh" --test
    fi
  else
    echo "Warning: swiftc not found (install Xcode Command Line Tools: xcode-select --install). Skipping Swift binaries."
  fi
fi

if [[ "$INSTALL_LAUNCHAGENTS" -eq 1 ]]; then
  mkdir -p "$LAUNCH_AGENTS_DIR"
  PYTHON_BIN="$REPO_DIR/.venv/bin/python"
  SERVICE_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$BIN_DIR"

  cat > "$LAUNCH_AGENTS_DIR/com.fast-host-mcp.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fast-host-mcp</string>
  <key>WorkingDirectory</key>
  <string>$REPO_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$SERVICE_PATH</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$REPO_DIR/server.py</string>
    <string>--http</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>8788</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/fast-host-mcp.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/fast-host-mcp.err.log</string>
</dict>
</plist>
EOF

  GATEWAY_MODE_FLAG="--local-only"
  if [[ "$WITH_CLOUD_MCP" -eq 1 ]]; then
    GATEWAY_MODE_FLAG="--enable-cloud-mcp"
  fi

  cat > "$LAUNCH_AGENTS_DIR/com.fast-host-mcp-gateway.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fast-host-mcp-gateway</string>
  <key>WorkingDirectory</key>
  <string>$REPO_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$SERVICE_PATH</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$REPO_DIR/cloud_gateway.py</string>
    <string>$GATEWAY_MODE_FLAG</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/fast-host-mcp-gateway.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/fast-host-mcp-gateway.err.log</string>
</dict>
</plist>
EOF

  if [[ "$WITH_AUTO_ALLOW" -eq 1 && -x "$AA_APP_BIN" ]]; then
    cat > "$LAUNCH_AGENTS_DIR/com.fast-host-gemini-auto-allow.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fast-host-gemini-auto-allow</string>
  <key>ProgramArguments</key>
  <array>
    <string>$AA_APP_BIN</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>StandardOutPath</key>
  <string>/tmp/gemini-auto-allow.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/gemini-auto-allow.log</string>
</dict>
</plist>
EOF
  fi

  echo "==> Loading LaunchAgents"
  for label in com.fast-host-mcp com.fast-host-mcp-gateway com.fast-host-gemini-auto-allow; do
    plist="$LAUNCH_AGENTS_DIR/$label.plist"
    if [[ -f "$plist" ]]; then
      launchctl bootout "gui/$UID_NUM" "$plist" 2>/dev/null || true
      launchctl bootstrap "gui/$UID_NUM" "$plist"
    fi
  done

  if [[ "$WITH_PROJECT_BAR" -eq 1 && -x "$GPBAR_APP_BIN" ]]; then
    "$GPBAR_APP_BIN" --install-agent
  fi
fi

CLOUD_STATUS="disabled (local-only; pass --launchagents --with-cloud-mcp to enable)"
if [[ "$WITH_CLOUD_MCP" -eq 1 ]]; then
  CLOUD_STATUS="enabled (OAuth 2.1 on http://127.0.0.1:8789/mcp)"
fi

PROJECT_BAR_STATUS="compiled at gemini_project_bar/GeminiProjectBar.app (pass --launchagents --with-project-bar to enable)"
if [[ "$WITH_PROJECT_BAR" -eq 1 ]]; then
  PROJECT_BAR_STATUS="enabled (log: /tmp/gemini-project-bar.log)"
fi

AUTO_ALLOW_STATUS="compiled at gemini_auto_allow/GeminiAutoAllow.app (pass --launchagents --with-auto-allow to enable)"
if [[ "$WITH_AUTO_ALLOW" -eq 1 ]]; then
  AUTO_ALLOW_STATUS="enabled (log: /tmp/gemini-auto-allow.log)"
fi

cat <<EOF

Done!
- Local MCP endpoint:  http://127.0.0.1:8788/mcp
- Local Dashboard:     http://127.0.0.1:8789/dashboard
- Health check:        http://127.0.0.1:8789/health
- Project sidebar:     $PROJECT_BAR_STATUS
- Gemini auto-allow:   $AUTO_ALLOW_STATUS
- Cloud MCP gateway:   $CLOUD_STATUS

Accessibility / System Protection Override authorization (macOS 15 / macOS 26+):
  Drag GeminiProjectBar.app and GeminiAutoAllow.app into:
  System Settings -> Privacy & Security -> Accessibility (named "系统与 App 保护覆盖" on macOS 26.4+)
EOF
