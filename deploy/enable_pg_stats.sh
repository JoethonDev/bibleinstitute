#!/usr/bin/env bash
# ============================================================================
# enable_pg_stats.sh - one-window PostgreSQL statistics enablement.
#
# Creates the read-only lms_monitor role, enables pg_stat_statements in
# shared_preload_libraries, recreates the postgres container with the approved
# Phase 4 resources, then verifies the extension and writes PG_EXPORTER_DSN
# into .compose.env for the monitoring stack.
#
# Postgres is unavailable for roughly 5-15 seconds during --apply. Run it in
# the approved night window. --check is read-only and is the default.
# ============================================================================
set -Eeuo pipefail
umask 077

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg_backup_lib.sh"

APPLY=0
CONFIRM=0
DRY_RUN=0
ROLE_NAME="lms_monitor"
EXTENSION="pg_stat_statements"

usage() {
    cat <<'USAGE'
Usage: deploy/enable_pg_stats.sh [--check|--apply --confirm-restart] [--dry-run]

Modes:
  --check              Read-only report. Default.
  --apply              Create/update the role, enable the preload library,
                       recreate postgres, create the extension, write the DSN.
  --confirm-restart    Required with --apply. Postgres is unavailable for
                       about 5-15 seconds.

Options:
  --dry-run            Print the plan without changing anything.
  -h, --help           Show this help.

The script writes PG_EXPORTER_DSN to .compose.env (mode 600). The monitoring
compose file reads it through Compose interpolation.
USAGE
}

while (($#)); do
    case "$1" in
        --check) APPLY=0 ;;
        --apply) APPLY=1 ;;
        --confirm-restart) CONFIRM=1 ;;
        --dry-run) DRY_RUN=1 ;;
        -h|--help) usage; exit 0 ;;
        *) die "Unknown option: $1 (use --help)" ;;
    esac
    shift
done

require_cmd docker
require_cmd "$PYTHON_BIN"
PG_CONTAINER="$(resolve_pg_container)"
docker exec "$PG_CONTAINER" pg_isready -U "$(env_or POSTGRES_USER lms_user)" \
    -d "$(env_or POSTGRES_DB lms_database)" >/dev/null 2>&1 \
    || die "PostgreSQL is not ready in $PG_CONTAINER."

PG_VERSION_NUM="$(psql_exec -At -c "SHOW server_version_num")"
[[ "$PG_VERSION_NUM" =~ ^18[0-9]{4}$ ]] || die "This script targets PostgreSQL 18; found $PG_VERSION_NUM."

DB_NAME="$(env_or POSTGRES_DB lms_database)"
DB_USER="$(env_or POSTGRES_USER lms_user)"
DSN_KEY="PG_EXPORTER_DSN"

role_exists() {
    [[ "$(psql_exec -At -c "SELECT 1 FROM pg_roles WHERE rolname = '$ROLE_NAME'")" == "1" ]]
}

preload_value() {
    psql_exec -At -c "SHOW shared_preload_libraries"
}

extension_exists() {
    [[ "$(psql_exec -At -c "SELECT 1 FROM pg_extension WHERE extname = '$EXTENSION'")" == "1" ]]
}

dsn_present() {
    [[ -f "$COMPOSE_ENV_FILE" ]] && grep -q "^${DSN_KEY}=." "$COMPOSE_ENV_FILE"
}

print_state() {
    info "container=$PG_CONTAINER database=$DB_NAME superuser=$DB_USER"
    if role_exists; then
        info "role $ROLE_NAME: exists"
    else
        info "role $ROLE_NAME: missing"
    fi
    info "shared_preload_libraries: $(preload_value)"
    if extension_exists; then
        info "extension $EXTENSION: installed"
    else
        info "extension $EXTENSION: not installed"
    fi
    if dsn_present; then
        info "$DSN_KEY: present in $COMPOSE_ENV_FILE"
    else
        info "$DSN_KEY: missing from $COMPOSE_ENV_FILE"
    fi
}

print_state

if [[ "$APPLY" -eq 0 || "$DRY_RUN" -eq 1 ]]; then
    info "Plan: create/update role $ROLE_NAME, enable $EXTENSION in shared_preload_libraries,"
    info "recreate postgres with the Phase 4 resources, install the extension, write $DSN_KEY."
    info "No changes were made. Use --apply --confirm-restart in the approved window."
    exit 0
