#!/usr/bin/env bash
# ============================================================================
# restore_postgres.sh - restore a K2 chain into a NEW disposable Docker volume.
#
# Safety model:
# - Never touches the running production volume or database.
# - The target volume name must contain "restore" or "drill" and must not be a
#   compose database volume. It must not be attached to any container.
# - The restored database starts with --network none; checks run through
#   docker exec only, so a drill cannot accept public connections.
# - Row counts must fall inside the [before, after] range recorded by the
#   backup, which tolerates writes during a live nightly backup. On a quiet
#   drill the range collapses to an exact match.
# - The live swap is printed, never executed. A maintenance window performs it.
#
# Run --help for options.
# ============================================================================
set -Eeuo pipefail
umask 077

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/pg_backup_lib.sh"

CHAIN_ID=""
SOURCE="auto"
AGE_KEY_FILE=""
TARGET_VOLUME=""
CONTAINER_NAME=""
DRY_RUN=0
CLEANUP=0
KEEP_WORK=0
REUSE_VOLUME=0

usage() {
    cat <<'USAGE'
Usage: deploy/restore_postgres.sh --chain CHAIN_ID --target-volume NAME [options]

Required:
  --chain ID            Chain id under pg18/chains, for example 20261128.
  --target-volume NAME  New Docker volume. Must contain "restore" or "drill".
                        The live database volume is refused.

Options:
  --source local|r2|auto  Default auto: local if the chain exists, else R2.
  --age-key-file FILE     Required only for encrypted (.age) R2 chains.
                          Keep the private key offline.
  --container-name NAME   Default <target-volume>-pg.
  --reuse-volume          Remove an existing unused target volume first.
  --cleanup               Remove the restored container and volume after checks.
  --keep-work             Keep downloaded and combined files after success.
  --dry-run               Print the plan without writing anything.
  -h, --help              Show this help.

Environment (read from .compose.env, then .env; shell values win):
  BACKUP_ROOT, BACKUP_R2_BUCKET, BACKUP_RCLONE_REMOTE, BACKUP_RCLONE_CONFIG,
  POSTGRES_USER, POSTGRES_DB, BACKUP_PG_IMAGE.

This script restores into a NEW volume and verifies it. It never swaps the
live volume. After a successful drill, the printed maintenance sequence is the
operator's manual step.
USAGE
}

