#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

usage() {
    cat <<'USAGE'
Usage: bash load_tests/smoke/phase01_tls.sh --probe-port PORT

Starts one isolated, Nginx-only Compose fixture on loopback; creates disposable
test certificates; checks successful renewal, invalid-certificate rejection,
Nginx-config rollback, and the certificate served for both test hostnames.
The fixture has no database, named volume, or external DNS dependency.
USAGE
}
die() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
probe_port=""
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --probe-port) (($# >= 2)) || { usage >&2; exit 2; }; probe_port="$2"; shift 2 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done
[[ "$probe_port" =~ ^[0-9]+$ ]] && ((probe_port > 1024 && probe_port < 65536)) || die "Choose an unused loopback port with --probe-port."
for command in docker openssl realpath flock sha256sum timeout; do command -v "$command" >/dev/null || die "Required command is unavailable: $command"; done
docker compose version >/dev/null || die "Docker Compose v2 is required."

repo_root="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
compose_file="$repo_root/load_tests/compose.tls.yml"
config_source="$repo_root/load_tests/local_services/tls/nginx.conf"
tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/lms-phase01-tls.XXXXXX")"
cert_dir="$tmp_dir/certs"
mkdir -m 0700 "$cert_dir"
config_file="$tmp_dir/nginx.conf"
cp "$config_source" "$config_file"
project="lms-p1tls-${tmp_dir##*.}"
project="${project,,}"
export NGINX_TLS_CERT_DIR="$cert_dir" TLS_PROBE_PORT="$probe_port" TLS_NGINX_CONFIG_FILE="$config_file"
compose() { docker compose --project-name "$project" -f "$compose_file" "$@"; }
cleanup() {
    compose down --remove-orphans >/dev/null 2>&1 || true
    rm -rf -- "$tmp_dir"
}
trap cleanup EXIT

openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
    -subj '/CN=Phase 1 disposable test CA' \
    -addext 'basicConstraints=critical,CA:TRUE' \
    -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$tmp_dir/ca.key" -out "$tmp_dir/ca.pem" >/dev/null 2>&1
cat > "$tmp_dir/server.ext" <<'EXT'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:app.phase01.test,DNS:monitor.phase01.test
EXT

make_leaf() {
    local label="$1" serial="$2" leaf_dir="$tmp_dir/$label"
    mkdir -m 0700 "$leaf_dir"
    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$leaf_dir/privkey.pem" >/dev/null 2>&1
    openssl req -new -key "$leaf_dir/privkey.pem" -subj '/CN=app.phase01.test' -out "$leaf_dir/server.csr" >/dev/null 2>&1
    openssl x509 -req -in "$leaf_dir/server.csr" -CA "$tmp_dir/ca.pem" -CAkey "$tmp_dir/ca.key" \
        -set_serial "$serial" -days 7 -sha256 -extfile "$tmp_dir/server.ext" -out "$leaf_dir/leaf.pem" >/dev/null 2>&1
    cat "$leaf_dir/leaf.pem" "$tmp_dir/ca.pem" > "$leaf_dir/fullchain.pem"
    chmod 0600 "$leaf_dir/privkey.pem"
}
make_leaf old 257
cp "$tmp_dir/old/fullchain.pem" "$cert_dir/fullchain.pem"
cp "$tmp_dir/old/privkey.pem" "$cert_dir/privkey.pem"
chmod 0644 "$cert_dir/fullchain.pem"
compose up -d

served_serial() {
    local hostname="$1"
    timeout 12 openssl s_client -connect "127.0.0.1:$probe_port" -servername "$hostname" \
        -verify_hostname "$hostname" -verify_return_error -CAfile "$tmp_dir/ca.pem" </dev/null 2>/dev/null \
        | openssl x509 -noout -serial 2>/dev/null | cut -d= -f2
}
disk_serial() { openssl x509 -in "$1" -noout -serial | cut -d= -f2; }
wait_serial() {
    local hostname="$1" expected="$2" actual=""
    for attempt in 1 2 3 4 5; do
        actual="$(served_serial "$hostname" || true)"
        [[ "$actual" == "$expected" ]] && return 0
        sleep 1
    done
    printf 'Expected serial %s for %s; got %s.\n' "$expected" "$hostname" "$actual" >&2
    return 1
}
old_serial="$(disk_serial "$cert_dir/fullchain.pem")"
wait_serial app.phase01.test "$old_serial" || die "Initial app TLS fixture did not serve its certificate."
wait_serial monitor.phase01.test "$old_serial" || die "Initial monitor TLS fixture did not serve its certificate."

hook_args=(
    --target-dir "$cert_dir"
    --compose-file "$compose_file"
    --project-name "$project"
    --service nginx
    --hostname app.phase01.test
    --hostname monitor.phase01.test
    --probe-address 127.0.0.1
    --probe-port "$probe_port"
    --ca-file "$tmp_dir/ca.pem"
)
make_leaf renewed 258
bash "$repo_root/deploy/renew_tls.sh" "${hook_args[@]}" \
    --source-cert "$tmp_dir/renewed/fullchain.pem" --source-key "$tmp_dir/renewed/privkey.pem"
new_serial="$(disk_serial "$cert_dir/fullchain.pem")"
[[ "$new_serial" != "$old_serial" ]] || die "Renewal did not replace the disk certificate."
wait_serial app.phase01.test "$new_serial" || die "App host did not serve the renewed certificate."
wait_serial monitor.phase01.test "$new_serial" || die "Monitor host did not serve the renewed certificate."

printf 'invalid certificate\n' > "$tmp_dir/invalid.pem"
if bash "$repo_root/deploy/renew_tls.sh" "${hook_args[@]}" \
    --source-cert "$tmp_dir/invalid.pem" --source-key "$tmp_dir/renewed/privkey.pem"; then
    die "Invalid certificate unexpectedly passed."
fi
[[ "$(disk_serial "$cert_dir/fullchain.pem")" == "$new_serial" ]] || die "Invalid renewal changed the existing disk certificate."
wait_serial app.phase01.test "$new_serial" || die "Invalid renewal changed the served app certificate."
wait_serial monitor.phase01.test "$new_serial" || die "Invalid renewal changed the served monitor certificate."

make_leaf rollback 259
printf 'this is an invalid nginx configuration;\n' > "$config_file"
if bash "$repo_root/deploy/renew_tls.sh" "${hook_args[@]}" \
    --source-cert "$tmp_dir/rollback/fullchain.pem" --source-key "$tmp_dir/rollback/privkey.pem"; then
    die "Invalid Nginx configuration unexpectedly passed."
fi
[[ "$(disk_serial "$cert_dir/fullchain.pem")" == "$new_serial" ]] || die "Failed Nginx validation did not restore the previous disk certificate."
wait_serial app.phase01.test "$new_serial" || die "Failed Nginx validation changed the served app certificate."
wait_serial monitor.phase01.test "$new_serial" || die "Failed Nginx validation changed the served monitor certificate."
cat "$config_source" > "$config_file"
compose exec -T nginx nginx -t >/dev/null
compose exec -T nginx nginx -s reload >/dev/null
wait_serial app.phase01.test "$new_serial" || die "Fixture Nginx did not recover after restoring its config."
wait_serial monitor.phase01.test "$new_serial" || die "Monitor TLS did not recover after restoring fixture config."

printf 'TLS fixture passed: old=%s renewed=%s; invalid certificate and bad Nginx config preserved the served pair.\n' "$old_serial" "$new_serial"