fi

[[ "$CONFIRM" -eq 1 ]] || die "--apply requires --confirm-restart; Postgres will restart."
require_cmd openssl

PASSWORD="$(openssl rand -hex 24)"

info "Creating or updating the read-only role $ROLE_NAME..."
if role_exists; then
    psql_exec -c "ALTER ROLE $ROLE_NAME WITH LOGIN PASSWORD '$PASSWORD';" >/dev/null
else
    psql_exec -c "CREATE ROLE $ROLE_NAME LOGIN PASSWORD '$PASSWORD';" >/dev/null
fi
psql_exec -c "GRANT pg_monitor TO $ROLE_NAME;" >/dev/null

CURRENT_PRELOAD="$(preload_value)"
if printf '%s' "$CURRENT_PRELOAD" | tr ',' '\n' | grep -qx "$EXTENSION"; then
    NEW_PRELOAD="$CURRENT_PRELOAD"
    info "$EXTENSION is already in shared_preload_libraries."
else
    if [[ -z "$CURRENT_PRELOAD" ]]; then
        NEW_PRELOAD="$EXTENSION"
    else
        NEW_PRELOAD="${CURRENT_PRELOAD},${EXTENSION}"
    fi
    info "Setting shared_preload_libraries to: $NEW_PRELOAD"
    psql_exec -c "ALTER SYSTEM SET shared_preload_libraries = '$NEW_PRELOAD';" >/dev/null
fi

info "Recreating postgres with the approved resources (short outage)..."
COMPOSE=(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$REPO_DIR/compose.infrastructure.yml")
"${COMPOSE[@]}" up -d --force-recreate postgres >/dev/null

info "Waiting for PostgreSQL to accept connections..."
READY=0
for _ in $(seq 1 60); do
    PG_CONTAINER="$(resolve_pg_container 2>/dev/null || true)"
    if [[ -n "$PG_CONTAINER" ]] && docker exec "$PG_CONTAINER" pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
        READY=1
        break
    fi
    sleep 2
done
[[ "$READY" -eq 1 ]] || die "PostgreSQL did not become ready after the restart."

info "Creating the $EXTENSION extension..."
psql_exec -c "CREATE EXTENSION IF NOT EXISTS $EXTENSION;" >/dev/null

LOADED="$(preload_value)"
printf '%s' "$LOADED" | tr ',' '\n' | grep -qx "$EXTENSION" \
    || die "$EXTENSION is not in shared_preload_libraries after the restart: $LOADED"
psql_exec -At -c "SELECT count(*) FROM $EXTENSION;" >/dev/null \
    || die "$EXTENSION is not queryable after the restart."

DSN="postgresql://${ROLE_NAME}:${PASSWORD}@postgres:5432/${DB_NAME}?sslmode=disable"

write_env_key() {
    local file="$1" key="$2" value="$3" tmp
    [[ -f "$file" ]] || return 1
    tmp="$(mktemp)"
    awk -v key="$key" -v value="$value" '
        BEGIN { done = 0 }
        index($0, key "=") == 1 { print key "=" value; done = 1; next }
        { print }
        END { if (!done) print key "=" value }
    ' "$file" > "$tmp"
    chmod 600 "$tmp"
    # Preserve the owner when run with sudo; the app reads these files as deploy.
    chown --reference="$file" "$tmp" 2>/dev/null || true
    mv "$tmp" "$file"
}

[[ -f "$COMPOSE_ENV_FILE" ]] || die "Missing $COMPOSE_ENV_FILE; run deploy/setup_env.sh first."
write_env_key "$REPO_DIR/.env" "$DSN_KEY" "$DSN" || die "Could not update $REPO_DIR/.env."
write_env_key "$COMPOSE_ENV_FILE" "$DSN_KEY" "$DSN" || die "Could not update $COMPOSE_ENV_FILE."

info "Statistics enabled and $DSN_KEY written to .env and $COMPOSE_ENV_FILE."
info "Next: bash deploy/setup_monitoring_stack.sh"
