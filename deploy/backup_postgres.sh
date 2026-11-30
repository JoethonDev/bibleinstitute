#!/usr/bin/env bash
# ============================================================================
# backup_postgres.sh - PostgreSQL 18 K2 backup chain (weekly full, daily
# incremental) written locally and uploaded encrypted to a private R2 bucket.
#
# Design notes:
# - The backup runs inside the running postgres container through its local
#   socket. No replication role and no pg_hba change are required.
# - Weekly full: every Friday 00:00 Africa/Cairo (or --full).
# - Daily incremental: Saturday to Thursday (or --incremental), built from the
#   previous piece's backup_manifest. PostgreSQL 18 requires summarize_wal=on;
#   run --init once after the container exists.
# - Every chain is combined and verified with pg_verifybackup before it is
#   marked complete, so a broken parent is caught the same night.
# - Local retention: 2 complete chains. Remote retention: 2 complete chains.
#   Incomplete chains older than 3 days are removed only after a new chain is
#   verified, so a failure cannot silently delete the last good copy.
# - The script never deletes the live database or its volume.
#
# Run --help for options.
# ============================================================================
set -Eeuo pipefail
umask 077

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg_backup_lib.sh"

MODE="auto"
DO_INIT=0
DO_CHECK=0
DRY_RUN=0
NO_UPLOAD=0
NO_ENCRYPT=0
FORCE=0

usage() {
    cat <<'USAGE'
Usage: deploy/backup_postgres.sh [--auto|--full|--incremental] [options]

Modes:
  --auto          Friday full, other days incremental, with a forced full when
                  no chain exists or the current chain is 7 days old. Default.
  --full          Start a new weekly chain.
  --incremental   Add today's incremental to the latest complete chain.

Options:
  --init          Enable summarize_wal, create the backup directories and
                  validate/create the remote bucket, then exit. Run once.
  --check         Validate prerequisites, space and remote access. No backup.
  --dry-run       Print the plan without writing anything.
  --no-upload     Keep the chain local only. For drills; warns loudly.
  --no-encrypt    Upload the compressed .tar.zst directly without age.
                  This is the default when BACKUP_AGE_PUBLIC_KEY is empty.
  --force         Allow a second full or incremental on the same day.
  -h, --help      Show this help.

Environment (read from .compose.env, then .env; shell values win):
  POSTGRES_USER, POSTGRES_DB, BACKUP_PG_CONTAINER (optional)
  BACKUP_ROOT                 default ./runtime/backups
  BACKUP_KEEP_CHAINS          default 2
  BACKUP_METRICS_FILE         default ./runtime/metrics/backup.prom
  BACKUP_R2_BUCKET            default lms-pg-backups
  BACKUP_RCLONE_REMOTE        default r2
  BACKUP_RCLONE_CONFIG        optional rclone config path
  BACKUP_AGE_PUBLIC_KEY       optional age recipient; empty means unencrypted upload
  BACKUP_PG_IMAGE             default postgres:18
  BACKUP_TIMEZONE             default Africa/Cairo
  BACKUP_ZSTD_LEVEL           default 19
  BACKUP_ZSTD_THREADS         default 2
  BACKUP_KEEP_DAYS            incomplete-chain cleanup age, default 3

Layout under BACKUP_ROOT/pg18/chains/<chain_id>/:
  base/                 plain full backup (backup_manifest inside)
  incr_<date>/          plain incremental
  base.tar.zst          upload artifact (or .tar.zst.age with encryption)
  incr_<date>.tar.zst
  chain.json            ordered chain metadata and row-count ranges
USAGE
}

while (($#)); do
    case "$1" in
        --auto) MODE="auto" ;;
        --full) MODE="full" ;;
        --incremental) MODE="incremental" ;;
        --init) DO_INIT=1 ;;
        --check) DO_CHECK=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --no-upload) NO_UPLOAD=1 ;;
        --no-encrypt) NO_ENCRYPT=1 ;;
        --force) FORCE=1 ;;
        -h|--help) usage; exit 0 ;;
        *) die "Unknown option: $1 (use --help)" ;;
    esac
    shift
done

require_cmd docker
require_cmd "$PYTHON_BIN"
require_cmd date
require_cmd awk
require_cmd tar
require_cmd sha256sum

export TZ="${BACKUP_TIMEZONE:-$(env_or BACKUP_TIMEZONE Africa/Cairo)}"

BACKUP_ROOT="$(resolve_path "$(env_or BACKUP_ROOT ./runtime/backups)")"
CHAIN_ROOT="$BACKUP_ROOT/pg18/chains"
VERIFY_ROOT="$BACKUP_ROOT/.verify"
METRICS_FILE="$(resolve_path "$(env_or BACKUP_METRICS_FILE ./runtime/metrics/backup.prom)")"
KEEP_CHAINS="$(env_or BACKUP_KEEP_CHAINS 2)"
KEEP_DAYS="$(env_or BACKUP_KEEP_DAYS 3)"
PG_IMAGE="$(env_or BACKUP_PG_IMAGE postgres:18)"
R2_BUCKET="$(env_or BACKUP_R2_BUCKET lms-pg-backups)"
RCLONE_REMOTE="$(env_or BACKUP_RCLONE_REMOTE r2)"
RCLONE_CONFIG="$(env_or BACKUP_RCLONE_CONFIG "")"
PUSH_URL="$(env_or BACKUP_PUSH_URL "")"
AGE_PUBLIC_KEY="$(env_or BACKUP_AGE_PUBLIC_KEY "")"
if [[ -z "$AGE_PUBLIC_KEY" ]]; then
    NO_ENCRYPT=1
