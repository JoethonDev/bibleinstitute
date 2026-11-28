#!/usr/bin/env bash
# ============================================================================
# blue_green_deploy.sh - Blue/green deployment for the Bible Institute LMS
#
# This script is invoked by the GitHub Actions workflow (or manually) from
# the repository root on the production server.  It:
#
# 1. Acquires a lock (/tmp/lms-blue-green.lock) to prevent concurrent deploys.
# 2. Resolves the target slot (inactive blue or green), loads runtime state.
# 3. Verifies infrastructure containers (postgres, redis, nginx, Dozzle) are running.
# 4. Runs forward migrations and collectstatic in the target slot.
# 5. Builds and starts the inactive app slot + celery + celery-beat + media-worker + admin-worker
#    with the new image.
# 6. Waits for the new slot's Docker healthcheck to pass.
# 7. Atomically switches the Nginx upstream pointer to the new slot.
# 8. Verifies HTTPS reachability through Nginx (curl smoke with retries).
# 9. Optionally stops the old web slot (STOP_OLD_SLOT=true).
# 10. On any failure before switch, aborts without changing the upstream.
#
# !  MIGRATION COMPATIBILITY
#    Forward migrations are assumed backward-compatible with the still-running
#    active slot.  The script does NOT roll back migrations on failure - it
#    restores the Nginx pointer and the prior worker images.  If a migration
#    is destructive, the deploy may break the active slot temporarily; test
#    migrations on a staging environment first.
# ============================================================================
set -Eeuo pipefail

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
LOCK_FILE="/tmp/lms-blue-green.lock"
LOCK_TIMEOUT=300  # seconds - a deploy should never take longer than 5 min
# Must be set before read_env_setting is first called: resolve_runtime_dir()
# reads LMS_RUNTIME_DIR from this file.
COMPOSE_ENV_FILE="${COMPOSE_ENV_FILE:-.compose.env}"

read_env_setting() {
    local key="$1" configured="" file
    # Compose interpolates values from COMPOSE_ENV_FILE; those override the
    # env_file entries, so the preflight must read the same source first.
    for file in "$COMPOSE_ENV_FILE" .env; do
        [[ -f "$file" ]] || continue
        configured="$(awk -v key="$key" -F= '$1 ~ "^[[:space:]]*" key "[[:space:]]*$" {sub(/^[[:space:]]*/, "", $2); sub(/[[:space:]]*$/, "", $2); print $2; exit}' "$file")"
        configured="${configured%$'\r'}"
        # Drop an inline comment only when it follows whitespace, so a value
        # that legitimately contains '#' is preserved.
        configured="$(printf '%s' "$configured" | sed 's/[[:space:]]#.*$//')"
        configured="${configured#\"}"
        configured="${configured%\"}"
        configured="${configured#\'}"
        configured="${configured%\'}"
        [[ -n "$configured" ]] && break
    done
    printf '%s' "$configured"
}

resolve_runtime_dir() {
    local configured="${LMS_RUNTIME_DIR:-}"
    if [[ -z "$configured" ]]; then
        configured="$(read_env_setting LMS_RUNTIME_DIR)"
    fi
    printf '%s' "${configured:-./runtime}"
}

RUNTIME_DIR="$(resolve_runtime_dir)"
ACTIVE_SLOT_FILE="$RUNTIME_DIR/active-slot"
UPSTREAM_FILE="$RUNTIME_DIR/nginx-active-upstream.conf"
TMP_UPSTREAM_FILE="${UPSTREAM_FILE}.tmp"
PRIOR_SLOT_FILE="${RUNTIME_DIR}/.prior-active-slot"
PRIOR_UPSTREAM_FILE="${RUNTIME_DIR}/.prior-upstream.conf"
TMP_SLOT_FILE="${ACTIVE_SLOT_FILE}.tmp"

# One canonical upstream block. Nginx resolves the server name at startup, so
# the active slot must be running; the nginx container retries until it is.
upstream_block() {
    local slot="$1"
    cat <<NGINX
upstream lms_app_active {
    zone lms_app_active 64k;
    server lms-app-${slot}:8000 resolve;
    keepalive 32;
}
NGINX
}

normalized_upstream() {
    upstream_block "$1" | tr -d '[:space:]'
}

read_upstream_content() {
    grep -v '^[[:space:]]*#' "$1" | tr -d '[:space:]'
}

