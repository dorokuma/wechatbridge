#!/usr/bin/env bash
# WeChatBridge upgrade script
# Usage: bash deploy/update.sh [--user | --system]
#        WECHATBRIDGE_USER=<user>            # target system user (optional, for --system)
#        WECHATBRIDGE_SERVICE=wechatbridge   # service name to restart (default: auto-detect)
set -euo pipefail

SERVICE_SCOPE="auto"

usage() {
    cat <<'EOF'
Usage: bash deploy/update.sh [--user | --system]
  --user      Restart user-level systemd units via `systemctl --user` (no sudo)
  --system    Restart system-level systemd units via `systemctl` / `sudo systemctl`
  -h, --help  Show this help message

Environment variables:
  WECHATBRIDGE_SERVICE  Specific service unit to restart (default: auto-detect)
  WECHATBRIDGE_USER     Target system user for pipx upgrade in --system mode
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --user)
            if [ "$SERVICE_SCOPE" = "system" ]; then
                echo "ERROR: cannot combine --user and --system." >&2
                exit 2
            fi
            SERVICE_SCOPE="user"
            shift
            ;;
        --system)
            if [ "$SERVICE_SCOPE" = "user" ]; then
                echo "ERROR: cannot combine --user and --system." >&2
                exit 2
            fi
            SERVICE_SCOPE="system"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: unknown option '$1'. Run with --help for usage." >&2
            exit 2
            ;;
    esac
done

# --- Helper: run a command as the target user ---
run_as_target() {
    if [ "$CURRENT_USER" != "$TARGET_USER" ]; then
        sudo -u "$TARGET_USER" -H "$@"
    else
        "$@"
    fi
}

# --- Helper: run pipx as target user ---
run_pipx() {
    run_as_target pipx "$@"
}

# --- Preflight: check pipx ---
if ! command -v pipx &>/dev/null; then
    echo "ERROR: pipx not found. Install it first:"
    echo "  Debian/Ubuntu: sudo apt install pipx"
    echo "  Other:         python3 -m pip install --user pipx && python3 -m pipx ensurepath"
    exit 1
fi

CURRENT_UID="$(id -u)"
if [ "$CURRENT_UID" -ne 0 ] && [ "$SERVICE_SCOPE" != "system" ]; then
    if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$CURRENT_UID" ]; then
        export XDG_RUNTIME_DIR="/run/user/$CURRENT_UID"
    fi
    if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -S "$XDG_RUNTIME_DIR/bus" ]; then
        export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
    fi
fi

# --- Determine target user ---
# Default: current user. When run as root (e.g. via sudo) in auto/--system mode
# and a dedicated 'wechatbridge' system user exists, default to that user instead.
if [ -n "${WECHATBRIDGE_USER:-}" ]; then
    TARGET_USER="$WECHATBRIDGE_USER"
elif [ "$SERVICE_SCOPE" != "user" ] && [ "$CURRENT_UID" -eq 0 ] && id wechatbridge &>/dev/null; then
    TARGET_USER="wechatbridge"
else
    TARGET_USER="$(whoami)"
fi
CURRENT_USER="$(whoami)"

if [ "$SERVICE_SCOPE" = "user" ] && [ "$CURRENT_USER" != "$TARGET_USER" ]; then
    echo "ERROR: --user cannot be combined with WECHATBRIDGE_USER='$TARGET_USER' (current user: '$CURRENT_USER')." >&2
    exit 2
fi

echo "Target user: $TARGET_USER"
if [ "$CURRENT_USER" != "$TARGET_USER" ]; then
    echo "(pipx will run as '$TARGET_USER'; override with WECHATBRIDGE_USER=<user>)"
fi

