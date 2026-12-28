#!/usr/bin/env bash
set -euo pipefail

RUN_TEST=0
FORCE_RESTART=0
NO_RESTART=0
for arg in "$@"; do
    case "${arg}" in
        --test) RUN_TEST=1 ;;
        --restart) FORCE_RESTART=1 ;;
        --no-restart) NO_RESTART=1 ;;
        -h|--help)
            echo "Usage: $(basename "$0") [--test] [--restart] [--no-restart]"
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

    local tmp_dir p12_pass
    tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/fast-host-codesign.XXXXXX")"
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

    echo "Creating persistent local self-signed code-signing cert '${cert_name}' in login keychain..." >&2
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

    found="$(find_matching_identity_hash "$valid_ids" "\"${LOCAL_DEV_CERT_NAME}\"")"
    if [[ -z "$found" ]]; then
        found="$(find_matching_identity_hash "$all_ids" "\"${LOCAL_DEV_CERT_NAME}\"")"
    fi
    if [[ -n "$found" ]]; then
        printf '%s\n' "$found"
        return 0
    fi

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
        echo "Signing ${target} with identity ${identity} (id=${identifier})..."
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

    echo "Designated Requirement for ${target}:"
    codesign -dv -r- "${target}" 2>&1 | grep -E '^(Executable|Identifier|Authority|TeamIdentifier|Signature|designated =>)' || codesign -dv -r- "${target}" 2>&1
}

SIGN_IDENTITY="$(resolve_codesign_identity)"
sign_and_verify_target "${APP_DIR}" "${AGENT_LABEL}" "${SIGN_IDENTITY}"
sign_and_verify_target "${OUT}" "${AGENT_LABEL}" "${SIGN_IDENTITY}"
echo "Built successfully: ${OUT} and ${APP_DIR}"

if [[ "${RUN_TEST}" -eq 1 ]]; then
    echo "Running self-tests: ${OUT} --self-test"
    "${OUT}" --self-test
fi

if [[ "${NO_RESTART}" -eq 1 ]]; then
    exit 0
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