INFRA_COMPOSE="compose.infrastructure.yml"
APP_COMPOSE="compose.application.yml"

HEALTHCHECK_URL="${DEPLOY_HEALTHCHECK_URL:-$(read_env_setting DEPLOY_HEALTHCHECK_URL)}"
HTTPS_PORT="${NGINX_HTTPS_PORT:-$(read_env_setting NGINX_HTTPS_PORT)}"
HTTPS_PORT="${HTTPS_PORT:-443}"
SITE_DOMAIN_VALUE="$(read_env_setting DJANGO_SITE_DOMAIN)"
SITE_HOST="${SITE_DOMAIN_VALUE#http://}"
SITE_HOST="${SITE_HOST#https://}"
SITE_HOST="${SITE_HOST%%/*}"
HEALTHCHECK_URL="${HEALTHCHECK_URL:-https://${SITE_HOST:-127.0.0.1}:${HTTPS_PORT}/healthz/}"
HEALTH_RETRIES=13
HEALTH_INTERVAL=5  # seconds
STOP_OLD_SLOT="${STOP_OLD_SLOT:-$(read_env_setting STOP_OLD_SLOT)}"
STOP_OLD_SLOT="${STOP_OLD_SLOT:-false}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
die() { echo "[FATAL] $*" >&2; exit 1; }
info() { echo "[INFO] $*"; }
warn() { echo "[WARN] $*"; }

cleanup() {
    # Remove any temporary artifacts - never clean up the lock here
    # because we want to keep it for the whole deploy lifecycle.
    rm -f "$TMP_UPSTREAM_FILE" "$TMP_SLOT_FILE"
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
[[ -f "$INFRA_COMPOSE" ]] || die "Run this script from the repository root."
[[ -f "$APP_COMPOSE" ]] || die "Missing $APP_COMPOSE."
[[ -f ".env" ]] || die "Missing .env - deployment requires it for Compose."
[[ -f "$COMPOSE_ENV_FILE" ]] || die "Missing $COMPOSE_ENV_FILE - run 'bash deploy/setup_env.sh' first."

DEBUG_VALUE="$(read_env_setting DJANGO_DEBUG)"
case "${DEBUG_VALUE,,}" in
    true|1|yes) die "DJANGO_DEBUG must be false for deployment." ;;
esac
ALLOWED_VALUE="$(read_env_setting DJANGO_ALLOWED_HOSTS)"
[[ "$ALLOWED_VALUE" != "*" ]] || die "DJANGO_ALLOWED_HOSTS must list concrete hosts for deployment."
TIMEOUT_VALUE="$(read_env_setting GUNICORN_TIMEOUT)"
if [[ "$TIMEOUT_VALUE" =~ ^[0-9]+$ ]] && (( TIMEOUT_VALUE > 60 )); then
    die "GUNICORN_TIMEOUT must be 60 seconds or less for deployment."
fi
TRUST_PROTO_VALUE="$(read_env_setting DJANGO_TRUST_X_FORWARDED_PROTO)"
case "${TRUST_PROTO_VALUE,,}" in
    true|1|yes) ;;
    *) die "DJANGO_TRUST_X_FORWARDED_PROTO must be true: Nginx terminates TLS and Django must trust its scheme." ;;
esac
# Compose interpolates only $COMPOSE_ENV_FILE for service definitions, so a
# password that exists solely in .env still makes the first compose command
# fail with a raw interpolation error.
COMPOSE_PASSWORD_VALUE="$(awk -F= '$1=="POSTGRES_PASSWORD"{sub(/^[^=]*=/, ""); print; exit}' "$COMPOSE_ENV_FILE" 2>/dev/null || true)"
COMPOSE_PASSWORD_VALUE="${COMPOSE_PASSWORD_VALUE%$'\r'}"
[[ -n "$COMPOSE_PASSWORD_VALUE" ]] \
    || die "POSTGRES_PASSWORD must be set in $COMPOSE_ENV_FILE - rerun deploy/setup_env.sh."
for worker_env_file in .env.celery .env.beat .env.media .env.admin; do
    [[ -f "$worker_env_file" ]] \
        || die "$worker_env_file is missing - rerun deploy/setup_env.sh."
done