fi
ARTIFACT_SUFFIX=".tar.zst"
[[ "$NO_ENCRYPT" -eq 0 ]] && ARTIFACT_SUFFIX=".tar.zst.age"
ZSTD_LEVEL="$(env_or BACKUP_ZSTD_LEVEL 19)"
ZSTD_THREADS="$(env_or BACKUP_ZSTD_THREADS 2)"
DB_USER="$(env_or POSTGRES_USER lms_user)"
DB_NAME="$(env_or POSTGRES_DB lms_database)"

[[ "$KEEP_CHAINS" =~ ^[0-9]+$ ]] && (( KEEP_CHAINS >= 1 )) \
    || die "BACKUP_KEEP_CHAINS must be a positive integer."
[[ "$KEEP_DAYS" =~ ^[0-9]+$ ]] || die "BACKUP_KEEP_DAYS must be a nonnegative integer."

RCLONE_ARGS=()
if [[ -n "$RCLONE_CONFIG" ]]; then
    RCLONE_ARGS+=(--config "$RCLONE_CONFIG")
fi

PG_CONTAINER=""
PG_TMP=""
STARTED=0
START_EPOCH="$(epoch_now)"
PLAN_MODE=""
CHAIN_ID=""
CHAIN_DIR=""
CHAIN_JSON=""
TARGET_DIR=""
TARGET_KIND=""
TARGET_BYTES=0
REMOTE_UPLOADED=0

cleanup() {
    local rc=$?
    trap - EXIT
    if [[ -n "${PG_CONTAINER:-}" && -n "${PG_TMP:-}" ]]; then
        docker exec "$PG_CONTAINER" rm -rf "$PG_TMP" "${PG_TMP}.parent.manifest" \
            >/dev/null 2>&1 || true
    fi
    if [[ "${STARTED:-0}" -eq 1 && "$rc" -ne 0 ]]; then
        write_metrics failure || true
    fi
    release_lock
    exit "$rc"
}
trap cleanup EXIT

write_metrics() {
    local state="$1"
    local type="${2:-none}"
    local bytes="${3:-0}"
    local duration="${4:-0}"
    local chain="${5:-}"
    local remote="${6:-0}"
    local dir tmp last_success now
    [[ -n "$METRICS_FILE" ]] || return 0
    dir="$(dirname "$METRICS_FILE")"
    mkdir -p "$dir"
    last_success=0
    if [[ -f "$METRICS_FILE" ]]; then
        last_success="$(awk '$1 == "lms_pg_backup_last_success_timestamp" {print $2}' "$METRICS_FILE" | tail -n1)"
        last_success="${last_success:-0}"
    fi
    now="$(epoch_now)"
    tmp="${METRICS_FILE}.$$"
    if [[ "$state" == "success" ]]; then
        cat >"$tmp" <<EOF
# HELP lms_pg_backup_last_success_timestamp Unix time of the last verified backup.
# TYPE lms_pg_backup_last_success_timestamp gauge
lms_pg_backup_last_success_timestamp $now
# HELP lms_pg_backup_last_failure_timestamp Unix time of the last failed run, 0 after a success.
# TYPE lms_pg_backup_last_failure_timestamp gauge
lms_pg_backup_last_failure_timestamp 0
# HELP lms_pg_backup_last_type Last succeeded backup type.
# TYPE lms_pg_backup_last_type gauge
lms_pg_backup_last_type{type="$type"} 1
# HELP lms_pg_backup_bytes Size of the last backup piece in bytes.
# TYPE lms_pg_backup_bytes gauge
lms_pg_backup_bytes $bytes
# HELP lms_pg_backup_duration_seconds Duration of the last successful run.
# TYPE lms_pg_backup_duration_seconds gauge
lms_pg_backup_duration_seconds $duration
# HELP lms_pg_backup_remote_uploaded Whether the last run reached the remote bucket.
# TYPE lms_pg_backup_remote_uploaded gauge
lms_pg_backup_remote_uploaded $remote
# HELP lms_pg_backup_chain_info Active chain marker.
# TYPE lms_pg_backup_chain_info gauge
lms_pg_backup_chain_info{chain="$chain"} 1
EOF
    else
        cat >"$tmp" <<EOF
# HELP lms_pg_backup_last_success_timestamp Unix time of the last verified backup.
# TYPE lms_pg_backup_last_success_timestamp gauge
lms_pg_backup_last_success_timestamp ${last_success:-0}
# HELP lms_pg_backup_last_failure_timestamp Unix time of the last failed run.
# TYPE lms_pg_backup_last_failure_timestamp gauge
lms_pg_backup_last_failure_timestamp $now
# HELP lms_pg_backup_remote_uploaded Whether the last run reached the remote bucket.
# TYPE lms_pg_backup_remote_uploaded gauge
lms_pg_backup_remote_uploaded 0
EOF
    fi
    mv "$tmp" "$METRICS_FILE"
    if [[ -n "${PUSH_URL:-}" ]] && command -v curl >/dev/null 2>&1; then
        curl -fsS --max-time 5 -X POST "$PUSH_URL" --data-binary "@$METRICS_FILE" >/dev/null 2>&1 \
            || warn "Could not push backup metrics to $PUSH_URL."
    fi
}

