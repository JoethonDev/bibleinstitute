#!/usr/bin/env bash
# Shared helpers for deploy/backup_postgres.sh and deploy/restore_postgres.sh.
# This file is sourced, never executed. Callers set `set -Eeuo pipefail`.

die() { printf '[FATAL] %s\n' "$*" >&2; exit 1; }
info() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
warn() { printf '[WARN] %s\n' "$*" >&2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_ENV_FILE="${COMPOSE_ENV_FILE:-$REPO_DIR/.compose.env}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

# Read one key from .compose.env first, then .env. An empty value falls through
# so a blank Compose line does not hide a real .env value.
read_env_setting() {
    local key="$1" file line value
    for file in "$COMPOSE_ENV_FILE" "$REPO_DIR/.env"; do
        [[ -f "$file" ]] || continue
        line="$(grep -m1 -E "^[[:space:]]*${key}[[:space:]]*=" "$file" 2>/dev/null || true)"
        [[ -n "$line" ]] || continue
        value="${line#*=}"
        value="${value%$'\r'}"
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        value="${value#\"}"; value="${value%\"}"
        value="${value#\'}"; value="${value%\'}"
        if [[ -n "$value" ]]; then
            printf '%s' "$value"
            return 0
        fi
    done
    return 1
}

# Process environment wins over files, so a one-off run can override anything.
env_or() {
    local key="$1" default="${2:-}" value
    if [[ -n "${!key:-}" ]]; then
        printf '%s' "${!key}"
        return 0
    fi
    if value="$(read_env_setting "$key")"; then
        printf '%s' "$value"
        return 0
    fi
    printf '%s' "$default"
}

resolve_path() {
    local path="$1"
    case "$path" in
        /*) printf '%s' "$path" ;;
        ./*) printf '%s/%s' "$REPO_DIR" "${path#./}" ;;
        *) printf '%s/%s' "$REPO_DIR" "$path" ;;
    esac
}

require_cmd() {
    command -v "$1" >/dev/null 2>&1 || die "Required command not found: $1"
}

# The production Postgres is discovered through the Compose service label so
# scripts do not depend on a directory name. Set BACKUP_PG_CONTAINER to pin it.
resolve_pg_container() {
    local configured candidates count
    configured="$(env_or BACKUP_PG_CONTAINER "")"
    if [[ -n "$configured" ]]; then
        docker inspect -f '{{.State.Running}}' "$configured" 2>/dev/null | grep -qx 'true' \
            || die "BACKUP_PG_CONTAINER=$configured is not a running container."
        printf '%s' "$configured"
        return 0
    fi
    candidates="$(docker ps --filter label=com.docker.compose.service=postgres --format '{{.ID}}' 2>/dev/null || true)"
    count="$(printf '%s\n' "$candidates" | grep -c . || true)"
    if [[ "$count" -eq 0 ]]; then
        die "No running postgres container found. Start the stack or set BACKUP_PG_CONTAINER."
    fi
    if [[ "$count" -gt 1 ]]; then
        die "More than one running postgres container matched. Set BACKUP_PG_CONTAINER to the production container."
    fi
    printf '%s' "$candidates"
}

# Run psql inside a container. PSQL_CONTAINER overrides PG_CONTAINER so the
# restore drill can query the restored copy instead of production.
psql_exec() {
    local container="${PSQL_CONTAINER:-${PG_CONTAINER:-}}" user db
    [[ -n "$container" ]] || die "psql_exec: no container selected."
    user="$(env_or POSTGRES_USER lms_user)"
    db="$(env_or POSTGRES_DB lms_database)"
    docker exec -i "$container" psql -U "$user" -d "$db" -v ON_ERROR_STOP=1 "$@"
}

# Tables AGENTS.md requires before and after any migration or restore. The
# query below keeps only tables that exist, so a fresh or partial schema still
# produces a usable checksum instead of failing.
BACKUP_TABLE_LIST=(
    management_system_user
    management_system_level
    management_system_academicyear
    management_system_academicyearlevel
    management_system_courseoffering
    management_system_enrollment
    management_system_lesson
    management_system_quiz
    management_system_question
    management_system_submission
    management_system_grade
    management_system_attendancerecord
    management_system_lectureprogress
    management_system_academicpayment
    management_system_telegrammessage
)

table_count_sql() {
    local list names
    list="$(printf "'%s'," "${BACKUP_TABLE_LIST[@]}")"
    list="${list%,}"
    psql_exec -At -c "
        SELECT string_agg(
            format('SELECT %L AS table_name, count(*) AS row_count FROM %I', c.relname, c.relname),
            ' UNION ALL ' ORDER BY c.relname
        )
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind = 'r'
          AND c.relname IN ($list)
    " | tr -d '\r'
}

table_counts_json() {
    local sql
    sql="$(table_count_sql)"
    if [[ -z "$sql" || "$sql" == "NULL" ]]; then
        printf '{}'
        return 0
    fi
    psql_exec -At -F '|' -c "$sql" | "$PYTHON_BIN" -c '
import json, sys
counts = {}
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    name, value = line.split("|", 1)
    counts[name] = int(value)
print(json.dumps(counts, sort_keys=True))
'
}

json_value() {
    "$PYTHON_BIN" - "$1" "$2" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    value = json.load(handle)
for part in sys.argv[2].split("."):
    if isinstance(value, list):
        value = value[int(part)]
    else:
        value = value[part]
if isinstance(value, (dict, list)):
    print(json.dumps(value, sort_keys=True))
else:
    print(value)
PY
}

# One line per backup piece: kind|date|artifact|artifact_sha256.
json_pieces() {
    "$PYTHON_BIN" - "$1" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
base = data["base"]
print("base||%s|%s" % (base.get("artifact", ""), base.get("artifact_sha256", "")))
for piece in data.get("incrementals", []):
    print("incremental|%s|%s|%s" % (
        piece.get("date", ""),
        piece.get("artifact", ""),
        piece.get("artifact_sha256", ""),
    ))
PY
}

sha256_file() {
    sha256sum "$1" | awk '{print $1}'
}

epoch_now() {
    date -u +%s
}

iso_now() {
    date -u +%Y-%m-%dT%H:%M:%SZ
}

# A one-line-at-a-time lock. flock is used when present; a mkdir lock keeps the
# scripts testable on hosts without flock (for example Git Bash).
LOCK_KIND=""
LOCK_PATH=""
acquire_lock() {
    LOCK_PATH="$1"
    mkdir -p "$(dirname "$LOCK_PATH")"
    if command -v flock >/dev/null 2>&1; then
        exec 9>"$LOCK_PATH"
        flock -n 9 || die "Another run holds $LOCK_PATH"
        LOCK_KIND="flock"
    else
        LOCK_PATH="${LOCK_PATH}.d"
        mkdir "$LOCK_PATH" 2>/dev/null || die "Another run holds $LOCK_PATH"
        LOCK_KIND="dir"
    fi
}

release_lock() {
    if [[ "$LOCK_KIND" == "flock" ]]; then
        flock -u 9 >/dev/null 2>&1 || true
    elif [[ "$LOCK_KIND" == "dir" ]]; then
        rmdir "$LOCK_PATH" >/dev/null 2>&1 || true
    fi
    LOCK_KIND=""
}

# Verify a piece against its checksum file. The file is written by sha256sum,
# so it carries both the hash and the file name.
verify_checksum_file() {
    local file="$1" checksum_file="$2"
    [[ -f "$checksum_file" ]] || die "Missing checksum file: $checksum_file"
    ( cd "$(dirname "$file")" && sha256sum -c "$(basename "$checksum_file")" --quiet ) \
        || die "Checksum mismatch for $file"
}