# The automation boundary is optional, but it can never be half-configured.
# Keep this validation here because Compose passes the complete .env through
# env_file while the safe interpolation file intentionally excludes secrets.
AUTOMATION_KEY="$(read_env_setting AUTOMATION_API_KEY)"
if [[ -n "$AUTOMATION_KEY" ]]; then
    [[ ${#AUTOMATION_KEY} -ge 32 ]] || die "AUTOMATION_API_KEY must be at least 32 characters when automation is enabled."
    for required_setting in R2_ENDPOINT_URL R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY R2_BUCKET_NAME; do
        [[ -n "$(read_env_setting "$required_setting")" ]] \
            || die "$required_setting must be configured when media automation is enabled."
    done
    info "Automation media API configuration is present; production HTTPS enforcement is automatic."
else
    warn "Automation media API is disabled because AUTOMATION_API_KEY is blank."
fi

# Required commands
for cmd in docker curl git flock; do
    command -v "$cmd" >/dev/null 2>&1 || die "Missing required command: $cmd"
done
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is required."

# Reject dirty working tree - untracked files inside the runtime directory
# are expected and acceptable, but tracked-file modifications are not.
if ! git diff --quiet HEAD 2>/dev/null; then
    die "Working tree has uncommitted changes. Refusing to deploy."
fi
if [[ -n "$(git ls-files --others --exclude-standard 2>/dev/null | grep -v "^${RUNTIME_DIR#./}/" || true)" ]]; then
    die "Working tree has untracked files outside the runtime directory. Refusing to deploy."
fi
info "Working tree is clean."

# Give every deployment a unique static URL key. Nginx does not maintain a
# proxy cache for /static/, but browsers and the CDN cache immutable asset
# URLs. The shell environment overrides the interpolation env file for all
# target build/run/start commands below.
STATIC_ASSET_VERSION="$(git rev-parse --short=12 HEAD)-$(date -u +%Y%m%d%H%M%S)"
export STATIC_ASSET_VERSION
info "Static asset release: $STATIC_ASSET_VERSION"

# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------
info "Acquiring deployment lock (timeout: ${LOCK_TIMEOUT}s)..."
exec 200>"$LOCK_FILE"
flock -w "$LOCK_TIMEOUT" 200 || die "Could not acquire lock within ${LOCK_TIMEOUT}s - another deploy may be running."
info "Lock acquired."

# ---------------------------------------------------------------------------
# Runtime state
# ---------------------------------------------------------------------------
mkdir -p -m 700 "$RUNTIME_DIR"
chmod 700 "$RUNTIME_DIR"

# active-slot. A missing state is a first deployment: blue is the first target
# and no old slot is stopped or treated as a rollback source.
INITIAL_DEPLOY=false
if [[ ! -f "$ACTIVE_SLOT_FILE" ]]; then
    INITIAL_DEPLOY=true
    ACTIVE_SLOT=""
    TARGET_SLOT="blue"
    warn "No active-slot found - bootstrapping blue as the first target."
else
    ACTIVE_SLOT=$(tr -d '[:space:]' < "$ACTIVE_SLOT_FILE")
    case "$ACTIVE_SLOT" in
        blue|green)
            ACTIVE_RUNNING=$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps --status running --format '{{.Service}}' 2>/dev/null | grep -Fx "lms-app-${ACTIVE_SLOT}" || true)
            if [[ -z "$ACTIVE_RUNNING" ]]; then
                INITIAL_DEPLOY=true
                TARGET_SLOT="$ACTIVE_SLOT"
                warn "Configured active slot '$ACTIVE_SLOT' is not running - treating this as the first application deployment."
            elif [[ "$ACTIVE_SLOT" == "blue" ]]; then
                TARGET_SLOT="green"
            else
                TARGET_SLOT="blue"
            fi
            ;;
        *) die "Invalid active-slot value: '$ACTIVE_SLOT'. Expected 'blue' or 'green'." ;;
    esac
fi

if $INITIAL_DEPLOY; then
    info "First deployment target: $TARGET_SLOT"
else
    info "Active slot: $ACTIVE_SLOT -> Target slot: $TARGET_SLOT"
fi

# Upstream file
ACTIVE_UPSTREAM_SLOT=""
if [[ -f "$UPSTREAM_FILE" ]]; then
    CONTENT="$(read_upstream_content "$UPSTREAM_FILE")"
    for slot in blue green; do
        if [[ "$CONTENT" == "$(normalized_upstream "$slot")" ]]; then
            ACTIVE_UPSTREAM_SLOT="$slot"
            break
        fi
    done
    if [[ -z "$ACTIVE_UPSTREAM_SLOT" ]]; then
        for slot in blue green; do
            if [[ "$CONTENT" == "set\$lms_app_upstreamhttp://lms-app-${slot}:8000;" ]]; then
                warn "Upgrading the legacy upstream file to the upstream block."
                upstream_block "$slot" > "$UPSTREAM_FILE"
                ACTIVE_UPSTREAM_SLOT="$slot"
                break
            fi
        done
    fi
    [[ -n "$ACTIVE_UPSTREAM_SLOT" ]] || die "Upstream file has unexpected content - refusing to deploy."
    [[ -n "$ACTIVE_SLOT" ]] || die "Upstream state exists but active-slot is missing - manual reconciliation required."
else
    $INITIAL_DEPLOY || die "Upstream file missing - run deploy/setup_infrastructure.sh first."
fi

# Verify active-slot matches upstream file
if ! $INITIAL_DEPLOY; then
    if [[ "$ACTIVE_UPSTREAM_SLOT" != "$ACTIVE_SLOT" ]]; then
        die "active-slot ($ACTIVE_SLOT) and upstream file ($ACTIVE_UPSTREAM_SLOT) disagree - manual fix required."
    fi
fi

# ---------------------------------------------------------------------------
# Verify infrastructure is running
# ---------------------------------------------------------------------------
info "Verifying infrastructure containers..."
for svc in postgres redis nginx dozzle-socket-proxy dozzle; do
    CID="$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" ps -q "$svc" 2>/dev/null || true)"
    [[ -n "$CID" ]] || die "Infrastructure service '$svc' has no container. Start it first via deploy/setup_infrastructure.sh."
    STATE="$(docker inspect --format='{{.State.Status}}' "$CID" 2>/dev/null || true)"
    [[ "$STATE" == "running" ]] || die "Infrastructure service '$svc' is not running (state: ${STATE:-unknown})."
    if [[ "$svc" != "nginx" ]]; then
        HEALTH="$(docker inspect --format='{{.State.Health.Status}}' "$CID" 2>/dev/null || true)"
        [[ "$HEALTH" == "healthy" ]] || die "Infrastructure service '$svc' is not healthy (health: ${HEALTH:-unknown})."
    fi
done
info "All infrastructure services are running and healthy (Nginx, Postgres, Redis, and Dozzle monitoring)."

# Also verify the target app slot is NOT currently running (it should be inactive)
TARGET_RUNNING=$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps --status running --format '{{.Service}}' 2>/dev/null | grep -Fx "lms-app-${TARGET_SLOT}" || true)
if [[ -n "$TARGET_RUNNING" ]]; then
    warn "Target slot lms-app-${TARGET_SLOT} is already running - stopping it first."
    docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" stop "lms-app-${TARGET_SLOT}" \
        || die "Failed to stop already-running target slot."
fi

# ---------------------------------------------------------------------------
# Save prior state for rollback
# ---------------------------------------------------------------------------
if ! $INITIAL_DEPLOY; then
    printf '%s' "$ACTIVE_SLOT" > "$PRIOR_SLOT_FILE"
    cat "$UPSTREAM_FILE" > "$PRIOR_UPSTREAM_FILE"
fi
info "Saved prior state for rollback."

# ---------------------------------------------------------------------------
# Worker rollback state. Docker records the previous image ID even after the
# build retags the service image, so a failed deploy can put the prior workers
# back instead of leaving new code consuming old web tasks.
# ---------------------------------------------------------------------------
WORKER_SERVICES="celery celery-beat media-worker admin-worker"
WORKER_IMAGE_FILE="$RUNTIME_DIR/.prior-worker-images"
: > "$WORKER_IMAGE_FILE"
if ! $INITIAL_DEPLOY; then
    for worker_service in $WORKER_SERVICES; do
        worker_cid="$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps -q "$worker_service" 2>/dev/null || true)"
        [[ -n "$worker_cid" ]] || continue
        worker_ref="$(docker inspect --format '{{.Config.Image}}' "$worker_cid" 2>/dev/null || true)"
        worker_image="$(docker inspect --format '{{.Image}}' "$worker_cid" 2>/dev/null || true)"
        if [[ -n "$worker_ref" && -n "$worker_image" ]]; then
            printf '%s|%s|%s\n' "$worker_service" "$worker_ref" "$worker_image" >> "$WORKER_IMAGE_FILE"
        fi
    done
fi

restore_prior_worker_images() {
    [[ -s "$WORKER_IMAGE_FILE" ]] || return 0
    warn "Restoring the prior worker images so rollback includes celery, beat, media and admin."
    local worker_service worker_ref worker_image
    while IFS='|' read -r worker_service worker_ref worker_image; do
        docker tag "$worker_image" "$worker_ref" \
            || warn "Could not retag ${worker_service} image ${worker_ref}."
    done < "$WORKER_IMAGE_FILE"
    docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" up -d --force-recreate --no-build \
        $WORKER_SERVICES \
        || warn "Could not recreate the prior workers - check them manually."
}

# ---------------------------------------------------------------------------
# Step 1 - Build the target slot, celery, celery-beat, media-worker, and admin-worker images
# first
# ---------------------------------------------------------------------------
info "Building lms-app-${TARGET_SLOT}, celery, celery-beat, media-worker, and admin-worker images..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" build \
    "lms-app-${TARGET_SLOT}" celery celery-beat media-worker admin-worker \
    || die "Image build failed - aborting."

# The app containers run as uid 10001; an existing named volume is still owned
# by root from earlier releases, so repair it before collectstatic or media
# writes happen.
info "Repairing shared volume ownership for the unprivileged containers..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" run --rm --no-deps --user 0 \
    "lms-app-${TARGET_SLOT}" chown -R 10001:10001 /app/collectstatic \
    || die "Could not repair the static volume ownership - aborting."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" run --rm --no-deps --user 0 \
    media-worker sh -c 'chown -R 10001:10001 "${MEDIA_WORK_DIR:-/var/lib/lms-media-processing}"' \
    || die "Could not repair the media volume ownership - aborting."

# A failed migration has no restore point otherwise. Dump first, refuse to
# continue if the archive is missing, empty or unreadable.
DB_USER_VALUE="$(read_env_setting POSTGRES_USER)"
DB_USER_VALUE="${DB_USER_VALUE:-lms_user}"
DB_NAME_VALUE="$(read_env_setting POSTGRES_DB)"
DB_NAME_VALUE="${DB_NAME_VALUE:-lms_database}"
BACKUP_DIR="$RUNTIME_DIR/backups"
mkdir -p "$BACKUP_DIR"
BACKUP_FILE="$BACKUP_DIR/lms-$(date -u +%Y%m%dT%H%M%SZ).dump"
info "Creating pre-migration PostgreSQL backup at ${BACKUP_FILE}..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T postgres \
    pg_dump -Fc -U "$DB_USER_VALUE" -d "$DB_NAME_VALUE" > "$BACKUP_FILE" \
    || { rm -f "$BACKUP_FILE"; die "Pre-migration backup failed - aborting before migrate."; }
[[ -s "$BACKUP_FILE" ]] || die "Pre-migration backup is empty - aborting before migrate."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T postgres \
    pg_restore -l < "$BACKUP_FILE" > /dev/null 2>&1 \
    || die "Pre-migration backup is unreadable - aborting before migrate."
info "Pre-migration backup verified: $(du -h "$BACKUP_FILE" | cut -f1)."
# Keep a small restore-point window; an unbounded dump history fills the disk.
ls -1t "$BACKUP_DIR"/lms-*.dump 2>/dev/null | tail -n +6 | xargs -r rm -f

# ---------------------------------------------------------------------------
# Step 2 - Run migrations and collectstatic from the newly built image
# ---------------------------------------------------------------------------
info "Running forward migrations (target: lms-app-${TARGET_SLOT})..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" run --rm --no-deps \
    "lms-app-${TARGET_SLOT}" \
    python manage.py migrate --noinput \
    || die "Migration failed - aborting. No upstream change was made."

info "Running collectstatic..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" run --rm --no-deps \
    "lms-app-${TARGET_SLOT}" \
    python manage.py collectstatic --noinput \
    || die "collectstatic failed - aborting."

# ---------------------------------------------------------------------------
# Step 3 - Start the target slot + celery + celery-beat + media-worker + admin-worker from the
# already-built image. media-worker is shared between the blue/green web slots;
# its command, queue, concurrency, volume, and environment are defined only in
# compose.application.yml and are never duplicated here. celery-beat is the
# scheduler for the configured Telegram/mobile/media schedules and must run the
# same released image as the worker.
# ---------------------------------------------------------------------------
info "Starting lms-app-${TARGET_SLOT}, celery, celery-beat, media-worker, and admin-worker..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" up -d --force-recreate --no-build \
    "lms-app-${TARGET_SLOT}" celery celery-beat media-worker admin-worker \
    || die "Failed to start target slot, celery, celery-beat, media-worker, and admin-worker."

# ---------------------------------------------------------------------------
# Step 4 - Wait for target healthcheck
# ---------------------------------------------------------------------------
info "Waiting for lms-app-${TARGET_SLOT} healthcheck..."
TARGET_CID=$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps -q "lms-app-${TARGET_SLOT}" 2>/dev/null || true)
if [[ -z "$TARGET_CID" ]]; then
    restore_prior_worker_images
    die "Could not find container ID for lms-app-${TARGET_SLOT}."