require_upload_tools() {
    [[ "$NO_UPLOAD" -eq 1 ]] && return 0
    require_cmd rclone
    require_cmd zstd
    if [[ "$NO_ENCRYPT" -eq 1 ]]; then
        warn "Encryption is disabled; backup artifacts are uploaded as plain .tar.zst."
        return 0
    fi
    require_cmd age
    [[ -n "$AGE_PUBLIC_KEY" ]] || die "BACKUP_AGE_PUBLIC_KEY is empty; set the age recipient or use --no-encrypt."
    [[ "$AGE_PUBLIC_KEY" == age1* ]] || die "BACKUP_AGE_PUBLIC_KEY does not look like an age recipient (age1...)."
}

preflight() {
    mkdir -p "$BACKUP_ROOT" "$CHAIN_ROOT" "$VERIFY_ROOT" "$(dirname "$METRICS_FILE")"
    PG_CONTAINER="$(resolve_pg_container)"
    docker exec "$PG_CONTAINER" pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1 \
        || die "PostgreSQL in $PG_CONTAINER is not ready for $DB_USER/$DB_NAME."
    PG_VERSION="$(psql_exec -At -c "SHOW server_version")"
    PG_VERSION_NUM="$(psql_exec -At -c "SHOW server_version_num")"
    [[ "$PG_VERSION_NUM" =~ ^18[0-9]{4}$ ]] \
        || die "This chain requires PostgreSQL 18; $PG_CONTAINER reports $PG_VERSION."
    SUMMARIZE_WAL="$(psql_exec -At -c "SHOW summarize_wal")"
    DB_BYTES="$(psql_exec -At -c "SELECT pg_database_size(current_database())")"
    FREE_KB="$(df -Pk "$BACKUP_ROOT" 2>/dev/null | awk 'NR==2 {print $4}')"
    FREE_KB="${FREE_KB:-0}"
    NEED_KB=$(( DB_BYTES / 1024 * 4 + 1048576 ))
    CONTAINER_FREE_KB="$(docker exec "$PG_CONTAINER" df -Pk /tmp | awk 'NR==2 {print $4}')"
    CONTAINER_FREE_KB="${CONTAINER_FREE_KB:-0}"
    CONTAINER_NEED_KB=$(( DB_BYTES / 1024 * 2 + 262144 ))
}

report_preflight() {
    info "container=$PG_CONTAINER postgres=$PG_VERSION db=$DB_NAME user=$DB_USER"
    info "database_bytes=$DB_BYTES host_free_kb=$FREE_KB host_need_kb=$NEED_KB"
    info "container_tmp_free_kb=$CONTAINER_FREE_KB container_tmp_need_kb=$CONTAINER_NEED_KB"
    info "backup_root=$BACKUP_ROOT metrics=$METRICS_FILE"
    if [[ "$NO_UPLOAD" -eq 1 ]]; then
        info "upload=disabled (--no-upload)"
    else
        info "upload=$RCLONE_REMOTE:$R2_BUCKET"
    fi
}

check_remote() {
    [[ "$NO_UPLOAD" -eq 1 ]] && return 0
    require_upload_tools
    if ! rclone lsd "$RCLONE_REMOTE:$R2_BUCKET" "${RCLONE_ARGS[@]}" >/dev/null 2>&1; then
        die "Remote bucket $RCLONE_REMOTE:$R2_BUCKET is not readable. Create it, check the rclone remote, or run --init."
    fi
}

do_check() {
    report_preflight
    [[ "$SUMMARIZE_WAL" == "on" ]] \
        || die "summarize_wal is off; run deploy/backup_postgres.sh --init once."
    (( FREE_KB >= NEED_KB )) \
        || die "Not enough free space under $BACKUP_ROOT: need ${NEED_KB} KiB, have ${FREE_KB} KiB."
    (( CONTAINER_FREE_KB >= CONTAINER_NEED_KB )) \
        || die "Not enough free space in the container /tmp: need ${CONTAINER_NEED_KB} KiB, have ${CONTAINER_FREE_KB} KiB."
    check_remote
    info "OK: prerequisites pass"
}

