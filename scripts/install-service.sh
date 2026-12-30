#!/usr/bin/env bash
# ==============================================================================
#  odoo-mcp — systemd user service installer
#
#  Usage:
#    ./scripts/install-service.sh                  # install + start service "odoo-mcp"
#    ./scripts/install-service.sh -n odoo-mcp-prod # custom service name
#    ./scripts/install-service.sh --print          # show the unit file, change nothing
#    ./scripts/install-service.sh --no-start       # install + enable, do not start now
#    ./scripts/install-service.sh --uninstall      # stop, disable and remove the unit
#
#  Options:
#    -n, --name NAME      service name (default: odoo-mcp)
#    -d, --dir DIR        working dir (default: auto — the odoo-mcp checkout
#                         this script lives in)
#    -e, --env-file FILE  env file (default: auto — <dir>/.env when it exists)
#        --uv PATH        uv binary (default: auto-detected)
#        --print          print the generated unit and exit
#        --no-start       enable only; start it yourself later
#        --uninstall      remove the service
#    -h, --help           this help
#
#  Run it as the user that should own the service — not with sudo.
# ==============================================================================
set -eu

NAME="odoo-mcp"
WORKDIR=""
ENV_FILE=""
UV_BIN=""
ACTION="install"
START=1

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
info() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }

usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
    case "$1" in
        -n|--name) [ $# -ge 2 ] || die "$1 needs a value"; NAME="$2"; shift 2 ;;
        -d|--dir) [ $# -ge 2 ] || die "$1 needs a value"; WORKDIR="$2"; shift 2 ;;
        -e|--env-file) [ $# -ge 2 ] || die "$1 needs a value"; ENV_FILE="$2"; shift 2 ;;
        --uv) [ $# -ge 2 ] || die "$1 needs a value"; UV_BIN="$2"; shift 2 ;;
        --print) ACTION="print"; shift ;;
        --no-start) START=0; shift ;;
        --uninstall) ACTION="uninstall"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (see --help)" ;;
    esac
done

NAME="${NAME%.service}"
case "$NAME" in
    ''|*[!A-Za-z0-9_.@-]*) die "invalid service name '$NAME' (use letters, digits, _ . @ -)" ;;
esac
[ "$(id -u)" -ne 0 ] || die "run this as the service user, not as root / sudo"

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_FILE="$UNIT_DIR/$NAME.service"

# systemctl --user needs the user bus; over plain SSH this is often unset.
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$(id -u)" ]; then
    export XDG_RUNTIME_DIR="/run/user/$(id -u)"
fi
sysctl_user() { systemctl --user "$@"; }

# ------------------------------------------------------------------ uninstall
if [ "$ACTION" = "uninstall" ]; then
    [ -f "$UNIT_FILE" ] || die "no unit at $UNIT_FILE"
    sysctl_user disable --now "$NAME.service" || warn "could not stop/disable $NAME"
    rm -f "$UNIT_FILE"
    sysctl_user daemon-reload || true
    info "removed $UNIT_FILE"
    exit 0
fi

# ------------------------------------------------------- detect: working dir
is_checkout() {
    [ -f "$1/pyproject.toml" ] && grep -q '^name = "odoo-mcp"' "$1/pyproject.toml"
}
if [ -z "$WORKDIR" ]; then
    src="$0"
    while [ -L "$src" ]; do
        link="$(readlink "$src")"
        case "$link" in /*) src="$link" ;; *) src="$(dirname "$src")/$link" ;; esac
    done
    # Walk up from the script's folder to the checkout root.
    WORKDIR="$(cd "$(dirname "$src")" && pwd -P)"
    while [ "$WORKDIR" != "/" ] && ! is_checkout "$WORKDIR"; do
        WORKDIR="$(dirname "$WORKDIR")"
    done
fi
WORKDIR="$(cd "$WORKDIR" 2>/dev/null && pwd -P)" || die "working dir not found"
is_checkout "$WORKDIR" \
    || die "$WORKDIR is not an odoo-mcp checkout (no matching pyproject.toml); use --dir"

# --------------------------------------------------------- detect: env file
if [ -z "$ENV_FILE" ] && [ -f "$WORKDIR/.env" ]; then
    ENV_FILE="$WORKDIR/.env"
fi
if [ -n "$ENV_FILE" ]; then
    [ -f "$ENV_FILE" ] || die "env file not found: $ENV_FILE"
    ENV_FILE="$(cd "$(dirname "$ENV_FILE")" && pwd -P)/$(basename "$ENV_FILE")"
fi

# --------------------------------------------------------------- detect: uv
# systemd does not load the shell profile, so ExecStart needs the real binary:
# a pyenv/asdf shim would fail there.
detect_uv() {
    found="$(command -v uv 2>/dev/null || true)"
    case "$found" in
        */shims/*)
            real=""
            if command -v pyenv >/dev/null 2>&1; then
                real="$(pyenv which uv 2>/dev/null || true)"
            fi
            found="$real"
            ;;
    esac
    if [ -n "$found" ] && [ -x "$found" ]; then
        printf '%s\n' "$found"
        return 0
    fi
    for candidate in \
        "$HOME/.local/bin/uv" \
        "$HOME/.cargo/bin/uv" \
        "$HOME"/.pyenv/versions/*/bin/uv \
        /usr/local/bin/uv \
        /usr/bin/uv; do
        if [ -x "$candidate" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}