fi

HEALTHY=false
for i in $(seq 1 "$HEALTH_RETRIES"); do
    HEALTH_STATUS=$(docker inspect --format='{{.State.Health.Status}}' "$TARGET_CID" 2>/dev/null || echo "starting")
    if [[ "$HEALTH_STATUS" == "healthy" ]]; then
        HEALTHY=true
        info "lms-app-${TARGET_SLOT} is healthy after ~$(( i * HEALTH_INTERVAL ))s."
        break
    fi
    if [[ "$HEALTH_STATUS" == "unhealthy" ]]; then
        restore_prior_worker_images
        die "lms-app-${TARGET_SLOT} became unhealthy - aborting. No upstream change made."
    fi
    sleep "$HEALTH_INTERVAL"
done

if ! $HEALTHY; then
    # Collect logs before failing
    docker logs "$TARGET_CID" --tail 30 2>&1 || true
    restore_prior_worker_images
    die "lms-app-${TARGET_SLOT} did not become healthy within timeout. Check logs above."
fi
info "Target slot healthcheck passed."

# A running container can still be crash-looping or unregistered. Require the
# default worker to answer as a consumer of the default queue.
CELERY_CID="$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps -q celery 2>/dev/null || true)"
[[ -n "$CELERY_CID" ]] || { restore_prior_worker_images; die "Could not find the Celery container after startup."; }
CELERY_STATE="$(docker inspect --format='{{.State.Status}}' "$CELERY_CID" 2>/dev/null || true)"
[[ "$CELERY_STATE" == "running" ]] || { restore_prior_worker_images; die "Celery is not running after startup (state: ${CELERY_STATE:-unknown})."; }
CELERY_READY=false
for attempt in $(seq 1 10); do
    if docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" exec -T celery python -c '