do_init() {
    report_preflight
    info "Enabling summarize_wal (required by pg_basebackup --incremental)."
    psql_exec -c "ALTER SYSTEM SET summarize_wal = on;" -c "SELECT pg_reload_conf();" >/dev/null
    SUMMARIZE_WAL="$(psql_exec -At -c "SHOW summarize_wal")"
    [[ "$SUMMARIZE_WAL" == "on" ]] \
        || die "summarize_wal did not become on; check postgres command-line overrides."
    mkdir -p "$CHAIN_ROOT" "$VERIFY_ROOT" "$(dirname "$METRICS_FILE")"
    if [[ "$NO_UPLOAD" -eq 0 ]]; then
        require_upload_tools
        if ! rclone lsd "$RCLONE_REMOTE:$R2_BUCKET" "${RCLONE_ARGS[@]}" >/dev/null 2>&1; then
            info "Creating bucket $RCLONE_REMOTE:$R2_BUCKET."
            rclone mkdir "$RCLONE_REMOTE:$R2_BUCKET" "${RCLONE_ARGS[@]}" \
                || die "Could not create or list $RCLONE_REMOTE:$R2_BUCKET. Check the rclone remote and token."
        fi
        info "Remote bucket reachable."
    else
        warn "No upload configured; the chain will be local only."
    fi
    info "Init complete. Next: deploy/backup_postgres.sh --check, then a manual --full run."
}

# Find the latest chain directory (sorted by chain id).
latest_chain_dir() {
    local latest
    latest="$(ls -1d "$CHAIN_ROOT"/*/ 2>/dev/null | sort | tail -n1 || true)"
    printf '%s' "${latest%/}"
}

chain_age_days() {
    local chain_id="$1" base_date base_epoch today_epoch
    base_date="${chain_id:0:8}"
    base_epoch="$(date -d "$base_date" +%s 2>/dev/null || echo 0)"
    today_epoch="$(date -d "$(date +%Y%m%d)" +%s 2>/dev/null || echo 0)"
    if [[ "$base_epoch" =~ ^[0-9]+$ && "$base_epoch" -gt 0 && "$today_epoch" -gt 0 ]]; then
        printf '%s' $(( (today_epoch - base_epoch) / 86400 ))
    else
        printf '0'
    fi
}

resolve_plan() {
    local today weekday latest latest_status base_date
    today="$(date +%Y%m%d)"
    weekday="$(date +%u)"
    mkdir -p "$CHAIN_ROOT"
    latest="$(latest_chain_dir)"
    PLAN_MODE="$MODE"
    if [[ "$PLAN_MODE" == "auto" ]]; then
        if [[ "$weekday" == "5" ]]; then
            PLAN_MODE="full"
        else
            PLAN_MODE="incremental"
        fi
    fi
    if [[ "$PLAN_MODE" == "incremental" ]]; then
        if [[ -z "$latest" ]]; then
            PLAN_MODE="full"
            info "No chain exists yet; starting with a full backup."
        else
            latest_status="$(json_value "$latest/chain.json" status 2>/dev/null || true)"
            if [[ "$latest_status" != "complete" ]]; then
                PLAN_MODE="full"
                warn "Latest chain is not complete; starting a new full chain."
            elif (( $(chain_age_days "$(basename "$latest")") >= 7 )); then
                PLAN_MODE="full"
                warn "The current chain is 7 days old or more; starting a new full chain."
            fi
        fi
    fi
    if [[ "$PLAN_MODE" == "full" ]]; then
        CHAIN_ID="$today"
        if [[ -e "$CHAIN_ROOT/$CHAIN_ID" ]]; then
            if [[ "$FORCE" -eq 1 ]]; then
                CHAIN_ID="${today}-$(date +%H%M%S)"
            else
                die "A full backup already exists for $CHAIN_ID. Use --force for a second run."
            fi
        fi
        CHAIN_DIR="$CHAIN_ROOT/$CHAIN_ID"
        CHAIN_JSON="$CHAIN_DIR/chain.json"
        TARGET_DIR="$CHAIN_DIR/base"
        TARGET_KIND="base"
    else
        CHAIN_DIR="$latest"
        CHAIN_ID="$(basename "$latest")"
        CHAIN_JSON="$CHAIN_DIR/chain.json"
        TARGET_DIR="$CHAIN_DIR/incr_$today"
        if [[ -e "$TARGET_DIR" ]]; then
            if [[ "$FORCE" -eq 1 ]]; then
                TARGET_DIR="$CHAIN_DIR/incr_${today}-$(date +%H%M%S)"
            else
                die "An incremental already exists for $today. Use --force for a second run."
            fi
        fi
        TARGET_KIND="incremental"
    fi
    [[ -n "$CHAIN_ID" && -n "$CHAIN_DIR" ]] || die "Could not resolve the backup plan."
}

print_plan() {
    info "plan mode=$PLAN_MODE chain=$CHAIN_ID target=$TARGET_DIR"
    info "keep_chains=$KEEP_CHAINS keep_days=$KEEP_DAYS zstd_level=$ZSTD_LEVEL threads=$ZSTD_THREADS"
    if [[ "$NO_UPLOAD" -eq 1 ]]; then
        info "remote=disabled"
    else
        info "remote=$RCLONE_REMOTE:$R2_BUCKET/pg18/$CHAIN_ID/"
    fi
}

ensure_chain_dirs() {
    if [[ "$TARGET_KIND" == "base" ]]; then
        mkdir -p "$CHAIN_DIR"
        if [[ -e "$TARGET_DIR" ]]; then
            die "Target directory already exists: $TARGET_DIR"
        fi
    else
        mkdir -p "$TARGET_DIR"
    fi
}

