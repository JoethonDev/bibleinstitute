#!/usr/bin/env bash
# ============================================================================
# setup_monitoring_stack.sh - prepare and start the lightweight monitoring
# stack (VictoriaMetrics, VictoriaLogs, vmalert, alertmanager, Alloy,
# postgres_exporter, redis_exporter, cAdvisor). No Grafana.
#
# The script generates an Alertmanager route from the credentials already in
# .env:
#   - ALERT_TELEGRAM_BOT_TOKEN + ALERT_TELEGRAM_CHAT_ID -> Telegram
#   - ALERT_EMAIL_TO + SMTP credentials                 -> email
# Both can be enabled together. With neither, alerts remain visible in
# Alertmanager but are not delivered; the script warns.
#
# Run deploy/enable_pg_stats.sh first so PG_EXPORTER_DSN exists.
# ============================================================================
set -Eeuo pipefail
umask 077

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg_backup_lib.sh"

MODE="start"

usage() {
    cat <<'USAGE'
Usage: deploy/setup_monitoring_stack.sh [--check|--dry-run|--down]

Modes:
  --check     Validate credentials, PG_EXPORTER_DSN and compose config. No start.
  --dry-run   Print the generated Alertmanager route and commands. No writes.
  --down      Stop the monitoring stack (data bind mounts are kept).
  (default)   Generate the route and start the stack.

Environment (read from .compose.env, then .env; shell values win):
  LMS_RUNTIME_DIR, PG_EXPORTER_DSN, ALERT_EMAIL_TO, ALERT_EMAIL_FROM,
  DJANGO_EMAIL_HOST, DJANGO_EMAIL_PORT, DJANGO_EMAIL_USE_TLS,
  DJANGO_EMAIL_HOST_USER, DJANGO_EMAIL_HOST_PASSWORD,
  ALERT_TELEGRAM_BOT_TOKEN, ALERT_TELEGRAM_CHAT_ID.

Loopback ports exposed for SSH tunnels:
  8428 VictoriaMetrics/VMUI, 9428 VictoriaLogs UI, 9093 Alertmanager,
  12345 Alloy UI.
USAGE
}

while (($#)); do
    case "$1" in
        --check) MODE="check" ;;
        --dry-run) MODE="dry-run" ;;
        --down) MODE="down" ;;
        -h|--help) usage; exit 0 ;;
        *) die "Unknown option: $1 (use --help)" ;;
    esac
    shift
done

require_cmd docker
RUNTIME_DIR="$(resolve_path "$(env_or LMS_RUNTIME_DIR ./runtime)")"
MON_DIR="$RUNTIME_DIR/monitoring"
COMPOSE_ENV_FILE="${COMPOSE_ENV_FILE:-$REPO_DIR/.compose.env}"
COMPOSE=(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$REPO_DIR/compose.monitoring.yml")

DSN="$(env_or PG_EXPORTER_DSN "")"
EMAIL_TO="$(env_or ALERT_EMAIL_TO "")"
EMAIL_FROM="$(env_or ALERT_EMAIL_FROM "noreply@bibleinstitute-eg.org")"
SMTP_HOST="$(env_or DJANGO_EMAIL_HOST "smtp-pulse.com")"
SMTP_PORT="$(env_or DJANGO_EMAIL_PORT "587")"
SMTP_USER="$(env_or DJANGO_EMAIL_HOST_USER "")"
SMTP_PASS="$(env_or DJANGO_EMAIL_HOST_PASSWORD "")"
SMTP_TLS_RAW="$(env_or DJANGO_EMAIL_USE_TLS "True")"
TELEGRAM_TOKEN="$(env_or ALERT_TELEGRAM_BOT_TOKEN "")"
TELEGRAM_CHAT="$(env_or ALERT_TELEGRAM_CHAT_ID "")"

case "$SMTP_TLS_RAW" in
    False|false|0|no|NO) SMTP_REQUIRE_TLS="false" ;;
    *) SMTP_REQUIRE_TLS="true" ;;
esac

EMAIL_ENABLED=0
if [[ -n "$EMAIL_TO" && -n "$SMTP_USER" && -n "$SMTP_PASS" ]]; then
    EMAIL_ENABLED=1
fi
TELEGRAM_ENABLED=0
if [[ -n "$TELEGRAM_TOKEN" && -n "$TELEGRAM_CHAT" ]]; then
    TELEGRAM_ENABLED=1
fi

yaml_quote() {
    # Single-quoted YAML scalar: double any embedded single quote.
    printf "%s" "${1//\'/\'\'}"
}

generate_alertmanager() {
    local target="$1"
    {
        if [[ "$EMAIL_ENABLED" -eq 1 ]]; then
            cat <<YAML
global:
  smtp_smarthost: '$(yaml_quote "$SMTP_HOST"):$(yaml_quote "$SMTP_PORT")'
  smtp_from: '$(yaml_quote "$EMAIL_FROM")'
  smtp_auth_username: '$(yaml_quote "$SMTP_USER")'
  smtp_auth_password: '$(yaml_quote "$SMTP_PASS")'
  smtp_require_tls: ${SMTP_REQUIRE_TLS}

YAML
        fi
        cat <<'YAML'
route:
  receiver: lms
  group_by: ['alertname']
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  routes:
    - matchers: ['alertname="LmsBackupWatchdog"']
      receiver: lms
      repeat_interval: 168h

receivers:
  - name: lms
YAML
        if [[ "$EMAIL_ENABLED" -eq 1 ]]; then
            cat <<YAML
    email_configs:
      - to: '$(yaml_quote "$EMAIL_TO")'
        send_resolved: true
YAML
        fi
        if [[ "$TELEGRAM_ENABLED" -eq 1 ]]; then
            cat <<YAML
    telegram_configs:
      - bot_token: '$(yaml_quote "$TELEGRAM_TOKEN")'
        chat_id: ${TELEGRAM_CHAT}
        parse_mode: 'HTML'
        send_resolved: true
YAML
        fi
        if [[ "$EMAIL_ENABLED" -eq 0 && "$TELEGRAM_ENABLED" -eq 0 ]]; then
            cat <<'YAML'
    # No delivery route is configured. Alerts are evaluated and visible in the
    # Alertmanager UI, but no message leaves the host.
YAML
        fi
    } > "$target"
}