from learning_platform.celery import app
from celery.utils.nodenames import default_nodename
queues = app.control.inspect(timeout=5, destination=[default_nodename(None)]).active_queues()
raise SystemExit(0 if queues and any(q.get("name") == "celery" for row in queues.values() for q in row) else 1)
'; then
        CELERY_READY=true
        break
    fi
    sleep 2
done
if ! $CELERY_READY; then
    restore_prior_worker_images
    die "Celery did not answer as a consumer of the default queue."
fi
info "Celery is running and consuming the default queue."

# Celery Beat is the scheduler for the configured Telegram/mobile/media
# schedules. Require a running container with a clean restart count and a live
# broker connection; a broken beat silently stops every scheduled task.
BEAT_CID="$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps -q celery-beat 2>/dev/null || true)"
[[ -n "$BEAT_CID" ]] || { restore_prior_worker_images; die "Could not find the Celery Beat container after startup."; }
BEAT_STATE="$(docker inspect --format='{{.State.Status}}' "$BEAT_CID" 2>/dev/null || true)"
[[ "$BEAT_STATE" == "running" ]] || { restore_prior_worker_images; die "Celery Beat is not running after startup (state: ${BEAT_STATE:-unknown})."; }
BEAT_RESTARTS="$(docker inspect --format='{{.RestartCount}}' "$BEAT_CID" 2>/dev/null || echo unknown)"
[[ "$BEAT_RESTARTS" == "0" ]] || { restore_prior_worker_images; die "Celery Beat restarted during startup (restarts: ${BEAT_RESTARTS})."; }
if ! docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" exec -T celery-beat python -c '
from learning_platform.celery import app
app.connection_for_write().ensure_connection(max_retries=2)
'; then
    restore_prior_worker_images
    die "Celery Beat could not reach the broker."