run_pg_basebackup() {
    PG_TMP="/tmp/lms-pgbasebackup-$$"
    local args=(
        -D "$PG_TMP"
        -Fp
        -X stream
        --checkpoint=fast
        --manifest-checksums=SHA256
        -l "lms-$PLAN_MODE-$CHAIN_ID"
    )
    docker exec "$PG_CONTAINER" rm -rf "$PG_TMP" "${PG_TMP}.parent.manifest" >/dev/null 2>&1 || true
    docker exec "$PG_CONTAINER" mkdir -p "$PG_TMP"
    if [[ "$TARGET_KIND" == "incremental" ]]; then
        PREV_MANIFEST="$(ls -1 "$CHAIN_DIR"/base/backup_manifest "$CHAIN_DIR"/incr_*/backup_manifest 2>/dev/null | sort | tail -n1 || true)"
        [[ -f "$PREV_MANIFEST" ]] || die "No parent backup_manifest found in $CHAIN_DIR."
        PARENT_MANIFEST_SHA="$(sha256_file "$PREV_MANIFEST")"
        docker cp "$PREV_MANIFEST" "$PG_CONTAINER:${PG_TMP}.parent.manifest"
        docker exec -u 0 "$PG_CONTAINER" chown postgres:postgres "${PG_TMP}.parent.manifest" >/dev/null 2>&1 || true
        docker exec -u 0 "$PG_CONTAINER" chmod 644 "${PG_TMP}.parent.manifest" >/dev/null 2>&1 || true
        args+=(--incremental="${PG_TMP}.parent.manifest")
    else
        PARENT_MANIFEST_SHA=""
    fi
    info "Running $PLAN_MODE pg_basebackup for $CHAIN_ID..."
    docker exec "$PG_CONTAINER" pg_basebackup -U "$DB_USER" "${args[@]}"
    mkdir -p "$TARGET_DIR"
    docker cp "$PG_CONTAINER:$PG_TMP/." "$TARGET_DIR/"
    [[ -f "$TARGET_DIR/backup_manifest" ]] || die "pg_basebackup did not produce backup_manifest."
    TARGET_BYTES="$(du -sb "$TARGET_DIR" | awk '{print $1}')"
}

verify_dir() {
    local dir="$1"
    docker run --rm --user "$(id -u):$(id -g)" \
        -v "$dir:/backup:ro" "$PG_IMAGE" pg_verifybackup /backup
}

combine_and_verify() {
    local chain_dir="$1"
    local increments=( "$chain_dir"/incr_* )
    if [[ ! -e "${increments[0]}" ]]; then
        verify_dir "$chain_dir/base"
        return 0
    fi
    local out_parent="$VERIFY_ROOT"
    local out_name="verify-$$"
    mkdir -p "$out_parent"
    rm -rf "$out_parent/$out_name"
    local args=( "/chain/base" )
    local dir
    for dir in "${increments[@]}"; do
        [[ -d "$dir" ]] && args+=( "/chain/$(basename "$dir")" )
    done
    info "Combining ${#args[@]} piece(s) for verification..."
    docker run --rm --user "$(id -u):$(id -g)" \
        -v "$chain_dir:/chain:ro" -v "$out_parent:/out" \
        "$PG_IMAGE" pg_combinebackup "${args[@]}" -o "/out/$out_name"
    verify_dir "$out_parent/$out_name"
    rm -rf "$out_parent/$out_name"
    rmdir "$out_parent" 2>/dev/null || true
}

write_base_metadata() {
    local completed_at="$1" manifest_sha="$2" bytes="$3" before="$4" after="$5"
    CHAIN_ID="$CHAIN_ID" PG_VERSION="$PG_VERSION" BACKUP_TZ="$TZ" COMPLETED_AT="$completed_at" \
    MANIFEST_SHA="$manifest_sha" BYTES="$bytes" COUNTS_BEFORE="$before" COUNTS_AFTER="$after" \
    DB_NAME="$DB_NAME" DB_USER="$DB_USER" ARTIFACT_SUFFIX="$ARTIFACT_SUFFIX" \
    "$PYTHON_BIN" - "$CHAIN_JSON" <<'PY'
import json
import os
import sys

data = {
    "chain_id": os.environ["CHAIN_ID"],
    "database": os.environ["DB_NAME"],
    "db_user": os.environ["DB_USER"],
    "pg_version": os.environ["PG_VERSION"],
    "timezone": os.environ["BACKUP_TZ"],
    "created_at": os.environ["COMPLETED_AT"],
    "status": "incomplete",
    "remote_uploaded": False,
    "remote_prefix": "",
    "base": {
        "type": "full",
        "completed_at": os.environ["COMPLETED_AT"],
        "bytes": int(os.environ["BYTES"]),
        "manifest_sha256": os.environ["MANIFEST_SHA"],
        "artifact": "base" + os.environ["ARTIFACT_SUFFIX"],
        "artifact_sha256": "",
        "row_counts_before": json.loads(os.environ["COUNTS_BEFORE"]),
        "row_counts_after": json.loads(os.environ["COUNTS_AFTER"]),
    },
    "incrementals": [],
}
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    json.dump(data, handle, indent=2, sort_keys=True)
    handle.write("\n")
PY
}

