#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="$HOME/.local/bin"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
INSTALL_SWIFT=1
SWIFT_ONLY=0
INSTALL_LAUNCHAGENTS=0
WITH_CLOUD_MCP=0
WITH_AUTO_ALLOW=0
WITH_PROJECT_BAR=0
WITH_RPC_BRIDGE=0
UNINSTALL_LAUNCHAGENTS=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --no-swift                Skip compiling native macOS Swift components (fast-vision-ocr, GeminiAutoAllow.app, GeminiProjectBar.app)
  --swift-only              Compile, code-sign, and self-test native macOS Swift components only (skips uv sync & LaunchAgents)
  --launchagents            Install and start local LaunchAgents (:8788 Local MCP, :8789 local-only Dashboard & Overlay Gateway)
  --with-project-bar        Optional: also install and start GeminiProjectBar.app LaunchAgent (use with --launchagents)
  --with-auto-allow         Optional: also install and start GeminiAutoAllow.app v5.3 LaunchAgent (use with --launchagents)
  --with-rpc-bridge         Optional: also install and start Gemini gRPC Bridge (:8899) LaunchAgent with upstream proxy fallback (use with --launchagents)
  --with-cloud-mcp          Optional: also enable remote OAuth 2.1 Cloud MCP (/mcp, /oauth/*) on port 8789 (use with --launchagents)
  --uninstall-launchagents  Stop and remove installed LaunchAgents, then exit
  -h, --help                Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-swift) INSTALL_SWIFT=0 ;;
    --swift-only) SWIFT_ONLY=1; INSTALL_SWIFT=1 ;;
    --launchagents) INSTALL_LAUNCHAGENTS=1 ;;
    --with-project-bar) WITH_PROJECT_BAR=1 ;;
    --with-auto-allow) WITH_AUTO_ALLOW=1 ;;
    --with-rpc-bridge) WITH_RPC_BRIDGE=1 ;;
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
if [[ "$WITH_RPC_BRIDGE" -eq 1 && "$INSTALL_LAUNCHAGENTS" -eq 0 ]]; then
  echo "Error: --with-rpc-bridge must be used together with --launchagents." >&2
  exit 1
fi

UID_NUM="$(id -u)"

LABEL_MCP="com.fast-host-mcp.server"
LABEL_GATEWAY="com.fast-host-mcp.gateway"
LABEL_RPC_BRIDGE="com.fast-host-mcp.rpc-bridge"
LABEL_AUTO_ALLOW="com.fast-host-mcp.auto-allow"
LABEL_PROJECT_BAR="com.fast-host-mcp.project-bar"
RPC_BRIDGE_LAUNCHER="$BIN_DIR/fast-host-rpc-bridge-launch"

bootout_and_remove_label() {
  local label="$1"
  local plist="$LAUNCH_AGENTS_DIR/$label.plist"
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
  if [[ -f "$plist" ]]; then
    launchctl bootout "gui/$UID_NUM" "$plist" 2>/dev/null || true
    rm -f "$plist"
  fi
}

uninstall_launchagents() {
  for label in \
    "$LABEL_PROJECT_BAR" \
    "$LABEL_AUTO_ALLOW" \
    "$LABEL_RPC_BRIDGE" \
    "$LABEL_GATEWAY" \
    "$LABEL_MCP" \
    com.sakura.gemini-project-bar \
    com.sakura.gemini-auto-allow \
    com.fast-host-gemini-auto-allow \
    com.sakura.fast-host-mcp.rpc-bridge \
    com.sakura.gemini-rpc-bridge \
    com.sakura.fast-host-mcp-gateway \
    com.fast-host-mcp-gateway \
    com.sakura.fast-host-mcp \
    com.fast-host-mcp
  do
    bootout_and_remove_label "$label"
  done
  rm -f "$RPC_BRIDGE_LAUNCHER"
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

if [[ "$SWIFT_ONLY" -eq 0 ]]; then
  echo "==> Installing Python environment in $REPO_DIR"
  if command -v uv >/dev/null 2>&1; then
    (cd "$REPO_DIR" && uv sync)
  else
    echo "Error: 'uv' is not installed. Install it first: brew install uv" >&2
    exit 1
  fi
fi

# --- Persistent Code-Signing Helpers (macOS Accessibility TCC Preservation) ---

LOCAL_DEV_CERT_NAME="${FAST_HOST_SIGN_IDENTITY:-Fast Host MCP Local Dev}"

run_with_timeout() {
  local secs="$1"
  shift
  if [[ -x /usr/bin/timeout ]]; then
    /usr/bin/timeout "$secs" "$@"
  else
    /usr/bin/perl -e 'my $t = shift @ARGV; alarm $t; exec @ARGV or exit 127;' "$secs" "$@"
  fi
}

find_matching_identity_hash() {
  local identities="$1"
  local needle="$2"
  printf '%s\n' "$identities" | awk -v needle="$needle" '
    /Valid identities only/ { next }
    /CSSMERR_TP_CERT_EXPIRED|CSSMERR_TP_CERT_REVOKED/ { next }
    /^[[:space:]]*[0-9]+\)[[:space:]]+[0-9A-Fa-f]{40}[[:space:]]+"/ {
      if (index($0, needle) > 0) {
        print $2
        exit
      }
    }
  '
}

create_local_dev_codesign_cert() {
  local cert_name="$1"
  if [[ "${FAST_HOST_AUTO_CREATE_CERT:-1}" == "0" ]]; then
    return 1
  fi
  if [[ ! -x /usr/bin/openssl ]]; then
    echo "Warning: /usr/bin/openssl not found; cannot auto-create '${cert_name}' certificate." >&2
    return 1
  fi

  local login_keychain
  login_keychain="$(security default-keychain -d user 2>/dev/null | sed 's/^[[:space:]]*"//; s/"[[:space:]]*$//' || true)"
  if [[ -z "$login_keychain" || ! -f "$login_keychain" ]]; then
    login_keychain="$HOME/Library/Keychains/login.keychain-db"
  fi
  if [[ ! -f "$login_keychain" ]]; then
    echo "Warning: login keychain not found at ${login_keychain}; skipping local cert creation." >&2
    return 1
  fi

  local tmp_dir
  tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/fast-host-codesign.XXXXXX")"
  local p12_pass
  p12_pass="$(/usr/bin/openssl rand -hex 16 2>/dev/null || printf 'fh-%s-%s' "$$" "$(date +%s)")"

  cat > "$tmp_dir/cert.cnf" <<EOF
[ req ]
distinguished_name = req_dn
x509_extensions = v3_codesign
prompt = no

[ req_dn ]
CN = ${cert_name}
O = Fast Host MCP Local Dev

[ v3_codesign ]
basicConstraints = critical, CA:false
keyUsage = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
EOF

  if ! /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
      -config "$tmp_dir/cert.cnf" \
      -keyout "$tmp_dir/key.pem" \
      -out "$tmp_dir/cert.pem" >/dev/null 2>&1; then
    rm -rf "$tmp_dir"
    return 1
  fi

  if ! /usr/bin/openssl pkcs12 -export \
      -inkey "$tmp_dir/key.pem" \
      -in "$tmp_dir/cert.pem" \
      -out "$tmp_dir/cert.p12" \
      -passout "pass:${p12_pass}" >/dev/null 2>&1; then
    rm -rf "$tmp_dir"
    return 1
  fi

  echo "==> Creating persistent local self-signed code-signing cert '${cert_name}' in login keychain..." >&2
  if ! run_with_timeout 8 security import "$tmp_dir/cert.p12" \
      -k "$login_keychain" -f pkcs12 -P "$p12_pass" \
      -T /usr/bin/codesign -T /usr/bin/security >/dev/null 2>&1; then
    echo "Warning: non-interactive keychain import failed or timed out (keychain may be locked)." >&2
    rm -rf "$tmp_dir"
    return 1
  fi

  if [[ -n "${FAST_HOST_KEYCHAIN_PASSWORD+x}" ]]; then
    if ! run_with_timeout 8 security set-key-partition-list \
        -S apple-tool:,apple:,codesign: -s \
        -k "${FAST_HOST_KEYCHAIN_PASSWORD}" "$login_keychain" >/dev/null 2>&1; then
      echo "Warning: security set-key-partition-list did not complete cleanly; verifying non-interactive codesign probe." >&2
    fi
  fi

  local all_ids new_hash
  all_ids="$(security find-identity -p codesigning 2>/dev/null || true)"
  new_hash="$(find_matching_identity_hash "$all_ids" "\"${cert_name}\"")"
  if [[ -z "$new_hash" ]]; then
    rm -rf "$tmp_dir"
    return 1
  fi

  # Verify non-interactive codesign works without hanging on GUI prompts.
  cp /usr/bin/true "$tmp_dir/probe_bin"
  if ! run_with_timeout 8 codesign --force --sign "$new_hash" --identifier com.sakura.fast-host-probe "$tmp_dir/probe_bin" >/dev/null 2>&1; then
    echo "Warning: created '${cert_name}' (${new_hash}) but non-interactive codesign probe timed out/failed (set FAST_HOST_KEYCHAIN_PASSWORD or allow codesign in Keychain Access)." >&2
    rm -rf "$tmp_dir"
    return 1
  fi

  rm -rf "$tmp_dir"
  printf '%s\n' "$new_hash"
  return 0
}

resolve_codesign_identity() {
  local valid_ids all_ids found=""
  valid_ids="$(security find-identity -v -p codesigning 2>/dev/null || true)"
  all_ids="$(security find-identity -p codesigning 2>/dev/null || true)"

  # 1. Prefer existing Apple Development identity if present (unless FAST_HOST_SIGN_IDENTITY explicitly requests another).
  if [[ -z "${FAST_HOST_SIGN_IDENTITY:-}" ]]; then
    found="$(find_matching_identity_hash "$valid_ids" "Apple Development:")"
    if [[ -n "$found" ]]; then
      printf '%s\n' "$found"
      return 0
    fi
  else
    found="$(find_matching_identity_hash "$valid_ids" "${FAST_HOST_SIGN_IDENTITY}")"
    if [[ -z "$found" ]]; then
      found="$(find_matching_identity_hash "$all_ids" "${FAST_HOST_SIGN_IDENTITY}")"
    fi
    if [[ -n "$found" ]]; then
      printf '%s\n' "$found"
      return 0
    fi
  fi

  # 2. Otherwise look for persistent local self-signed cert in the login keychain.
  found="$(find_matching_identity_hash "$valid_ids" "\"${LOCAL_DEV_CERT_NAME}\"")"
  if [[ -z "$found" ]]; then
    found="$(find_matching_identity_hash "$all_ids" "\"${LOCAL_DEV_CERT_NAME}\"")"
  fi
  if [[ -n "$found" ]]; then
    printf '%s\n' "$found"
    return 0
  fi

  # 3. Auto-create persistent self-signed cert non-interactively ONLY when none exists.
  if found="$(create_local_dev_codesign_cert "${LOCAL_DEV_CERT_NAME}")" && [[ -n "$found" ]]; then
    printf '%s\n' "$found"
    return 0
  fi

  return 0
}

sign_and_verify_target() {
  local target="$1"
  local identifier="$2"
  local identity="$3"

  if [[ -n "$identity" ]]; then
    echo "==> Signing ${target} with identity ${identity} (id=${identifier})"
    if ! codesign --force --sign "${identity}" --identifier "${identifier}" "${target}"; then
      echo "ERROR: codesign failed for ${target} with identity ${identity}." >&2
      echo "ERROR: Refusing to silently fall back to ad-hoc (-) signing because ad-hoc signing destroys macOS Accessibility TCC." >&2
      exit 1
    fi
  else
    echo "WARNING: No code-signing identity found (neither 'Apple Development:' nor '${LOCAL_DEV_CERT_NAME}')." >&2
    echo "WARNING: Signing ${target} ad-hoc (-); macOS Accessibility TCC may require re-granting after rebuilds." >&2
    codesign --force --sign - --identifier "${identifier}" "${target}"
  fi

  echo "==> Code-signing verification & Designated Requirement for ${target}:"
  codesign -dv -r- "${target}" 2>&1 | grep -E '^(Executable|Identifier|Authority|TeamIdentifier|Signature|designated =>)' || codesign -dv -r- "${target}" 2>&1
}

AA_APP_DIR="$REPO_DIR/gemini_auto_allow/GeminiAutoAllow.app"
AA_APP_BIN="$AA_APP_DIR/Contents/MacOS/GeminiAutoAllow"
GPBAR_APP_DIR="$REPO_DIR/gemini_project_bar/GeminiProjectBar.app"
GPBAR_APP_BIN="$GPBAR_APP_DIR/Contents/MacOS/GeminiProjectBar"

if [[ "$INSTALL_SWIFT" -eq 1 ]]; then
  if command -v swiftc >/dev/null 2>&1; then
    mkdir -p "$BIN_DIR"
    SIGN_IDENTITY="$(resolve_codesign_identity)"
    if [[ -n "$SIGN_IDENTITY" ]]; then
      echo "==> Selected persistent code-signing identity: ${SIGN_IDENTITY}"
    fi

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
  <string>5.3</string>
  <key>CFBundleVersion</key>
  <string>53</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST
      sign_and_verify_target "$AA_APP_DIR" "com.sakura.gemini-auto-allow" "$SIGN_IDENTITY"
      sign_and_verify_target "$BIN_DIR/gemini-auto-allow" "com.sakura.gemini-auto-allow" "$SIGN_IDENTITY"
      echo "==> Running self-tests: $AA_APP_BIN --self-test"
      "$AA_APP_BIN" --self-test
    fi

    if [[ -x "$REPO_DIR/gemini_project_bar/build.sh" ]]; then
      echo "==> Compiling GeminiProjectBar.app (v2.2)"
      if [[ "$SWIFT_ONLY" -eq 1 || "$INSTALL_LAUNCHAGENTS" -eq 1 ]]; then
        "$REPO_DIR/gemini_project_bar/build.sh" --test --no-restart
      else
        "$REPO_DIR/gemini_project_bar/build.sh" --test
      fi
    fi
  else
    echo "Warning: swiftc not found (install Xcode Command Line Tools: xcode-select --install). Skipping Swift binaries."
  fi
fi

write_rpc_bridge_launcher() {
  local launcher_path="$1"
  local mitmdump_bin="$2"
  local bridge_script="$3"
  local default_host="$4"
  local default_port="$5"

  mkdir -p "$(dirname "$launcher_path")"
  cat > "$launcher_path" <<EOF
#!/usr/bin/env bash
set -euo pipefail

UPSTREAM_HOST="\${FAST_HOST_UPSTREAM_PROXY_HOST:-$default_host}"
UPSTREAM_PORT="\${FAST_HOST_UPSTREAM_PROXY_PORT:-$default_port}"
MITMDUMP_BIN="\${FAST_HOST_MITMDUMP_BIN:-$mitmdump_bin}"
BRIDGE_SCRIPT="\${FAST_HOST_BRIDGE_SCRIPT:-$bridge_script}"

probe_upstream() {
  if command -v nc >/dev/null 2>&1; then
    nc -z -w 1 "\$UPSTREAM_HOST" "\$UPSTREAM_PORT" >/dev/null 2>&1
    return \$?
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import socket, sys; s = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=0.5); s.close()' \\
      "\$UPSTREAM_HOST" "\$UPSTREAM_PORT" >/dev/null 2>&1
    return \$?
  fi
  return 1
}

if probe_upstream; then
  RPC_MODE="upstream:http://\${UPSTREAM_HOST}:\${UPSTREAM_PORT}"
else
  echo "[fast-host-rpc-bridge] upstream \${UPSTREAM_HOST}:\${UPSTREAM_PORT} unreachable at launch; starting in direct (--mode regular) fallback." >&2
  RPC_MODE="regular"
fi

export FAST_HOST_BRIDGE_UPSTREAM_PROXY="\${FAST_HOST_BRIDGE_UPSTREAM_PROXY:-upstream:http://\${UPSTREAM_HOST}:\${UPSTREAM_PORT}}"

exec "\$MITMDUMP_BIN" \\
  --mode "\$RPC_MODE" \\
  --listen-host 127.0.0.1 \\
  --listen-port 8899 \\
  --allow-hosts '^(oxygen\\.pa|robinfrontend-pa|webchannel-robinfrontend-pa)\\.googleapis\\.com(:443)?\$' \\
  -s "\$BRIDGE_SCRIPT" \\
  --set http2=true \\
  --set http3=false \\
  --set flow_detail=0 \\
  --set termlog_verbosity=error \\
  "\$@"
EOF
  chmod 755 "$launcher_path"
}

LOG_DIR="/tmp/fast-host-mcp-logs"
AUTO_ALLOW_LOG_PATH="$LOG_DIR/gemini-auto-allow.log"
RPC_BRIDGE_MODE_DESC="runtime probe (127.0.0.1:7897 -> regular fallback)"

if [[ "$INSTALL_LAUNCHAGENTS" -eq 1 ]]; then
  mkdir -p "$LAUNCH_AGENTS_DIR" "$LOG_DIR" "$BIN_DIR"
  PYTHON_BIN="$REPO_DIR/.venv/bin/python"
  SERVICE_PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$BIN_DIR"
  INSTALLED_LABELS=()

  # Retire legacy duplicate labels for core MCP server & gateway before writing canonical plists
  for legacy in com.sakura.fast-host-mcp com.fast-host-mcp com.sakura.fast-host-mcp-gateway com.fast-host-mcp-gateway; do
    bootout_and_remove_label "$legacy"
  done

  cat > "$LAUNCH_AGENTS_DIR/$LABEL_MCP.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL_MCP</string>
  <key>WorkingDirectory</key>
  <string>$REPO_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>$HOME</string>
    <key>PATH</key>
    <string>$SERVICE_PATH</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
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
    <string>--path</string>
    <string>/mcp</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>StandardOutPath</key>
  <string>/tmp/fast-host-mcp.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/fast-host-mcp.err.log</string>
</dict>
</plist>
EOF
  INSTALLED_LABELS+=("$LABEL_MCP")

  GATEWAY_MODE_FLAG="--local-only"
  if [[ "$WITH_CLOUD_MCP" -eq 1 ]]; then
    GATEWAY_MODE_FLAG="--enable-cloud-mcp"
  fi

  cat > "$LAUNCH_AGENTS_DIR/$LABEL_GATEWAY.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL_GATEWAY</string>
  <key>WorkingDirectory</key>
  <string>$REPO_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>$HOME</string>
    <key>PATH</key>
    <string>$SERVICE_PATH</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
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
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>StandardOutPath</key>
  <string>/tmp/fast-host-mcp-gateway.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/fast-host-mcp-gateway.err.log</string>
</dict>
</plist>
EOF
  INSTALLED_LABELS+=("$LABEL_GATEWAY")

  if [[ "$WITH_AUTO_ALLOW" -eq 1 && -x "$AA_APP_BIN" ]]; then
    for legacy in com.sakura.gemini-auto-allow com.fast-host-gemini-auto-allow; do
      bootout_and_remove_label "$legacy"
    done
    cat > "$LAUNCH_AGENTS_DIR/$LABEL_AUTO_ALLOW.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL_AUTO_ALLOW</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$SERVICE_PATH</string>
    <key>FAST_HOST_AUTO_ALLOW_LOG</key>
    <string>$AUTO_ALLOW_LOG_PATH</string>
  </dict>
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
  <string>$AUTO_ALLOW_LOG_PATH</string>
  <key>StandardErrorPath</key>
  <string>$AUTO_ALLOW_LOG_PATH</string>
</dict>
</plist>
EOF
    INSTALLED_LABELS+=("$LABEL_AUTO_ALLOW")
  fi

  if [[ "$WITH_PROJECT_BAR" -eq 1 && -x "$GPBAR_APP_BIN" ]]; then
    bootout_and_remove_label "com.sakura.gemini-project-bar"
    cat > "$LAUNCH_AGENTS_DIR/$LABEL_PROJECT_BAR.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL_PROJECT_BAR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>$SERVICE_PATH</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>$GPBAR_APP_BIN</string>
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
  <string>/tmp/gemini-project-bar.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/gemini-project-bar.log</string>
</dict>
</plist>
EOF
    INSTALLED_LABELS+=("$LABEL_PROJECT_BAR")
  fi

  if [[ "$WITH_RPC_BRIDGE" -eq 1 ]]; then
    MITMDUMP_BIN=""
    for candidate in "$BIN_DIR/mitmdump" "$REPO_DIR/.venv/bin/mitmdump" "$(command -v mitmdump 2>/dev/null || true)"; do
      if [[ -n "$candidate" && -x "$candidate" ]]; then
        MITMDUMP_BIN="$candidate"
        break
      fi
    done
    if [[ -n "$MITMDUMP_BIN" ]]; then
      for legacy in com.sakura.fast-host-mcp.rpc-bridge com.sakura.gemini-rpc-bridge; do
        bootout_and_remove_label "$legacy"
      done
      UPSTREAM_PROXY_HOST="${FAST_HOST_UPSTREAM_PROXY_HOST:-127.0.0.1}"
      UPSTREAM_PROXY_PORT="${FAST_HOST_UPSTREAM_PROXY_PORT:-7897}"
      RPC_BRIDGE_MODE_DESC="runtime probe (${UPSTREAM_PROXY_HOST}:${UPSTREAM_PROXY_PORT} -> regular fallback via $RPC_BRIDGE_LAUNCHER)"
      write_rpc_bridge_launcher \
        "$RPC_BRIDGE_LAUNCHER" \
        "$MITMDUMP_BIN" \
        "$REPO_DIR/gateway/gemini_rpc_bridge.py" \
        "$UPSTREAM_PROXY_HOST" \
        "$UPSTREAM_PROXY_PORT"
      cat > "$LAUNCH_AGENTS_DIR/$LABEL_RPC_BRIDGE.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL_RPC_BRIDGE</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>$HOME</string>
    <key>PATH</key>
    <string>$SERVICE_PATH</string>
    <key>PYTHONPATH</key>
    <string>$REPO_DIR</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
    <key>FAST_HOST_UPSTREAM_PROXY_HOST</key>
    <string>$UPSTREAM_PROXY_HOST</string>
    <key>FAST_HOST_UPSTREAM_PROXY_PORT</key>
    <string>$UPSTREAM_PROXY_PORT</string>
    <key>FAST_HOST_BRIDGE_UPSTREAM_PROXY</key>
    <string>upstream:http://${UPSTREAM_PROXY_HOST}:${UPSTREAM_PROXY_PORT}</string>
    <key>FAST_HOST_BRIDGE_INJECT_FEATURE_GATES</key>
    <string>161</string>
    <key>FAST_HOST_BRIDGE_STRIP_CAPS</key>
    <string>conflict</string>
    <key>FAST_HOST_BRIDGE_UNDEFER_LOCAL_MCP</key>
    <string>1</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>$RPC_BRIDGE_LAUNCHER</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>StandardOutPath</key>
  <string>/tmp/gemini-rpc-bridge.out.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/gemini-rpc-bridge.err.log</string>
</dict>
</plist>
EOF
      INSTALLED_LABELS+=("$LABEL_RPC_BRIDGE")
    else
      echo "Warning: mitmdump not found; skipping $LABEL_RPC_BRIDGE LaunchAgent." >&2
    fi
  fi

  echo "==> Loading LaunchAgents"
  for label in "${INSTALLED_LABELS[@]}"; do
    plist="$LAUNCH_AGENTS_DIR/$label.plist"
    if [[ -f "$plist" ]]; then
      launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
      launchctl bootout "gui/$UID_NUM" "$plist" 2>/dev/null || true
      launchctl bootstrap "gui/$UID_NUM" "$plist"
    fi
  done
fi

CLOUD_STATUS="disabled (local-only; pass --launchagents --with-cloud-mcp to enable)"
if [[ "$WITH_CLOUD_MCP" -eq 1 ]]; then
  CLOUD_STATUS="enabled (OAuth 2.1 on http://127.0.0.1:8789/mcp)"
fi

PROJECT_BAR_STATUS="compiled at gemini_project_bar/GeminiProjectBar.app (pass --launchagents --with-project-bar to enable)"
if [[ "$WITH_PROJECT_BAR" -eq 1 ]]; then
  PROJECT_BAR_STATUS="enabled (label: $LABEL_PROJECT_BAR, log: /tmp/gemini-project-bar.log)"
fi

AUTO_ALLOW_STATUS="compiled at gemini_auto_allow/GeminiAutoAllow.app (pass --launchagents --with-auto-allow to enable)"
if [[ "$WITH_AUTO_ALLOW" -eq 1 ]]; then
  AUTO_ALLOW_STATUS="enabled (label: $LABEL_AUTO_ALLOW, log: $AUTO_ALLOW_LOG_PATH)"
fi

RPC_BRIDGE_STATUS="disabled (pass --launchagents --with-rpc-bridge to enable)"
if [[ "$WITH_RPC_BRIDGE" -eq 1 ]]; then
  RPC_BRIDGE_STATUS="enabled (:8899, label: $LABEL_RPC_BRIDGE, mode=$RPC_BRIDGE_MODE_DESC, log: /tmp/gemini-rpc-bridge.err.log)"
fi

cat <<EOF

Done!
- Local MCP endpoint:  http://127.0.0.1:8788/mcp
- Local Dashboard:     http://127.0.0.1:8789/dashboard
- Health check:        http://127.0.0.1:8789/health
- Project sidebar:     $PROJECT_BAR_STATUS
- Gemini auto-allow:   $AUTO_ALLOW_STATUS
- Gemini RPC bridge:   $RPC_BRIDGE_STATUS
- Cloud MCP gateway:   $CLOUD_STATUS

Accessibility / System Protection Override authorization (macOS 15 / macOS 26+):
  Drag GeminiProjectBar.app and GeminiAutoAllow.app into:
  System Settings -> Privacy & Security -> Accessibility (named "系统与 App 保护覆盖" on macOS 26.4+)
EOF