fi
info "Celery Beat is running with a live broker connection."
ADMIN_CID="$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps --status running -q admin-worker)"
[[ -n "$ADMIN_CID" ]] || { restore_prior_worker_images; die "Admin worker is not running."; }
ADMIN_READY=false
for attempt in $(seq 1 5); do
    if docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" exec -T admin-worker python -c '
from learning_platform.celery import app
from celery.utils.nodenames import default_nodename
queues = app.control.inspect(timeout=5, destination=[default_nodename(None)]).active_queues()
raise SystemExit(0 if queues and any(q.get("name") == "admin" for row in queues.values() for q in row) else 1)
'; then
        ADMIN_READY=true
        break
    fi
    sleep 2
done
$ADMIN_READY || { restore_prior_worker_images; die "Admin worker did not respond as a consumer of the admin queue."; }
info "Admin worker is running and consuming the admin queue."

# The media worker holds the FFmpeg queue and the deploy recreates it, so a
# stopped container would otherwise leave queued jobs with no consumer. Confirm
# it restarted and still consumes the media queue; the worker's shutdown hook
# has already returned its in-flight jobs to the queue before this check.
MEDIA_CID="$(docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" ps --status running -q media-worker)"
[[ -n "$MEDIA_CID" ]] || { restore_prior_worker_images; die "Media worker is not running."; }
MEDIA_READY=false
for attempt in $(seq 1 10); do
    if docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" exec -T media-worker python -c '