append_incremental_metadata() {
    local date_key="$1" completed_at="$2" parent_sha="$3" manifest_sha="$4" bytes="$5" before="$6" after="$7"
    DATE_KEY="$date_key" COMPLETED_AT="$completed_at" PARENT_SHA="$parent_sha" \
    MANIFEST_SHA="$manifest_sha" BYTES="$bytes" COUNTS_BEFORE="$before" COUNTS_AFTER="$after" \
    ARTIFACT_SUFFIX="$ARTIFACT_SUFFIX" \
    "$PYTHON_BIN" - "$CHAIN_JSON" <<'PY'
import json
import os
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
data.setdefault("incrementals", []).append({
    "type": "incremental",
    "date": os.environ["DATE_KEY"],
    "completed_at": os.environ["COMPLETED_AT"],
    "parent_manifest_sha256": os.environ["PARENT_SHA"],
    "manifest_sha256": os.environ["MANIFEST_SHA"],
    "bytes": int(os.environ["BYTES"]),
    "artifact": "incr_%s%s" % (os.environ["DATE_KEY"], os.environ["ARTIFACT_SUFFIX"]),
    "artifact_sha256": "",
    "row_counts_before": json.loads(os.environ["COUNTS_BEFORE"]),
    "row_counts_after": json.loads(os.environ["COUNTS_AFTER"]),
})
data["status"] = "incomplete"
json.dump(data, open(sys.argv[1], "w", encoding="utf-8"), indent=2, sort_keys=True)
open(sys.argv[1], "a", encoding="utf-8").write("\n")
PY
}

set_artifact() {
    local kind="$1" date_key="$2" artifact="$3" sha="$4"
    PIECE_KIND="$kind" PIECE_DATE="$date_key" ARTIFACT="$artifact" ARTIFACT_SHA="$sha" \
    "$PYTHON_BIN" - "$CHAIN_JSON" <<'PY'
import json
import os
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
piece = data["base"] if os.environ["PIECE_KIND"] == "base" else next(
    item for item in data["incrementals"] if item["date"] == os.environ["PIECE_DATE"]
)
piece["artifact"] = os.environ["ARTIFACT"]
piece["artifact_sha256"] = os.environ["ARTIFACT_SHA"]
json.dump(data, open(sys.argv[1], "w", encoding="utf-8"), indent=2, sort_keys=True)
open(sys.argv[1], "a", encoding="utf-8").write("\n")
PY
}

mark_chain() {
    local status="$1" uploaded="$2" prefix="$3"
    CHAIN_STATUS="$status" REMOTE_UPLOADED="$uploaded" REMOTE_PREFIX="$prefix" \
    "$PYTHON_BIN" - "$CHAIN_JSON" <<'PY'
import json
import os
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
data["status"] = os.environ["CHAIN_STATUS"]
data["remote_uploaded"] = os.environ["REMOTE_UPLOADED"] == "1"
data["remote_prefix"] = os.environ["REMOTE_PREFIX"]
json.dump(data, open(sys.argv[1], "w", encoding="utf-8"), indent=2, sort_keys=True)
open(sys.argv[1], "a", encoding="utf-8").write("\n")
PY
}

package_dir() {
    local src="$1" out="$2"
    mkdir -p "$(dirname "$out")"
    if [[ "$out" == *.age ]]; then
        tar -C "$src" -cf - . \
            | zstd -"$ZSTD_LEVEL" -T"$ZSTD_THREADS" -q \
            | age -r "$AGE_PUBLIC_KEY" -o "$out"
    else
        tar -C "$src" -cf - . \
            | zstd -"$ZSTD_LEVEL" -T"$ZSTD_THREADS" -q \
            > "$out"
    fi
    ( cd "$(dirname "$out")" && sha256sum "$(basename "$out")" > "$(basename "$out").sha256" )
}