# --- Helper: report the recorded install source of wechatbridge-cli ---
# wechatbridge-cli may have been installed from a local path
# (e.g. `pipx install /home/alice/wechatbridge`); pipx then records that path as
# package_or_url and `pipx upgrade` is a no-op for it — local-path installs
# must be refreshed by `git pull` in the source dir followed by
# `pipx upgrade` (NOT `reinstall`, which would wipe runpip deps like PyYAML).
# Prefers `pipx list --json` (pipx >= 1.0); falls back to reading
# pipx_metadata.json directly. Never parses `pipx list` text output.
pipx_package_or_url() {
    local json src meta_file
    json="$(run_pipx list --json 2>/dev/null || true)"
    if [ -n "$json" ]; then
        src="$(printf '%s' "$json" | python3 -c 'import json,sys
try:
    data = json.load(sys.stdin)
    if not isinstance(data, dict):
        sys.exit(0)
    meta = ((data.get("venvs") or {}).get("wechatbridge-cli") or {}).get("metadata") or {}
    print((meta.get("main_package") or {}).get("package_or_url") or "")
except Exception:
    sys.exit(0)
' 2>/dev/null || true)"
        if [ -n "$src" ]; then
            printf '%s\n' "$src"
            return 0
        fi
    fi
    # Fallback: read pipx_metadata.json directly as the target user.
    local target_home
    target_home="$(eval echo "~${TARGET_USER}" 2>/dev/null || true)"
    for meta_file in \
        "${PIPX_HOME:+$PIPX_HOME/venvs/wechatbridge-cli/pipx_metadata.json}" \
        "${target_home:+$target_home/.local/share/pipx/venvs/wechatbridge-cli/pipx_metadata.json}" \
        "${target_home:+$target_home/.local/pipx/venvs/wechatbridge-cli/pipx_metadata.json}"
    do
        [ -n "$meta_file" ] || continue
        src="$(run_as_target python3 - "$meta_file" <<'PY' 2>/dev/null || true
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        data = json.load(f)
    print((data.get("main_package") or {}).get("package_or_url") or "")
except Exception:
    pass
PY
)"
        if [ -n "$src" ]; then
            printf '%s\n' "$src"
            return 0
        fi
    done
    return 0
}