from learning_platform.celery import app
from celery.utils.nodenames import default_nodename
queues = app.control.inspect(timeout=5, destination=[default_nodename(None)]).active_queues()
raise SystemExit(0 if queues and any(q.get("name") == "media" for row in queues.values() for q in row) else 1)
'; then
        MEDIA_READY=true
        break
    fi
    sleep 2
done
$MEDIA_READY || { restore_prior_worker_images; die "Media worker did not respond as a consumer of the media queue."; }
info "Media worker is running and consuming the media queue."

# ---------------------------------------------------------------------------
# Step 5 - Atomic upstream switch
# ---------------------------------------------------------------------------
info "Writing new upstream file (pointing to lms-app-${TARGET_SLOT})..."
upstream_block "$TARGET_SLOT" > "$TMP_UPSTREAM_FILE"

# Validate the temporary file content before moving
TMP_CONTENT="$(read_upstream_content "$TMP_UPSTREAM_FILE")"
EXPECTED="$(normalized_upstream "$TARGET_SLOT")"
[[ "$TMP_CONTENT" == "$EXPECTED" ]] || { restore_prior_worker_images; die "Temporary upstream file content is malformed - aborting."; }

# Atomic move
mv "$TMP_UPSTREAM_FILE" "$UPSTREAM_FILE"
info "Upstream file updated atomically."

# ---------------------------------------------------------------------------
# Step 6 - Nginx reload
# ---------------------------------------------------------------------------
info "Validating Nginx configuration inside the container..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -t \
    || {
        warn "Nginx config test FAILED after upstream switch - restoring prior state."
        restore_prior_worker_images
        $INITIAL_DEPLOY && die "CRITICAL: First deployment has no prior upstream; manual intervention required."
        cp "$PRIOR_UPSTREAM_FILE" "$UPSTREAM_FILE"
        docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -t \
            || die "CRITICAL: Rollback upstream also failed Nginx config test - manual intervention required."
        docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -s reload \
            || die "CRITICAL: Rollback reload also failed - manual Nginx reload required."
        die "Deploy aborted - Nginx config test failed after upstream switch. Prior state restored."
    }

info "Reloading Nginx..."
docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -s reload \
    || {
        warn "Nginx reload FAILED - restoring prior upstream."
        restore_prior_worker_images
        $INITIAL_DEPLOY && die "CRITICAL: First deployment has no prior upstream; manual intervention required."
        cp "$PRIOR_UPSTREAM_FILE" "$UPSTREAM_FILE"
        docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -t \
            || die "CRITICAL: Rollback upstream also failed Nginx config test."
        docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -s reload \
            || die "CRITICAL: Rollback reload also failed."
        die "Deploy aborted - Nginx reload failed. Prior state restored."
    }