upload_chain() {
    local chain_dir="$1" chain_id remote_prefix piece kind date_key artifact sha source_dir
    chain_id="$(basename "$chain_dir")"
    local chain_file="$chain_dir/chain.json"
    remote_prefix="pg18/$chain_id/"
    mark_chain "incomplete" "0" "$remote_prefix"
    rclone copyto "$chain_file" "$RCLONE_REMOTE:$R2_BUCKET/${remote_prefix}chain.json" "${RCLONE_ARGS[@]}" \
        || die "Could not upload $remote_prefix chain.json."

    while IFS='|' read -r kind date_key artifact sha; do
        if [[ -z "$artifact" ]]; then
            if [[ "$kind" == "base" ]]; then
                artifact="base$ARTIFACT_SUFFIX"
            else
                artifact="incr_${date_key}$ARTIFACT_SUFFIX"
            fi
            set_artifact "$kind" "$date_key" "$artifact" ""
        fi
        [[ -n "$artifact" ]] || die "chain.json has no artifact for $kind $date_key."
        if [[ "$kind" == "base" ]]; then
            source_dir="$chain_dir/base"
        else
            source_dir="$chain_dir/incr_$date_key"
        fi
        [[ -d "$source_dir" ]] || die "Missing local directory $source_dir for $artifact."
        if [[ ! -f "$chain_dir/$artifact" ]]; then
            info "Packaging $artifact..."
            package_dir "$source_dir" "$chain_dir/$artifact"
            sha="$(sha256_file "$chain_dir/$artifact")"
            set_artifact "$kind" "$date_key" "$artifact" "$sha"
        elif [[ -z "$sha" ]]; then
            sha="$(sha256_file "$chain_dir/$artifact")"
            set_artifact "$kind" "$date_key" "$artifact" "$sha"
        fi
        [[ -f "$chain_dir/$artifact.sha256" ]] \
            || ( cd "$chain_dir" && sha256sum "$artifact" > "$artifact.sha256" )
        verify_checksum_file "$chain_dir/$artifact" "$chain_dir/$artifact.sha256"
        [[ "$(sha256_file "$chain_dir/$artifact")" == "$sha" ]] \
            || die "Artifact hash drifted from chain.json: $artifact"
        info "Uploading $artifact..."
        rclone copyto "$chain_dir/$artifact" "$RCLONE_REMOTE:$R2_BUCKET/${remote_prefix}$artifact" "${RCLONE_ARGS[@]}" \
            || die "Could not upload $artifact."
        rclone copyto "$chain_dir/$artifact.sha256" "$RCLONE_REMOTE:$R2_BUCKET/${remote_prefix}$artifact.sha256" "${RCLONE_ARGS[@]}" \
            || die "Could not upload $artifact.sha256."
    done < <(json_pieces "$chain_file")

    mark_chain "complete" "1" "$remote_prefix"
    if ! rclone copyto "$chain_file" "$RCLONE_REMOTE:$R2_BUCKET/${remote_prefix}chain.json" "${RCLONE_ARGS[@]}"; then
        mark_chain "incomplete" "0" "$remote_prefix"
        die "Could not upload the final chain.json."
    fi
    local remote_status
    remote_status="$(rclone cat "$RCLONE_REMOTE:$R2_BUCKET/${remote_prefix}chain.json" "${RCLONE_ARGS[@]}" \
        | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["status"])')" || true
    if [[ "$remote_status" != "complete" ]]; then
        mark_chain "incomplete" "0" "$remote_prefix"
        die "Remote chain.json is not marked complete; local state reverted for retry."
    fi
    REMOTE_UPLOADED=1
    info "Remote chain verified: $RCLONE_REMOTE:$R2_BUCKET/$remote_prefix"
}