# --- Upgrade (or install if not present) ---
echo "Upgrading WeChatBridge..."
if run_pipx list --short 2>/dev/null | awk '{print $1}' | grep -x "wechatbridge-cli" >/dev/null || run_pipx list 2>/dev/null | grep -E "(^|[[:space:]])package[[:space:]]+wechatbridge-cli([[:space:]]|,|$)|(^|[[:space:]])wechatbridge-cli([[:space:]]|$)" >/dev/null; then
    PKG_SRC="$(pipx_package_or_url || true)"
    if [[ "$PKG_SRC" == /* ]] || [[ "$PKG_SRC" == file://* ]]; then
        # Local-path install: pipx upgrade is a no-op for these. Refresh the
        # source checkout as the target user, then let pipx upgrade reinstall
        # from it — never silently skip and never use `pipx reinstall`
        # (which would wipe runpip-installed deps like PyYAML).
        LOCAL_DIR="${PKG_SRC#file://}"
        # Strip a trailing pip extras spec like /path[extra] — only when the
        # original path does not exist but the stripped dir does.
        if ! run_as_target test -d "$LOCAL_DIR" && [[ "$LOCAL_DIR" == *"["*"]" ]] && run_as_target test -d "${LOCAL_DIR%%\[*}"; then
            LOCAL_DIR="${LOCAL_DIR%%\[*}"
        fi
        if ! run_as_target test -d "$LOCAL_DIR"; then
            echo "ERROR: install source '$LOCAL_DIR' does not exist for user '$TARGET_USER'." >&2
            echo "       wechatbridge-cli was installed from a local path; cannot refresh it." >&2
            exit 1
        fi
        if ! run_as_target git -C "$LOCAL_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            echo "ERROR: install source '$LOCAL_DIR' is not a git repository." >&2
            echo "       wechatbridge-cli was installed from a local path; cannot refresh it." >&2
            exit 1
        fi
        echo "wechatbridge-cli was installed from local source: $LOCAL_DIR"
        echo "Refreshing local source with git pull --ff-only..."
        if ! run_as_target git -C "$LOCAL_DIR" pull --ff-only; then
            echo "ERROR: 'git pull --ff-only' failed in '$LOCAL_DIR'." >&2
            echo "       Refusing to run 'pipx upgrade' against a stale source." >&2
            exit 1
        fi
        run_pipx upgrade wechatbridge-cli
    else
        run_pipx upgrade wechatbridge-cli
    fi
else
    echo "WeChatBridge not yet installed under '$TARGET_USER'. Installing..."
    run_pipx install wechatbridge-cli
fi

# --- Print new version ---
echo "---"
run_as_target wechatbridge --version 2>/dev/null || echo "(could not determine version)"
echo "---"

# --- Helpers for systemd unit discovery ---
extract_unit_names() {
    awk '{
        u = ($1 == "●" || $1 == "*") ? $2 : $1
        if (u ~ /^wechatbridge.*\.service$/ && u !~ /@\.service$/) print u
    }' | sort -u
}

user_systemd_dir() {
    if [ -n "${XDG_CONFIG_HOME:-}" ]; then
        printf '%s/systemd/user\n' "$XDG_CONFIG_HOME"
    elif [ -n "${HOME:-}" ]; then
        printf '%s/.config/systemd/user\n' "$HOME"
    fi
}

has_user_unit_files() {
    local udir
    udir="$(user_systemd_dir)"
    [ -n "$udir" ] && compgen -G "$udir/wechatbridge*.service" >/dev/null 2>&1
}

has_system_unit_files() {
    compgen -G "/etc/systemd/system/wechatbridge*.service" >/dev/null 2>&1 || \
    compgen -G "/lib/systemd/system/wechatbridge*.service" >/dev/null 2>&1 || \
    compgen -G "/usr/lib/systemd/system/wechatbridge*.service" >/dev/null 2>&1
}

restart_units_with() {
    local mode_label="$1"
    shift
    local -a ctl_cmd=("$@")
    if [ -n "${WECHATBRIDGE_SERVICE:-}" ]; then
        echo "Restarting ${mode_label}service '$WECHATBRIDGE_SERVICE'..."
        "${ctl_cmd[@]}" restart "$WECHATBRIDGE_SERVICE" || echo "  (service not found, skipping)"
    else
        echo "Looking for ${mode_label}wechatbridge*.service units..."
        local -a units=()
        mapfile -t units < <("${ctl_cmd[@]}" list-units --all 'wechatbridge*.service' --no-legend 2>/dev/null | extract_unit_names || true)
        if [ "$mode_label" = "user " ] && [ ${#units[@]} -eq 0 ]; then
            local udir f base
            udir="$(user_systemd_dir)"
            if [ -n "$udir" ] && [ -d "$udir" ]; then
                for f in "$udir"/wechatbridge*.service "$udir"/default.target.wants/wechatbridge@*.service; do
                    [ -e "$f" ] || [ -L "$f" ] || continue
                    base="$(basename "$f")"
                    case "$base" in
                        *@.service|*snapshot*.service) ;;
                        *) units+=("$base") ;;
                    esac
                done
                if [ ${#units[@]} -gt 1 ]; then
                    mapfile -t units < <(printf '%s\n' "${units[@]}" | sort -u)
                fi
            fi
        fi
        if [ ${#units[@]} -gt 0 ]; then
            local svc
            for svc in "${units[@]}"; do
                echo "Restarting $svc..."
                "${ctl_cmd[@]}" restart "$svc" || echo "  (failed to restart $svc)"
            done
        else
            echo "  No ${mode_label}wechatbridge*.service units found."
        fi
    fi
}

# --- Restart systemd services ---
LOG_HINT="journalctl --user -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"

if command -v systemctl &>/dev/null; then
    USE_USER_SYSTEMD=0
    if [ "$SERVICE_SCOPE" = "user" ]; then
        USE_USER_SYSTEMD=1
    elif [ "$SERVICE_SCOPE" = "auto" ] && [ "$CURRENT_UID" -ne 0 ] && [ "$CURRENT_USER" = "$TARGET_USER" ]; then
        mapfile -t _PROBED_USER_UNITS < <(systemctl --user list-units --all 'wechatbridge*.service' --no-legend 2>/dev/null | extract_unit_names || true)
        if [ ${#_PROBED_USER_UNITS[@]} -gt 0 ] || has_user_unit_files; then
            USE_USER_SYSTEMD=1
        fi
    fi

    if [ "$USE_USER_SYSTEMD" -eq 1 ]; then
        restart_units_with "user " systemctl --user
        LOG_HINT="journalctl --user -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"
    elif [ "$CURRENT_UID" -eq 0 ]; then
        restart_units_with "" systemctl
        LOG_HINT="journalctl -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"
    else
        CAN_SUDO_SYSTEM=0
        if command -v sudo &>/dev/null; then
            if sudo -n true 2>/dev/null; then
                CAN_SUDO_SYSTEM=1
            elif [ -t 0 ] && { [ "$SERVICE_SCOPE" = "system" ] || has_system_unit_files; }; then
                CAN_SUDO_SYSTEM=1
            fi
        fi

        if [ "$CAN_SUDO_SYSTEM" -eq 1 ]; then
            echo "Not running as root, will use sudo for system systemctl."
            restart_units_with "" sudo systemctl
            LOG_HINT="sudo journalctl -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"
        else
            echo "No user systemd unit found and passwordless sudo is unavailable; skipping automatic service restart."
            echo "If WeChatBridge is running, restart it manually:"
            echo "  systemctl --user restart ${WECHATBRIDGE_SERVICE:-wechatbridge}"
            echo "  (or restart your foreground wechatbridge process)"
            LOG_HINT="journalctl --user -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"
        fi
    fi
else
    echo "systemctl not found. Please restart WeChatBridge manually."
fi

# --- Done ---

echo ""
echo "=== WeChatBridge upgrade complete ==="
echo "To watch logs:"
echo "  $LOG_HINT"
echo ""
echo "For multi-instance setups, replace 'wechatbridge' with the specific service name."