info "Nginx reloaded successfully."

# ---------------------------------------------------------------------------
# Step 7 - HTTP smoke check through Nginx
# ---------------------------------------------------------------------------
info "Running HTTP smoke check against ${HEALTHCHECK_URL}..."
SMOKE_OK=false
for i in $(seq 1 "$HEALTH_RETRIES"); do
    HTTP_CODE=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 5 --max-time 10 "$HEALTHCHECK_URL" 2>/dev/null || echo "000")
    # Accept any 2xx or 3xx (login redirect is expected for protected pages)
    if [[ "$HTTP_CODE" =~ ^[23][0-9][0-9]$ ]]; then
        SMOKE_OK=true
        info "Smoke check passed (HTTP ${HTTP_CODE}) after ~$(( i * HEALTH_INTERVAL ))s."
        break
    fi
    if [[ "$HTTP_CODE" == "000" ]]; then
        info "Smoke attempt ${i}: connection refused or timeout."
    else
        info "Smoke attempt ${i}: HTTP ${HTTP_CODE}."
    fi
    sleep "$HEALTH_INTERVAL"
done

if ! $SMOKE_OK; then
    warn "Smoke check against new slot FAILED - rolling back upstream pointer."
    restore_prior_worker_images
    if $INITIAL_DEPLOY; then
        die "Deploy aborted - first-deployment smoke failed; target remains available for manual diagnosis."
    fi
    cp "$PRIOR_UPSTREAM_FILE" "$UPSTREAM_FILE"
    docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -t \
        || die "CRITICAL: Rollback upstream Nginx config test failed."
    docker compose --env-file "$COMPOSE_ENV_FILE" -f "$INFRA_COMPOSE" exec -T nginx nginx -s reload \
        || die "CRITICAL: Rollback Nginx reload failed."
    # Stop the failed new slot to avoid confusion
    docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" stop "lms-app-${TARGET_SLOT}" \
        || warn "Could not stop failed new slot - manual stop may be required."
    info "Upstream restored to lms-app-${ACTIVE_SLOT}. New slot stopped."
    die "Deploy aborted - smoke check failed after upstream switch."
fi

# ---------------------------------------------------------------------------
# Step 8 - Mark active slot
# ---------------------------------------------------------------------------
printf '%s' "$TARGET_SLOT" > "$TMP_SLOT_FILE"
mv "$TMP_SLOT_FILE" "$ACTIVE_SLOT_FILE"
info "Active slot updated to '$TARGET_SLOT'."

# ---------------------------------------------------------------------------
# Step 9 - Optionally stop old web slot
# ---------------------------------------------------------------------------
if [[ "${STOP_OLD_SLOT,,}" == "true" && "$INITIAL_DEPLOY" == "false" ]]; then
    info "Stopping old web slot lms-app-${ACTIVE_SLOT}..."
    docker compose --env-file "$COMPOSE_ENV_FILE" -f "$APP_COMPOSE" stop "lms-app-${ACTIVE_SLOT}" \
        || warn "Could not stop old web slot - manual stop may be required."
    info "Old web slot stopped."
else
    if $INITIAL_DEPLOY; then
        info "First deployment completed; no previous web slot existed."
    else
        info "Old web slot lms-app-${ACTIVE_SLOT} remains running for rollback."
        info "Set STOP_OLD_SLOT=true to automatically stop it on future deploys."
    fi
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
info "+===============================================================+"
info "|  Blue/green deployment completed successfully!               |"
info "|  New slot: lms-app-${TARGET_SLOT} (was lms-app-${ACTIVE_SLOT})"
info "|  Celery, Celery Beat, and media-worker were rebuilt          |"
info "|  with the new image.                                         |"
info "+===============================================================+"
info ""
info "!  Migration compatibility note:"
info "   Forward migrations were run against the database shared by"
info "   both slots.  If the old slot (lms-app-${ACTIVE_SLOT}) is still"
info "   running, it must remain compatible with the migrated schema."
info "   No automatic migration rollback is attempted."

# Clean exit - lock is released by the shell when fd 200 closes
exit 0