repair_pending_uploads() {
    [[ "$NO_UPLOAD" -eq 1 ]] && return 0
    [[ -d "$CHAIN_ROOT" ]] || return 0
    local dir status uploaded
    for dir in "$CHAIN_ROOT"/*/; do
        [[ -d "$dir" ]] || continue
        [[ -f "$dir/chain.json" ]] || continue
        status="$(json_value "$dir/chain.json" status 2>/dev/null || true)"
        uploaded="$(json_value "$dir/chain.json" remote_uploaded 2>/dev/null || true)"
        if [[ "$status" == "complete" && "$uploaded" != "True" ]]; then
            warn "Retrying upload for $(basename "$dir") before starting a new backup."
            upload_chain "${dir%/}"
        fi
    done
}

retain_local() {
    local dirs=() dir status chain_date dir_epoch now_epoch age_days kept=0 uploaded
    while IFS= read -r dir; do
        [[ -n "$dir" ]] && dirs+=( "$dir" )
    done < <(ls -1d "$CHAIN_ROOT"/*/ 2>/dev/null | sort || true)
    now_epoch="$(epoch_now)"
    for (( idx=${#dirs[@]}-1; idx>=0; idx-- )); do
        dir="${dirs[$idx]%/}"
        [[ -f "$dir/chain.json" ]] || continue
        status="$(json_value "$dir/chain.json" status 2>/dev/null || true)"
        if [[ "$status" == "complete" ]]; then
            if [[ "$NO_UPLOAD" -eq 0 ]]; then
                uploaded="$(json_value "$dir/chain.json" remote_uploaded 2>/dev/null || true)"
                if [[ "$uploaded" != "True" ]]; then
                    warn "Keeping $dir: it is complete locally but not uploaded."
                    continue
                fi
            fi
            if (( kept < KEEP_CHAINS )); then
                kept=$(( kept + 1 ))
                continue
            fi
            [[ "$dir" == "$CHAIN_DIR" ]] && continue
            info "Removing old local chain $dir"
            rm -rf -- "$dir" || warn "Could not remove old local chain $dir."
        else
            chain_date="$(basename "$dir")"
            chain_date="${chain_date:0:8}"
            dir_epoch="$(date -d "$chain_date" +%s 2>/dev/null || echo 0)"
            [[ "$dir_epoch" =~ ^[0-9]+$ && "$dir_epoch" -gt 0 ]] || continue
            age_days=$(( (now_epoch - dir_epoch) / 86400 ))
            if (( age_days >= KEEP_DAYS )); then
                info "Removing stale incomplete chain $dir (${age_days} days)"
                rm -rf -- "$dir" || warn "Could not remove stale chain $dir."
            fi
        fi
    done
}

retain_remote() {
    [[ "$NO_UPLOAD" -eq 1 ]] && return 0
    local names=() name status kept=0 tmp
    tmp="$(mktemp -d)"
    while IFS= read -r name; do
        name="${name%/}"
        [[ -n "$name" ]] && names+=( "$name" )
    done < <(rclone lsf --dirs-only "$RCLONE_REMOTE:$R2_BUCKET/pg18/" "${RCLONE_ARGS[@]}" 2>/dev/null | sort || true)
    for (( idx=${#names[@]}-1; idx>=0; idx-- )); do
        name="${names[$idx]}"
        if ! rclone cat "$RCLONE_REMOTE:$R2_BUCKET/pg18/$name/chain.json" "${RCLONE_ARGS[@]}" >"$tmp/$name.json" 2>/dev/null; then
            warn "Remote chain $name has no readable chain.json; leaving it alone."
            continue
        fi
        status="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1]))["status"])' "$tmp/$name.json" 2>/dev/null || true)"
        if [[ "$status" == "complete" ]]; then
            if (( kept < KEEP_CHAINS )); then
                kept=$(( kept + 1 ))
                continue
            fi
            [[ "$name" == "$CHAIN_ID" ]] && continue
            info "Purging old remote chain $name"
            rclone purge "$RCLONE_REMOTE:$R2_BUCKET/pg18/$name" "${RCLONE_ARGS[@]}" \
                || warn "Could not purge remote chain $name."
        else
            local chain_date="${name:0:8}"
            local dir_epoch now_epoch
            dir_epoch="$(date -d "$chain_date" +%s 2>/dev/null || echo 0)"
            now_epoch="$(epoch_now)"
            if [[ "$dir_epoch" =~ ^[0-9]+$ && "$dir_epoch" -gt 0 ]]; then
                if (( (now_epoch - dir_epoch) / 86400 >= KEEP_DAYS )); then
                    info "Purging stale incomplete remote chain $name"
                    rclone purge "$RCLONE_REMOTE:$R2_BUCKET/pg18/$name" "${RCLONE_ARGS[@]}" \
                        || warn "Could not purge remote chain $name."
                fi
            fi
        fi
    done
    rm -rf "$tmp"
}

run_backup() {
    local counts_before counts_after completed_at manifest_sha duration
    ensure_chain_dirs
    counts_before="$(table_counts_json)"
    run_pg_basebackup
    counts_after="$(table_counts_json)"
    completed_at="$(iso_now)"
    manifest_sha="$(sha256_file "$TARGET_DIR/backup_manifest")"

    if [[ "$TARGET_KIND" == "base" ]]; then
        write_base_metadata "$completed_at" "$manifest_sha" "$TARGET_BYTES" "$counts_before" "$counts_after"
    else
        append_incremental_metadata "$(basename "$TARGET_DIR" | sed 's/^incr_//')" \
            "$completed_at" "$PARENT_MANIFEST_SHA" "$manifest_sha" "$TARGET_BYTES" \
            "$counts_before" "$counts_after"
    fi

    if [[ "$TARGET_KIND" == "base" ]]; then
        info "Verifying full backup..."
        verify_dir "$TARGET_DIR"
    else
        info "Verifying the complete chain..."
        combine_and_verify "$CHAIN_DIR"
    fi

    if [[ "$NO_UPLOAD" -eq 1 ]]; then
        mark_chain "complete" "0" ""
        warn "Chain is local only (--no-upload). Do not treat it as an off-site backup."
    else
        info "Packaging and uploading chain $CHAIN_ID..."
        upload_chain "$CHAIN_DIR"
    fi

    duration=$(( $(epoch_now) - START_EPOCH ))
    write_metrics success "$PLAN_MODE" "$TARGET_BYTES" "$duration" "$CHAIN_ID" "$REMOTE_UPLOADED"
    info "Backup complete: type=$PLAN_MODE chain=$CHAIN_ID bytes=$TARGET_BYTES duration=${duration}s"
    return 0
}

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
preflight

if [[ "$DO_CHECK" -eq 1 ]]; then
    do_check
    exit 0
fi

if [[ "$DO_INIT" -eq 1 ]]; then
    do_init
    exit 0
fi

[[ "$NO_UPLOAD" -eq 0 ]] && require_upload_tools
acquire_lock "$BACKUP_ROOT/.lock"
STARTED=1
mkdir -p "$CHAIN_ROOT" "$VERIFY_ROOT" "$(dirname "$METRICS_FILE")"
resolve_plan
print_plan

if [[ "$DRY_RUN" -eq 1 ]]; then
    info "Dry run only; nothing was written."
    exit 0
fi

if [[ "$PLAN_MODE" == "incremental" && "$SUMMARIZE_WAL" != "on" ]]; then
    die "summarize_wal is off; run --init before the first incremental."
fi

(( FREE_KB >= NEED_KB )) \
    || die "Not enough free space under $BACKUP_ROOT: need ${NEED_KB} KiB, have ${FREE_KB} KiB."
(( CONTAINER_FREE_KB >= CONTAINER_NEED_KB )) \
    || die "Not enough free space in the container /tmp: need ${CONTAINER_NEED_KB} KiB, have ${CONTAINER_FREE_KB} KiB."

repair_pending_uploads
run_backup
retain_local
retain_remote
info "All stages finished."