if [ -z "$UV_BIN" ]; then
    UV_BIN="$(detect_uv)" || die "uv not found; install it or pass --uv /path/to/uv"
fi
[ -x "$UV_BIN" ] || die "uv is not executable: $UV_BIN"
case "$UV_BIN" in /*) ;; *) UV_BIN="$(cd "$(dirname "$UV_BIN")" && pwd -P)/$(basename "$UV_BIN")" ;; esac

# ------------------------------------------------------------- build the unit
# Quote each argument the systemd way ("..." with \ and " escaped, % doubled).
sd_quote() {
    printf '"%s"' "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/%/%%/g')"
}
case "$WORKDIR" in
    *'
'*) die "working dir contains a newline" ;;
esac

EXEC_START="$(sd_quote "$UV_BIN") run --no-dev"
if [ -n "$ENV_FILE" ]; then
    EXEC_START="$EXEC_START --env-file $(sd_quote "$ENV_FILE")"
fi
EXEC_START="$EXEC_START odoo-mcp"

unit_content() {
    cat <<EOF
[Unit]
Description=Odoo MCP server ($NAME)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$(printf '%s' "$WORKDIR" | sed 's/%/%%/g')
ExecStart=$EXEC_START
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
}

if [ "$ACTION" = "print" ]; then
    info "# $UNIT_FILE"
    unit_content
    exit 0
fi

# ------------------------------------------------------------------- install
command -v systemctl >/dev/null 2>&1 || die "systemctl not found"
sysctl_user show-environment >/dev/null 2>&1 \
    || die "cannot reach the systemd user instance (try: export XDG_RUNTIME_DIR=/run/user/$(id -u))"

info "service     : $NAME"
info "working dir : $WORKDIR"
info "env file    : ${ENV_FILE:-<none>}"
info "exec start  : $EXEC_START"

mkdir -p "$UNIT_DIR"
if [ -f "$UNIT_FILE" ]; then
    cp -p "$UNIT_FILE" "$UNIT_FILE.bak"
    info "existing unit backed up to $UNIT_FILE.bak"
fi
unit_content > "$UNIT_FILE"
info "wrote $UNIT_FILE"

sysctl_user daemon-reload
sysctl_user enable "$NAME.service"

# Without linger the service stops at logout and does not start at boot.
if [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || true)" != "yes" ]; then
    if loginctl enable-linger "$(id -un)" 2>/dev/null; then
        info "linger enabled for $(id -un)"
    else
        warn "linger is off — the service stops when you log out and will not start at boot."
        warn "enable it with: sudo loginctl enable-linger $(id -un)"
    fi
fi

# Do not start on top of a server that is already running (e.g. in screen).
port_busy() {
    [ -n "$ENV_FILE" ] || return 1
    port="$(sed -n 's/^[[:space:]]*MCP_HTTP_PORT=//p' "$ENV_FILE" | tail -1 | tr -d "\"' \r")"
    case "$port" in ''|*[!0-9]*) return 1 ;; esac
    command -v ss >/dev/null 2>&1 || return 1
    ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":$port\$" || return 1
    BUSY_PORT="$port"
    return 0
}

if [ "$START" -eq 0 ]; then
    info "enabled, not started. Start it with: systemctl --user start $NAME"
elif sysctl_user is-active --quiet "$NAME.service"; then
    sysctl_user restart "$NAME.service"
    info "restarted $NAME"
elif port_busy; then
    warn "port $BUSY_PORT is already in use — another odoo-mcp is probably running."
    warn "stop it first, then run: systemctl --user start $NAME"
else
    sysctl_user start "$NAME.service"
    sleep 2
    if sysctl_user is-active --quiet "$NAME.service"; then
        info "started $NAME"
    else
        warn "$NAME did not stay up — see: journalctl --user -u $NAME -n 50"
        exit 1
    fi
fi

info ""
info "status  : systemctl --user status $NAME"
info "logs    : journalctl --user -u $NAME -f"
info "restart : systemctl --user restart $NAME"
