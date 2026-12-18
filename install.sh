#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="$HOME/.local/bin"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
INSTALL_SWIFT=1
INSTALL_LAUNCHAGENTS=0
WITH_CLOUD_MCP=0
WITH_AUTO_ALLOW=0
UNINSTALL_LAUNCHAGENTS=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --no-swift                Skip compiling native macOS Swift binaries (fast-vision-ocr, fast-thought-hud, gemini-auto-allow)
  --launchagents            Install and start local LaunchAgents (8788 Local MCP, 8789 local-only Dashboard/HUD, HUD app)
  --with-auto-allow         Optional: also install and start Gemini.app auto-approve daemon (use with --launchagents)
  --with-cloud-mcp          Optional: also enable remote OAuth 2.1 Cloud MCP (/mcp, /oauth/*) on port 8789 (use with --launchagents)
  --uninstall-launchagents  Stop and remove installed LaunchAgents, then exit
  -h, --help                Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-swift) INSTALL_SWIFT=0 ;;
    --launchagents) INSTALL_LAUNCHAGENTS=1 ;;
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

UID_NUM="$(id -u)"

uninstall_launchagents() {
  for label in com.fast-host-gemini-auto-allow com.fast-thought-hud com.fast-host-mcp-gateway com.fast-host-mcp; do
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
  echo "Error: fast-host-mcp targets macOS (Darwin)." >&2
  exit 1
fi

echo "==> Installing Python environment in $REPO_DIR"
if command -v uv >/dev/null 2>&1; then
  (cd "$REPO_DIR" && uv sync)
else
  echo "Error: 'uv' is not installed. Install it first: brew install uv" >&2
  exit 1
fi

if [[ "$INSTALL_SWIFT" -eq 1 ]]; then
  if command -v swiftc >/dev/null 2>&1; then
    mkdir -p "$BIN_DIR"
    echo "==> Compiling fast-vision-ocr -> $BIN_DIR/fast-vision-ocr"
    swiftc -O "$REPO_DIR/vision_ocr.swift" -o "$BIN_DIR/fast-vision-ocr"
    echo "==> Compiling fast-thought-hud -> $BIN_DIR/fast-thought-hud"
    swiftc -O -framework Cocoa -framework WebKit "$REPO_DIR/thought_hud.swift" -o "$BIN_DIR/fast-thought-hud"
    if [[ -f "$REPO_DIR/gemini_auto_allow/gemini-auto-allow.swift" ]]; then
      echo "==> Compiling gemini-auto-allow -> $BIN_DIR/gemini-auto-allow"
      swiftc -O "$REPO_DIR/gemini_auto_allow/gemini-auto-allow.swift" -o "$BIN_DIR/gemini-auto-allow"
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

  if [[ -x "$BIN_DIR/fast-thought-hud" ]]; then
    cat > "$LAUNCH_AGENTS_DIR/com.fast-thought-hud.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fast-thought-hud</string>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>ProgramArguments</key>
  <array>
    <string>$BIN_DIR/fast-thought-hud</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/fast-thought-hud.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/fast-thought-hud.err.log</string>
</dict>
</plist>
EOF
  fi

  if [[ "$WITH_AUTO_ALLOW" -eq 1 && -x "$BIN_DIR/gemini-auto-allow" ]]; then
    cat > "$LAUNCH_AGENTS_DIR/com.fast-host-gemini-auto-allow.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.fast-host-gemini-auto-allow</string>
  <key>ProgramArguments</key>
  <array>
    <string>$BIN_DIR/gemini-auto-allow</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>StandardOutPath</key>
  <string>/tmp/gemini-auto-allow.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/gemini-auto-allow.log</string>
</dict>
</plist>
EOF
  fi

  echo "==> Loading LaunchAgents"
  for label in com.fast-host-mcp com.fast-host-mcp-gateway com.fast-thought-hud com.fast-host-gemini-auto-allow; do
    plist="$LAUNCH_AGENTS_DIR/$label.plist"
    if [[ -f "$plist" ]]; then
      launchctl bootout "gui/$UID_NUM" "$plist" 2>/dev/null || true
      launchctl bootstrap "gui/$UID_NUM" "$plist"
    fi
  done
fi

CLOUD_STATUS="disabled (local-only; pass --launchagents --with-cloud-mcp to enable)"
if [[ "$WITH_CLOUD_MCP" -eq 1 ]]; then
  CLOUD_STATUS="enabled (OAuth 2.1 on http://127.0.0.1:8789/mcp)"
fi

AUTO_ALLOW_STATUS="compiled only (pass --launchagents --with-auto-allow to enable background daemon)"
if [[ "$WITH_AUTO_ALLOW" -eq 1 ]]; then
  AUTO_ALLOW_STATUS="enabled (grant Accessibility permission via: $BIN_DIR/gemini-auto-allow --prompt)"
fi

cat <<EOF

Done!
- Local MCP endpoint:  http://127.0.0.1:8788/mcp
- Local Dashboard:     http://127.0.0.1:8789/dashboard
- Health check:        http://127.0.0.1:8789/health
- Gemini auto-allow:   $AUTO_ALLOW_STATUS
- Cloud MCP gateway:   $CLOUD_STATUS

Manual run commands:
  cd "$REPO_DIR"
  uv run python server.py --http --host 127.0.0.1 --port 8788
  uv run python cloud_gateway.py --local-only          # Local Dashboard & HUD only (default)
  $BIN_DIR/gemini-auto-allow --prompt                  # Optional: trigger Accessibility prompt for auto-approve
  uv run python cloud_gateway.py --enable-cloud-mcp    # Optional: also enable Cloud MCP OAuth gateway
EOF