while (($#)); do
    case "$1" in
        --chain) [[ $# -ge 2 ]] || die "--chain requires a value."; CHAIN_ID="$2"; shift 2 ;;
        --source) [[ $# -ge 2 ]] || die "--source requires a value."; SOURCE="$2"; shift 2 ;;
        --age-key-file) [[ $# -ge 2 ]] || die "--age-key-file requires a value."; AGE_KEY_FILE="$2"; shift 2 ;;
        --target-volume) [[ $# -ge 2 ]] || die "--target-volume requires a value."; TARGET_VOLUME="$2"; shift 2 ;;
        --container-name) [[ $# -ge 2 ]] || die "--container-name requires a value."; CONTAINER_NAME="$2"; shift 2 ;;
        --reuse-volume) REUSE_VOLUME=1; shift ;;
        --cleanup) CLEANUP=1; shift ;;
        --keep-work) KEEP_WORK=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "Unknown option: $1 (use --help)" ;;
    esac
done

[[ -n "$CHAIN_ID" ]] || die "--chain is required."
[[ -n "$TARGET_VOLUME" ]] || die "--target-volume is required."
[[ "$SOURCE" =~ ^(auto|local|r2)$ ]] || die "--source must be auto, local or r2."
[[ "$TARGET_VOLUME" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || die "Invalid target volume name."
[[ "$TARGET_VOLUME" != *"lms_postgres_data"* ]] \
    || die "Refusing the live PostgreSQL volume name."
[[ "$TARGET_VOLUME" == *restore* || "$TARGET_VOLUME" == *drill* ]] \
    || die "Target volume must contain 'restore' or 'drill'."

require_cmd docker
BACKUP_ROOT="$(resolve_path "$(env_or BACKUP_ROOT ./runtime/backups)")"
CHAIN_ROOT="$BACKUP_ROOT/pg18/chains"
PG_IMAGE="$(env_or BACKUP_PG_IMAGE postgres:18)"
R2_BUCKET="$(env_or BACKUP_R2_BUCKET lms-pg-backups)"
RCLONE_REMOTE="$(env_or BACKUP_RCLONE_REMOTE r2)"
RCLONE_CONFIG="$(env_or BACKUP_RCLONE_CONFIG "")"
RCLONE_ARGS=()
if [[ -n "$RCLONE_CONFIG" ]]; then
    RCLONE_ARGS+=(--config "$RCLONE_CONFIG")
fi

LOCAL_CHAIN="$CHAIN_ROOT/$CHAIN_ID"

resolve_source() {
    local status
    if [[ "$SOURCE" == "auto" ]]; then
        if [[ -f "$LOCAL_CHAIN/chain.json" ]]; then
            SOURCE="local"
        else
            SOURCE="r2"
        fi
    fi
    if [[ "$SOURCE" == "local" ]]; then
        [[ -f "$LOCAL_CHAIN/chain.json" ]] || die "Local chain not found: $LOCAL_CHAIN"
        status="$(json_value "$LOCAL_CHAIN/chain.json" status 2>/dev/null || true)"
        [[ "$status" == "complete" ]] || die "Local chain $CHAIN_ID is not complete."
        CHAIN_DIR="$LOCAL_CHAIN"
    else
        require_cmd rclone
        require_cmd zstd
        if [[ -n "$AGE_KEY_FILE" ]]; then
            require_cmd age
            [[ -r "$AGE_KEY_FILE" ]] || die "Age key file is not readable: $AGE_KEY_FILE"
            local age_mode
            age_mode="$(stat -c %a "$AGE_KEY_FILE" 2>/dev/null || echo unknown)"
            if [[ "$age_mode" != "unknown" && "$age_mode" != "600" && "$age_mode" != "400" ]]; then
                warn "Age key file mode is $age_mode; 600 is recommended."
            fi
        fi
        CHAIN_DIR="$WORK_DIR/chain"
    fi
}

find_chain_meta() {
    CHAIN_META="$CHAIN_DIR/chain.json"
}

download_remote_chain() {
    local artifact sha kind date_key
    mkdir -p "$WORK_DIR/pieces" "$CHAIN_DIR"
    info "Downloading chain $CHAIN_ID from $RCLONE_REMOTE:$R2_BUCKET..."
    rclone copyto "$RCLONE_REMOTE:$R2_BUCKET/pg18/$CHAIN_ID/chain.json" "$WORK_DIR/chain.json" \
        "${RCLONE_ARGS[@]}" || die "Could not download chain.json."
    local status
    status="$(json_value "$WORK_DIR/chain.json" status 2>/dev/null || true)"
    [[ "$status" == "complete" ]] || die "Remote chain $CHAIN_ID is not complete."
    while IFS='|' read -r kind date_key artifact sha; do
        [[ -n "$artifact" ]] || die "Remote chain is missing an artifact for $kind $date_key."
        info "Downloading $artifact..."
        rclone copyto "$RCLONE_REMOTE:$R2_BUCKET/pg18/$CHAIN_ID/$artifact" "$WORK_DIR/pieces/$artifact" \
            "${RCLONE_ARGS[@]}" || die "Could not download $artifact."
        rclone copyto "$RCLONE_REMOTE:$R2_BUCKET/pg18/$CHAIN_ID/$artifact.sha256" "$WORK_DIR/pieces/$artifact.sha256" \
            "${RCLONE_ARGS[@]}" || die "Could not download $artifact.sha256."
        verify_checksum_file "$WORK_DIR/pieces/$artifact" "$WORK_DIR/pieces/$artifact.sha256"
        if [[ -n "$sha" && "$(sha256_file "$WORK_DIR/pieces/$artifact")" != "$sha" ]]; then
            die "Downloaded artifact hash differs from chain.json: $artifact"
        fi
        local target_dir="$CHAIN_DIR/base"
        if [[ "$kind" == "incremental" ]]; then
            target_dir="$CHAIN_DIR/incr_$date_key"
        fi
        mkdir -p "$target_dir"
        if [[ "$artifact" == *.age ]]; then
            [[ -n "$AGE_KEY_FILE" ]] || die "Chain $CHAIN_ID is encrypted; pass --age-key-file."
            require_cmd age
            info "Decrypting and extracting $artifact..."
            age -d -i "$AGE_KEY_FILE" -o "$WORK_DIR/pieces/$artifact.tar" "$WORK_DIR/pieces/$artifact"
            tar -xf "$WORK_DIR/pieces/$artifact.tar" -C "$target_dir"
            rm -f "$WORK_DIR/pieces/$artifact.tar"
        else
            info "Extracting $artifact..."
            zstd -dc "$WORK_DIR/pieces/$artifact" | tar -xf - -C "$target_dir"
        fi
    done < <(json_pieces "$WORK_DIR/chain.json")
    cp "$WORK_DIR/chain.json" "$CHAIN_DIR/chain.json"
}

combine_chain() {
    local increments=( "$CHAIN_DIR"/incr_* )
    if [[ ! -e "${increments[0]}" ]]; then
        DATA_DIR="$CHAIN_DIR/base"
        return 0
    fi
    mkdir -p "$WORK_DIR/combined"
    rm -rf "$WORK_DIR/combined/data"
    local args=( "/chain/base" )
    local dir
    for dir in "${increments[@]}"; do
        [[ -d "$dir" ]] && args+=( "/chain/$(basename "$dir")" )
    done
    info "Combining base and ${#increments[@]} incremental(s)..."
    docker run --rm --user "$(id -u):$(id -g)" \
        -v "$CHAIN_DIR:/chain:ro" -v "$WORK_DIR/combined:/out" \
        "$PG_IMAGE" pg_combinebackup "${args[@]}" -o "/out/data"
    DATA_DIR="$WORK_DIR/combined/data"
}

verify_chain() {
    info "Verifying the restored directory with pg_verifybackup..."
    docker run --rm --user "$(id -u):$(id -g)" \
        -v "$DATA_DIR:/backup:ro" "$PG_IMAGE" pg_verifybackup /backup
}

prepare_volume() {
    local in_use
    in_use="$(docker ps -a --filter "volume=$TARGET_VOLUME" --format '{{.Names}}' 2>/dev/null || true)"
    [[ -z "$in_use" ]] || die "Volume $TARGET_VOLUME is attached to: $in_use"
    if docker volume inspect "$TARGET_VOLUME" >/dev/null 2>&1; then
        if [[ "$REUSE_VOLUME" -eq 1 ]]; then
            info "Removing existing unused volume $TARGET_VOLUME."
            docker volume rm "$TARGET_VOLUME" >/dev/null
        else
            die "Volume $TARGET_VOLUME already exists. Remove it or pass --reuse-volume."
        fi
    fi
    docker volume create "$TARGET_VOLUME" >/dev/null
    info "Copying restored data into $TARGET_VOLUME:/var/lib/postgresql/18/docker..."
    docker run --rm --user 0 \
        -v "$TARGET_VOLUME:/target" -v "$DATA_DIR:/source:ro" \
        --entrypoint sh "$PG_IMAGE" -c \
        'set -e; rm -rf /target/18/docker; mkdir -p /target/18/docker; cp -a /source/. /target/18/docker/; chown -R postgres:postgres /target/18'
}

start_container() {
    local password
    password="$(head -c 24 /dev/urandom | base64 | tr -d '\n')"
    if docker inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
        die "Container $CONTAINER_NAME already exists."
    fi
    docker run -d --name "$CONTAINER_NAME" --network none \
        -e POSTGRES_PASSWORD="$password" \
        -v "$TARGET_VOLUME:/var/lib/postgresql" \
        "$PG_IMAGE" >/dev/null
}

wait_for_postgres() {
    local attempt
    for attempt in $(seq 1 60); do
        if docker exec "$CONTAINER_NAME" pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}

compare_counts() {
    local actual_file="$WORK_DIR/actual-counts.json"
    mkdir -p "$WORK_DIR"
    PSQL_CONTAINER="$CONTAINER_NAME"
    table_counts_json >"$actual_file"
    "$PYTHON_BIN" - "$CHAIN_META" "$actual_file" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
pieces = data.get("incrementals") or []
piece = pieces[-1] if pieces else data["base"]
before = piece.get("row_counts_before") or {}
after = piece.get("row_counts_after") or {}
with open(sys.argv[2], encoding="utf-8") as handle:
    actual = json.load(handle)

problems = []
tables = sorted(set(before) | set(after))
if not tables:
    print("No tracked tables were recorded in this backup; row-count check skipped.")
    sys.exit(0)
for table in tables:
    low = min(int(before.get(table, 0)), int(after.get(table, 0)))
    high = max(int(before.get(table, 0)), int(after.get(table, 0)))
    value = actual.get(table)
    if value is None:
        problems.append("%s: missing (expected %d..%d)" % (table, low, high))
    elif not (low <= int(value) <= high):
        problems.append("%s: %d outside expected %d..%d" % (table, int(value), low, high))
if problems:
    print("Row-count reconciliation failed:")
    for problem in problems:
        print("  - " + problem)
    sys.exit(1)
print("Row counts match the recorded backup range for %d table(s)." % len(tables))
PY
}

print_live_swap() {
    cat <<EOF

Live swap is NOT performed by this script. After the drill passes:
  1. Take the normal pre-deploy dump and stop app slots, workers and postgres.
  2. Create a new volume, copy the restored data into /var/lib/postgresql/18/docker.
  3. Point compose at the new volume, start postgres, run the same counts, then start app and workers.
  4. Keep the old volume until readings look normal.
EOF
}

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
WORK_DIR="$BACKUP_ROOT/restore/${CHAIN_ID}-$(date +%Y%m%dT%H%M%S)"
resolve_source

if [[ "$SOURCE" == "r2" ]]; then
    [[ "$DRY_RUN" -eq 1 ]] || download_remote_chain
fi
find_chain_meta

if [[ "$DRY_RUN" -eq 0 ]]; then
    if [[ -f "$CHAIN_META" ]]; then
        chain_db="$(json_value "$CHAIN_META" database 2>/dev/null || true)"
        chain_user="$(json_value "$CHAIN_META" db_user 2>/dev/null || true)"
        if [[ -n "$chain_db" && -n "$chain_user" ]]; then
            export POSTGRES_DB="$chain_db"
            export POSTGRES_USER="$chain_user"
        fi
    fi
    DB_USER="$(env_or POSTGRES_USER lms_user)"
    DB_NAME="$(env_or POSTGRES_DB lms_database)"
    [[ -d "$CHAIN_DIR/base" ]] || die "Restore source did not produce $CHAIN_DIR/base."
    combine_chain
    verify_chain
    prepare_volume
    CONTAINER_NAME="${CONTAINER_NAME:-${TARGET_VOLUME}-pg}"
    start_container
    if ! wait_for_postgres; then
        warn "Restored database did not become ready. Container $CONTAINER_NAME is kept for inspection."
        exit 1
    fi
    if ! compare_counts; then
        warn "Row-count check failed. Container $CONTAINER_NAME and volume $TARGET_VOLUME are kept."
        exit 1
    fi
    info "Restore verified: container=$CONTAINER_NAME volume=$TARGET_VOLUME"
    info "Open a shell: docker exec -it $CONTAINER_NAME psql -U $DB_USER -d $DB_NAME"
    if [[ "$CLEANUP" -eq 1 ]]; then
        docker rm -f "$CONTAINER_NAME" >/dev/null
        docker volume rm "$TARGET_VOLUME" >/dev/null
        info "Removed container and volume."
    else
        info "Cleanup later: docker rm -f $CONTAINER_NAME && docker volume rm $TARGET_VOLUME"
    fi
    if [[ "$CLEANUP" -eq 1 && "$KEEP_WORK" -eq 0 ]]; then
        rm -rf "$WORK_DIR"
    fi
    print_live_swap
    exit 0
fi

# Dry run: report everything without creating a volume or container.
DB_USER="$(env_or POSTGRES_USER lms_user)"
DB_NAME="$(env_or POSTGRES_DB lms_database)"
cat <<EOF
Restore plan
  chain:      $CHAIN_ID
  source:     $SOURCE
  chain_dir:  $CHAIN_DIR
  work_dir:   $WORK_DIR
  target:     $TARGET_VOLUME (must be new)
  container:  ${CONTAINER_NAME:-${TARGET_VOLUME}-pg}
  image:      $PG_IMAGE
  database:   $DB_NAME
  user:       $DB_USER
No files, volumes or containers were changed.
EOF
print_live_swap
