#!/usr/bin/env bash
# ============================================================================
# install_backup_timer.sh - install or remove the nightly backup systemd timer.
#
# The timer is a host unit, not a Compose service: the backup script talks to
# the running postgres container through its local socket. Run this once with
# sudo after the stack is up and --check passes.
# ============================================================================
set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
RUN_GROUP="$(id -gn "$RUN_USER" 2>/dev/null || echo "$RUN_USER")"
ON_CALENDAR="*-*-* 00:00:00"
DRY_RUN=0
UNINSTALL=0
SERVICE_PATH="/etc/systemd/system/lms-pg-backup.service"
TIMER_PATH="/etc/systemd/system/lms-pg-backup.timer"

usage() {
    cat <<'USAGE'
Usage: sudo bash deploy/install_backup_timer.sh [options]

Options:
  --repo-dir DIR      Repository root. Default: the parent of this script.
  --user NAME         User that runs the backup. Default: SUDO_USER.
  --on-calendar SPEC  systemd OnCalendar value. Default: *-*-* 00:00:00.
  --dry-run           Print the units and commands only.
  --uninstall         Disable the timer and remove the unit files.
  -h, --help          Show this help.

The timer uses the host timezone. Set it to Africa/Cairo with:
  sudo timedatectl set-timezone Africa/Cairo
USAGE
}

while (($#)); do
    case "$1" in
        --repo-dir) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; REPO_DIR="$2"; shift 2 ;;
        --user) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; RUN_USER="$2"; shift 2 ;;
        --on-calendar) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; ON_CALENDAR="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1 ;;
        --uninstall) UNINSTALL=1 ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

die() { printf '[FATAL] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*"; }

REPO_DIR="$(cd "$REPO_DIR" && pwd)"
RUN_GROUP="$(id -gn "$RUN_USER" 2>/dev/null || echo "$RUN_USER")"

if [[ "$UNINSTALL" -eq 1 ]]; then
    [[ "${EUID:-$(id -u)}" -eq 0 ]] || die "Run the uninstall with sudo."
    systemctl disable --now lms-pg-backup.timer >/dev/null 2>&1 || true
    rm -f "$SERVICE_PATH" "$TIMER_PATH"
    systemctl daemon-reload
    info "Removed lms-pg-backup.timer and its service."
    exit 0
fi

[[ "${EUID:-$(id -u)}" -eq 0 ]] || die "Run the install with sudo."
[[ -f "$REPO_DIR/deploy/backup_postgres.sh" ]] || die "backup_postgres.sh not found under $REPO_DIR/deploy."
[[ -f "$REPO_DIR/.compose.env" ]] || warn ".compose.env is missing; the backup script may not find POSTGRES_* values."
id "$RUN_USER" >/dev/null 2>&1 || die "User $RUN_USER does not exist."

if ! id -nG "$RUN_USER" 2>/dev/null | tr ' ' '\n' | grep -qx docker; then
    warn "User $RUN_USER is not in the docker group; the timer cannot reach the postgres container."
fi

HOST_TZ="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
if [[ -n "$HOST_TZ" && "$HOST_TZ" != "Africa/Cairo" ]]; then
    warn "Host timezone is $HOST_TZ. The timer fires at $ON_CALENDAR in that timezone."
    warn "Run: sudo timedatectl set-timezone Africa/Cairo"
fi

RCLONE_CONFIG_PATH=""
if [[ -z "$(grep -m1 '^BACKUP_RCLONE_CONFIG=.' "$REPO_DIR/.compose.env" 2>/dev/null || true)" ]]; then
    if ! sudo -u "$RUN_USER" bash -lc 'test -f "$HOME/.config/rclone/rclone.conf"' 2>/dev/null; then
        warn "No rclone config found for $RUN_USER; configure the private R2 remote before the first run."
    fi
fi

read -r -d '' SERVICE_UNIT <<EOF || true
[Unit]
Description=LMS PostgreSQL K2 backup
Wants=docker.service
After=docker.service network-online.target
ConditionPathExists=$REPO_DIR/deploy/backup_postgres.sh

[Service]
Type=oneshot
User=$RUN_USER
Group=$RUN_GROUP
WorkingDirectory=$REPO_DIR
Environment="COMPOSE_ENV_FILE=$REPO_DIR/.compose.env"
ExecStart=/bin/bash "$REPO_DIR/deploy/backup_postgres.sh" --auto
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
TimeoutStartSec=6h
StandardOutput=journal
StandardError=journal
EOF

read -r -d '' TIMER_UNIT <<EOF || true
[Unit]
Description=Nightly LMS PostgreSQL backup

[Timer]
OnCalendar=$ON_CALENDAR
Persistent=true
RandomizedDelaySec=300
AccuracySec=1min
Unit=lms-pg-backup.service

[Install]
WantedBy=timers.target
EOF

if [[ "$DRY_RUN" -eq 1 ]]; then
    info "Dry run: would write $SERVICE_PATH"
    printf '%s\n' "$SERVICE_UNIT"
    info "Dry run: would write $TIMER_PATH"
    printf '%s\n' "$TIMER_UNIT"
    info "Dry run: would run systemctl daemon-reload && systemctl enable --now lms-pg-backup.timer"
    exit 0
fi

printf '%s\n' "$SERVICE_UNIT" > "$SERVICE_PATH"
printf '%s\n' "$TIMER_UNIT" > "$TIMER_PATH"
chmod 644 "$SERVICE_PATH" "$TIMER_PATH"
systemctl daemon-reload
systemctl enable --now lms-pg-backup.timer
info "Installed $TIMER_PATH"
systemctl list-timers lms-pg-backup.timer --no-pager || true
info "Check the first run with: systemctl status lms-pg-backup.service"
