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

CURRENT_UID="$(id -u)"
if [ "$CURRENT_UID" -ne 0 ] && [ "$SERVICE_SCOPE" != "system" ]; then
    if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$CURRENT_UID" ]; then
        export XDG_RUNTIME_DIR="/run/user/$CURRENT_UID"
    fi
    if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -S "$XDG_RUNTIME_DIR/bus" ]; then
        export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
    fi
fi

# --- Determine & validate target user and service name ---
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

if [[ ! "$TARGET_USER" =~ ^[a-zA-Z_][a-zA-Z0-9_.-]*[$]?$ ]]; then
    echo "ERROR: invalid target username '$TARGET_USER'." >&2
    exit 2
fi

if [ -n "${WECHATBRIDGE_SERVICE:-}" ] && [[ ! "$WECHATBRIDGE_SERVICE" =~ ^[A-Za-z0-9][A-Za-z0-9@._:-]*$ ]]; then
    echo "ERROR: invalid WECHATBRIDGE_SERVICE '$WECHATBRIDGE_SERVICE'." >&2
    exit 2
fi

if [ "$SERVICE_SCOPE" = "user" ] && [ "$CURRENT_USER" != "$TARGET_USER" ]; then
    echo "ERROR: --user cannot be combined with WECHATBRIDGE_USER='$TARGET_USER' (current user: '$CURRENT_USER')." >&2
    exit 2
fi

# --- Helper: resolve target user's home directory via passwd database ---
resolve_target_home() {
    if [ "$CURRENT_USER" = "$TARGET_USER" ] && [ -n "${HOME:-}" ]; then
        printf '%s\n' "$HOME"
        return 0
    fi
    python3 -c 'import pwd, sys; print(pwd.getpwnam(sys.argv[1]).pw_dir)' "$TARGET_USER" 2>/dev/null \
        || getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6 \
        || true
}

TARGET_HOME="$(resolve_target_home)"

# --- Helper: run a command as the target user with $TARGET_HOME/.local/bin in PATH ---
# Injects $TARGET_HOME/.local/bin explicitly so sudo secure_path never strips
# --user installed pipx or wechatbridge shims when running cross-user.
run_as_target() {
    local target_path="${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
    if [ -n "${TARGET_HOME:-}" ]; then
        case ":$target_path:" in
            *":$TARGET_HOME/.local/bin:"*) ;;
            *) target_path="$TARGET_HOME/.local/bin:$target_path" ;;
        esac
    fi
    if [ "$CURRENT_USER" != "$TARGET_USER" ]; then
        sudo -u "$TARGET_USER" -H env "PATH=$target_path" "$@"
    else
        PATH="$target_path" "$@"
    fi
}

# --- Helper: run pipx as target user ---
run_pipx() {
    run_as_target pipx "$@"
}

# --- Preflight: check pipx as the target user ---
if ! run_as_target sh -c 'command -v pipx >/dev/null 2>&1'; then
    echo "ERROR: pipx not found for user '$TARGET_USER'. Install it first:" >&2
    echo "  Debian/Ubuntu: sudo apt install pipx" >&2
    echo "  Other:         python3 -m pip install --user pipx && python3 -m pipx ensurepath" >&2
    exit 1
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
    target_home="$(resolve_target_home)"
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
# Excludes bare @.service templates, oneshot snapshot/backup units, and not-found phantom units.
extract_unit_names() {
    awk '{
        u = ($1 == "●" || $1 == "*") ? $2 : $1
        load = ($1 == "●" || $1 == "*") ? $3 : $2
        if (u ~ /^wechatbridge.*\.service$/ && u !~ /@\.service$/ && u !~ /(snapshot|memory-backup).*\.service$/ && load != "not-found") {
            print u
        }
    }' | sort -u
}

list_disk_service_units() {
    local unit_dir="$1"
    local wants_subdir="${2:-}"
    [ -n "$unit_dir" ] && [ -d "$unit_dir" ] || return 0
    local f base
    local -a found=()
    for f in "$unit_dir"/wechatbridge*.service ${wants_subdir:+"$unit_dir/$wants_subdir"/wechatbridge*.service}; do
        [ -e "$f" ] || [ -L "$f" ] || continue
        base="$(basename "$f")"
        case "$base" in
            *@.service|*snapshot*.service|*memory-backup*.service) ;;
            wechatbridge*.service) found+=("$base") ;;
        esac
    done
    if [ ${#found[@]} -gt 0 ]; then
        printf '%s\n' "${found[@]}" | sort -u
    fi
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
    [ -n "$udir" ] && [ -n "$(list_disk_service_units "$udir" "default.target.wants")" ]
}

list_system_disk_units() {
    {
        list_disk_service_units "/etc/systemd/system" "multi-user.target.wants"
        list_disk_service_units "/lib/systemd/system" "multi-user.target.wants"
        list_disk_service_units "/usr/lib/systemd/system" "multi-user.target.wants"
    } | sort -u
}

has_system_unit_files() {
    [ -n "$(list_system_disk_units)" ]
}

# Supports `curl ... | bash -s -- --system` where stdin (fd 0) is a pipe while
# stdout (fd 1) or the process's controlling /dev/tty is still interactive.
# Note: /dev/tty is mode 0666 even without a controlling terminal, so opening it
# in a subshell verifies an actual controlling TTY exists (ENXIO when detached).
is_interactive_tty() {
    [ -t 0 ] || [ -t 1 ] || { [ -r /dev/tty ] && ( : </dev/tty ) 2>/dev/null; }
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
        if [ ${#units[@]} -eq 0 ]; then
            if [ "$mode_label" = "user " ]; then
                local udir
                udir="$(user_systemd_dir)"
                if [ -n "$udir" ]; then
                    mapfile -t units < <(list_disk_service_units "$udir" "default.target.wants")
                fi
            else
                mapfile -t units < <(list_system_disk_units)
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
if [ "$SERVICE_SCOPE" = "system" ] || [ "$CURRENT_USER" != "$TARGET_USER" ]; then
    LOG_HINT="sudo journalctl -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"
else
    LOG_HINT="journalctl --user -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"
fi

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
            elif is_interactive_tty && { [ "$SERVICE_SCOPE" = "system" ] || has_system_unit_files; }; then
                CAN_SUDO_SYSTEM=1
            fi
        fi

        if [ "$CAN_SUDO_SYSTEM" -eq 1 ]; then
            echo "Not running as root, will use sudo for system systemctl."
            restart_units_with "" sudo systemctl
            LOG_HINT="sudo journalctl -u ${WECHATBRIDGE_SERVICE:-wechatbridge} -f"
        elif [ "$SERVICE_SCOPE" = "system" ] || [ "$CURRENT_USER" != "$TARGET_USER" ] || has_system_unit_files; then
            echo "Passwordless sudo is unavailable in non-interactive mode; skipping automatic system service restart."
            echo "Restart the system service manually:"
            echo "  sudo systemctl restart ${WECHATBRIDGE_SERVICE:-wechatbridge}"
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