generate_alertmanager_env() {
    local target="$1"
    {
        if [[ "$EMAIL_ENABLED" -eq 1 ]]; then
            printf 'ALERT_EMAIL_TO=%s\n' "$EMAIL_TO"
            printf 'ALERT_EMAIL_FROM=%s\n' "$EMAIL_FROM"
            printf 'ALERT_SMTP_HOST=%s\n' "$SMTP_HOST"
            printf 'ALERT_SMTP_PORT=%s\n' "$SMTP_PORT"
            printf 'ALERT_SMTP_USER=%s\n' "$SMTP_USER"
            printf 'ALERT_SMTP_PASS=%s\n' "$SMTP_PASS"
            printf 'ALERT_SMTP_REQUIRE_TLS=%s\n' "$SMTP_REQUIRE_TLS"
        fi
        if [[ "$TELEGRAM_ENABLED" -eq 1 ]]; then
            printf 'ALERT_TELEGRAM_BOT_TOKEN=%s\n' "$TELEGRAM_TOKEN"
            printf 'ALERT_TELEGRAM_CHAT_ID=%s\n' "$TELEGRAM_CHAT"
        fi
    } > "$target"
    chmod 600 "$target"
}

report_routes() {
    if [[ "$EMAIL_ENABLED" -eq 1 ]]; then
        info "email alerts: $EMAIL_TO via $SMTP_HOST:$SMTP_PORT"
    else
        info "email alerts: disabled (ALERT_EMAIL_TO and SMTP user/password are required)"
    fi
    if [[ "$TELEGRAM_ENABLED" -eq 1 ]]; then
        info "telegram alerts: chat $TELEGRAM_CHAT"
    else
        info "telegram alerts: disabled (ALERT_TELEGRAM_BOT_TOKEN and ALERT_TELEGRAM_CHAT_ID are required)"
    fi
    if [[ "$EMAIL_ENABLED" -eq 0 && "$TELEGRAM_ENABLED" -eq 0 ]]; then
        warn "No alert delivery route is configured. The stack will run, but alerts will not leave the host."
    fi
}

if [[ -z "$DSN" ]]; then
    warn "PG_EXPORTER_DSN is missing. Run deploy/enable_pg_stats.sh --apply --confirm-restart first."
    if [[ "$MODE" == "start" ]]; then
        die "Refusing to start without PG_EXPORTER_DSN."
    fi
fi

if [[ "$MODE" == "down" ]]; then
    "${COMPOSE[@]}" down
    info "Monitoring stack stopped; data under $MON_DIR is preserved."
    exit 0
fi

if [[ "$MODE" == "check" ]]; then
    report_routes
    [[ -f "$MON_DIR/alertmanager.yml" ]] && info "alertmanager.yml: present" || info "alertmanager.yml: not generated yet"
    [[ -f "$MON_DIR/alertmanager.env" ]] && info "alertmanager.env: present" || info "alertmanager.env: not generated yet"
    "${COMPOSE[@]}" config --quiet
    info "Compose config is valid."
    exit 0
fi

if [[ "$MODE" == "dry-run" ]]; then
    TMP="$(mktemp)"
    generate_alertmanager "$TMP"
    info "Generated Alertmanager route (secrets redacted):"
    sed -E "s/^([[:space:]]*(smtp_auth_password|bot_token):).*/\1 '<redacted>'/" "$TMP"
    rm -f "$TMP"
    report_routes
    info "Would create $MON_DIR and start compose.monitoring.yml."
    exit 0
fi

mkdir -p \
    "$MON_DIR/victoria-metrics" \
    "$MON_DIR/victoria-logs" \
    "$MON_DIR/alertmanager" \
    "$MON_DIR/alloy"
chmod 700 "$MON_DIR"

generate_alertmanager "$MON_DIR/alertmanager.yml"
chmod 600 "$MON_DIR/alertmanager.yml"
generate_alertmanager_env "$MON_DIR/alertmanager.env"
report_routes

info "Starting the monitoring stack..."
"${COMPOSE[@]}" up -d
info "Monitoring stack started."
cat <<EOF

Reach the UIs over SSH tunnels (ports are bound to 127.0.0.1):
  ssh -L 8428:127.0.0.1:8428 -L 9428:127.0.0.1:9428 -L 9093:127.0.0.1:9093 -L 12345:127.0.0.1:12345 user@host
  Metrics:     http://127.0.0.1:8428/vmui
  Logs:        http://127.0.0.1:9428/select/vmui
  Alertmanager http://127.0.0.1:9093
  Alloy UI:    http://127.0.0.1:12345
EOF
