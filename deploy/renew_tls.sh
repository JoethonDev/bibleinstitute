#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

usage() {
    cat <<'USAGE'
Usage: bash deploy/renew_tls.sh --source-cert FILE --source-key FILE \
  --target-dir DIR --compose-file FILE [--compose-file FILE ...] \
  --project-name NAME --service SERVICE --hostname HOST --hostname HOST \
  --probe-address ADDRESS --probe-port PORT [options]

  --env-file FILE   Compose interpolation file, when required by the selected stack.
  --ca-file FILE    Trusted CA bundle (default: /etc/ssl/certs/ca-certificates.crt).
  --help            Show this help.

This validates a renewed fullchain/key pair, targets only the explicitly named
Compose service, checks nginx, reloads it, and verifies the certificate served
for every hostname. A failure after staging restores the previous pair.
USAGE
}
log_event() { command -v logger >/dev/null 2>&1 && logger --tag lms-tls-renew --priority "$1" "$2" 2>/dev/null || true; }
die() { printf '[ERROR] %s\n' "$*" >&2; log_event daemon.err "TLS renewal preflight failed: $*"; exit 1; }

source_cert="" source_key="" target_dir="" project="" service="" env_file=""
ca_file=/etc/ssl/certs/ca-certificates.crt probe_address="" probe_port=""
compose_files=() hostnames=()
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --source-cert|--source-key|--target-dir|--project-name|--service|--env-file|--ca-file|--probe-address|--probe-port)
            (($# >= 2)) || { usage >&2; exit 2; }
            case "$1" in
                --source-cert) source_cert="$2" ;;
                --source-key) source_key="$2" ;;
                --target-dir) target_dir="$2" ;;
                --project-name) project="$2" ;;
                --service) service="$2" ;;
                --env-file) env_file="$2" ;;
                --ca-file) ca_file="$2" ;;
                --probe-address) probe_address="$2" ;;
                --probe-port) probe_port="$2" ;;
            esac
            shift 2
            ;;
        --compose-file) (($# >= 2)) || { usage >&2; exit 2; }; compose_files+=("$2"); shift 2 ;;
        --hostname) (($# >= 2)) || { usage >&2; exit 2; }; hostnames+=("$2"); shift 2 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

[[ -n "$source_cert" && -n "$source_key" && -n "$target_dir" ]] || die "Certificate, key and target directory are required."
[[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "Provide a lowercase --project-name."
[[ "$service" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "Provide an explicit Compose --service."
[[ "$target_dir" == /* && -d "$target_dir" && ! -L "$target_dir" ]] || die "--target-dir must be an existing real directory."
[[ "$probe_address" =~ ^[A-Za-z0-9.:-]+$ ]] || die "Provide an explicit IPv4, IPv6, or hostname for --probe-address."
[[ "$probe_port" =~ ^[0-9]+$ ]] && ((probe_port > 0 && probe_port < 65536)) || die "Invalid --probe-port."
(("${#compose_files[@]}" > 0)) || die "At least one explicit --compose-file is required."
(("${#hostnames[@]}" >= 2)) || die "Provide application and monitoring names with --hostname."
declare -A seen_hostnames=()
for hostname in "${hostnames[@]}"; do
    [[ "$hostname" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$ ]] || die "Invalid --hostname."
    [[ -z "${seen_hostnames[$hostname]:-}" ]] || die "Duplicate --hostname: $hostname"
    seen_hostnames[$hostname]=1
done
for command in docker openssl realpath flock sha256sum timeout; do command -v "$command" >/dev/null || die "Required command is unavailable: $command"; done
[[ -f "$source_cert" && -r "$source_cert" ]] || die "Source certificate file is unreadable."
[[ -f "$source_key" && -r "$source_key" ]] || die "Source private-key file is unreadable."
[[ -f "$ca_file" && -r "$ca_file" ]] || die "Trusted CA file is unreadable."
source_cert="$(realpath -e -- "$source_cert")"; source_key="$(realpath -e -- "$source_key")"
ca_file="$(realpath -e -- "$ca_file")"; target_dir="$(realpath -e -- "$target_dir")"
for i in "${!compose_files[@]}"; do
    [[ -f "${compose_files[$i]}" && -r "${compose_files[$i]}" ]] || die "Compose file is unreadable."
    compose_files[$i]="$(realpath -e -- "${compose_files[$i]}")"
done
if [[ -n "$env_file" ]]; then
    [[ -f "$env_file" && -r "$env_file" ]] || die "Compose env file is unreadable."
    env_file="$(realpath -e -- "$env_file")"
fi
for path in "$target_dir/fullchain.pem" "$target_dir/privkey.pem"; do
    [[ -f "$path" && ! -L "$path" ]] || die "The stable target must contain regular fullchain.pem and privkey.pem files."
done
[[ "$source_cert" != "$target_dir/fullchain.pem" && "$source_key" != "$target_dir/privkey.pem" ]] \
    || die "Keep ACME source files separate from the stable Nginx certificate directory."

exec 9>"$target_dir/.lms-tls-renew.lock"
flock -n 9 || die "Another TLS renewal is already in progress for this certificate directory."
workdir="$(mktemp -d "$target_dir/.lms-tls-renew.XXXXXX")"
chmod 0700 "$workdir"
installed=0
compose=(docker compose --project-name "$project")
[[ -z "$env_file" ]] || compose+=(--env-file "$env_file")
for compose_file in "${compose_files[@]}"; do compose+=(-f "$compose_file"); done
host_list="$(IFS=,; printf '%s' "${hostnames[*]}")"
cleanup() { [[ -z "$workdir" || ! -d "$workdir" ]] || rm -rf -- "$workdir"; }
rollback() {
    local restored=1
    set +e
    if ((!installed)); then
        log_event daemon.warning "Renewal failed for $host_list before certificate installation; existing certificate files were left unchanged."
    else
        cp -a "$workdir/old-fullchain.pem" "$workdir/restore-fullchain.pem" &&
            mv -f "$workdir/restore-fullchain.pem" "$target_dir/fullchain.pem" || restored=0
        cp -a "$workdir/old-privkey.pem" "$workdir/restore-privkey.pem" &&
            mv -f "$workdir/restore-privkey.pem" "$target_dir/privkey.pem" || restored=0
        if ((restored)) && "${compose[@]}" exec -T "$service" nginx -t >/dev/null 2>&1; then
            "${compose[@]}" exec -T "$service" nginx -s reload >/dev/null 2>&1 || restored=0
            if ((restored)); then
                for hostname in "${hostnames[@]}"; do
                    probe_host "$hostname" "$old_serial" "$old_expiry" >/dev/null || restored=0
                done
            fi
        else
            restored=0
        fi
        installed=0
        if ((restored)); then
            log_event daemon.warning "Renewal failed for $host_list; previous certificate pair and served certificate restored."
        else
            log_event daemon.err "Renewal failed for $host_list; automatic rollback could not be verified. Keep the prior Nginx process and use the recovery runbook."
        fi
    fi
    set -e
}
on_error() {
    local status=$?
    trap - ERR
    rollback
    log_event daemon.err "TLS renewal failed for $host_list (exit $status)."
    printf '[ERROR] TLS renewal failed for %s; see the system journal for preservation or rollback status.\n' "$host_list" >&2
    exit "$status"
}
trap cleanup EXIT
trap on_error ERR

extract_leaf() {
    local bundle="$1" leaf="$2" chain="$3"
    : > "$leaf"; : > "$chain"
    awk -v leaf="$leaf" -v chain="$chain" '
        /-----BEGIN CERTIFICATE-----/ { count++ }
        count == 1 { print >> leaf; next }
        count > 1 { print >> chain }
        END { if (count < 1) exit 1 }
    ' "$bundle"
}
validate_bundle() {
    local bundle="$1" key="$2" prefix="$3" leaf="$workdir/$prefix-leaf.pem" chain="$workdir/$prefix-chain.pem"
    extract_leaf "$bundle" "$leaf" "$chain"
    openssl pkey -passin pass: -in "$key" -noout >/dev/null 2>&1 || die "Private key is invalid or encrypted."
    cert_public="$(openssl x509 -in "$leaf" -pubkey -noout | openssl pkey -pubin -outform DER 2>/dev/null | sha256sum | cut -d ' ' -f1)"
    key_public="$(openssl pkey -passin pass: -in "$key" -pubout -outform DER 2>/dev/null | sha256sum | cut -d ' ' -f1)"
    [[ -n "$cert_public" && "$cert_public" == "$key_public" ]] || die "Private key does not match the certificate."
    openssl x509 -in "$leaf" -noout -checkend 86400 >/dev/null || die "Certificate expires within 24 hours."
    for hostname in "${hostnames[@]}"; do
        if [[ -s "$chain" ]]; then
            openssl verify -CAfile "$ca_file" -untrusted "$chain" -purpose sslserver -verify_hostname "$hostname" "$leaf" >/dev/null
        else
            openssl verify -CAfile "$ca_file" -purpose sslserver -verify_hostname "$hostname" "$leaf" >/dev/null
        fi
    done
}
probe_address_endpoint() {
    if [[ "$probe_address" == *:* ]]; then printf '[%s]:%s' "$probe_address" "$probe_port"; else printf '%s:%s' "$probe_address" "$probe_port"; fi
}
probe_endpoint="$(probe_address_endpoint)"
probe_host() {
    local hostname="$1" expected="$2" expiry="$3" served=""
    for attempt in 1 2 3 4 5; do
        served="$(timeout 12 openssl s_client -connect "$probe_endpoint" -servername "$hostname" -verify_hostname "$hostname" -verify_return_error -CAfile "$ca_file" </dev/null 2>/dev/null | openssl x509 -noout -serial 2>/dev/null | cut -d= -f2 || true)"
        if [[ "$served" == "$expected" ]]; then
            printf 'SERVED host=%s serial=%s expiry=%s\n' "$hostname" "$served" "$expiry"
            return 0
        fi
        sleep 1
    done
    printf 'Served certificate serial did not match the expected certificate for %s.\n' "$hostname" >&2
    return 1
}

validate_bundle "$target_dir/fullchain.pem" "$target_dir/privkey.pem" previous
validate_bundle "$source_cert" "$source_key" next
old_serial="$(openssl x509 -in "$workdir/previous-leaf.pem" -noout -serial | cut -d= -f2)"
old_expiry="$(openssl x509 -in "$workdir/previous-leaf.pem" -noout -enddate | cut -d= -f2-)"
new_serial="$(openssl x509 -in "$workdir/next-leaf.pem" -noout -serial | cut -d= -f2)"
new_expiry="$(openssl x509 -in "$workdir/next-leaf.pem" -noout -enddate | cut -d= -f2-)"
"${compose[@]}" config --quiet
service_id="$("${compose[@]}" ps -q "$service")"
[[ -n "$service_id" ]] || die "The explicitly named Compose service is not running."
cp -a "$target_dir/fullchain.pem" "$workdir/old-fullchain.pem"
cp -a "$target_dir/privkey.pem" "$workdir/old-privkey.pem"
install -m 0644 -- "$source_cert" "$workdir/new-fullchain.pem"
install -m 0600 -- "$source_key" "$workdir/new-privkey.pem"
installed=1
mv -f "$workdir/new-fullchain.pem" "$target_dir/fullchain.pem"
mv -f "$workdir/new-privkey.pem" "$target_dir/privkey.pem"
"${compose[@]}" exec -T "$service" nginx -t
"${compose[@]}" exec -T "$service" nginx -s reload
for hostname in "${hostnames[@]}"; do probe_host "$hostname" "$new_serial" "$new_expiry"; done
installed=0
log_event daemon.info "Renewed TLS for $host_list; serial $new_serial; expires $new_expiry."
printf '[INFO] Renewed TLS for %s; serial=%s; expiry=%s.\n' "$host_list" "$new_serial" "$new_expiry"

