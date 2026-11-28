#!/usr/bin/env bash
set -Eeuo pipefail

: "${PHASE01_DIR:?missing PHASE01_DIR}" "${DEPLOY_USER:?missing DEPLOY_USER}" "${TARGET_HOST:?missing TARGET_HOST}" "${REPO_URL:?missing REPO_URL}" "${CLIENT_HOST:?missing CLIENT_HOST}"
bootstrap="$PHASE01_DIR/bootstrap_host.sh"
keys_file="$PHASE01_DIR/authorized_keys"
[[ "$(id -un)" == "$DEPLOY_USER" ]] || { printf 'Run this stage as %s.\n' "$DEPLOY_USER" >&2; exit 1; }
[[ -r "$bootstrap" && -r "$keys_file" ]] || { printf 'Bootstrap or public-key file is missing.\n' >&2; exit 1; }

bootstrap_args=(--target-host "$TARGET_HOST" --deploy-user "$DEPLOY_USER" --authorized-keys "$keys_file" --repo-url "$REPO_URL")
snapshot() {
    sudo -n env DEPLOY_USER="$DEPLOY_USER" bash -s <<'SNAPSHOT'
set -Eeuo pipefail
home="$(getent passwd "$DEPLOY_USER" | cut -d: -f6)"
for path in /etc/fstab /etc/docker/daemon.json /etc/sysctl.d/99-lms-tuning.conf /etc/ssh/sshd_config.d/99-lms-hardening.conf /etc/apt/apt.conf.d/99zz-lms-security-upgrades /etc/apt/apt.conf.d/99zz-lms-auto-upgrades /etc/fail2ban/jail.d/99-lms-sshd.local "$home/.ssh/authorized_keys" "$home/.ssh/config"; do
    if [[ -f "$path" ]]; then stat -c 'file %d:%i %a %u:%g %Y %n' "$path"; sha256sum "$path"; else printf 'missing %s\n' "$path"; fi
done
ufw status verbose
systemctl show docker --property=ActiveState,MainPID,ActiveEnterTimestampMonotonic --value 2>/dev/null || true
docker ps --format '{{.ID}} {{.Names}} {{.Status}}' 2>/dev/null | sort || true
SNAPSHOT
}

case "${1:-}" in
    prepare)
        sudo -v
        initial_snapshot="$(snapshot)"
        docker_state_initial="$(sudo -n systemctl show docker --property=ActiveState,MainPID,ActiveEnterTimestampMonotonic --value 2>/dev/null || true)"
        first="$(bash "$bootstrap" "${bootstrap_args[@]}" --dry-run)"
        second="$(bash "$bootstrap" "${bootstrap_args[@]}" --dry-run)"
        [[ "$first" == "$second" ]] || { printf 'Repeated dry-run output differs.\n' >&2; exit 1; }
        [[ "$initial_snapshot" == "$(snapshot)" ]] || { printf 'Dry-run changed files or service state.\n' >&2; exit 1; }
        printf '%s\n' "$first"
        printf '\nApplying bootstrap without SSH lock-down.\n'
        sudo env "SSH_CONNECTION=${SSH_CONNECTION:-}" bash "$bootstrap" "${bootstrap_args[@]}"
        before_rerun="$(snapshot)"
        sudo env "SSH_CONNECTION=${SSH_CONNECTION:-}" bash "$bootstrap" "${bootstrap_args[@]}"
        after_rerun="$(snapshot)"
        [[ "$before_rerun" == "$after_rerun" ]] || { printf 'Bootstrap rerun changed managed state.\n' >&2; exit 1; }
        docker_state_after="$(sudo -n systemctl show docker --property=ActiveState,MainPID,ActiveEnterTimestampMonotonic --value 2>/dev/null || true)"
        if [[ "$docker_state_initial" == active* && "$docker_state_initial" != "$docker_state_after" ]]; then
            printf 'An existing active Docker daemon changed process state.\n' >&2
            exit 1
        fi
        printf '\nPreparation and idempotent rerun passed. Docker before=[%s] after=[%s].\n' "$docker_state_initial" "$docker_state_after"
        ;;
    confirm)
        read -r client_ip _ _ <<<"${SSH_CONNECTION:-}"
        [[ "$client_ip" =~ ^[0-9A-Fa-f:.]+$ ]] || { printf 'Could not read client IP from SSH_CONNECTION.\n' >&2; exit 1; }
        printf 'This session is %s@%s from %s. Keep it open after confirmation.\n' "$DEPLOY_USER" "$TARGET_HOST" "$client_ip"
        printf 'The local smoke tool tested a separate key session. Type YES to continue: '
        read -r answer
        [[ "$answer" == YES ]] || { printf 'SSH lock-down cancelled.\n' >&2; exit 1; }
        sudo -v
        sudo env "SSH_CONNECTION=${SSH_CONNECTION:-}" bash "$bootstrap" "${bootstrap_args[@]}" --confirm-ssh-keys --client-host "$CLIENT_HOST" --client-ip "$client_ip"
        bash "$0" verify
        ;;
    verify)
        ssh_port="$(awk '{print $4}' <<<"${SSH_CONNECTION:-}")"
        [[ "$ssh_port" =~ ^[0-9]+$ ]] || { printf 'Could not read the server SSH port from SSH_CONNECTION.\n' >&2; exit 1; }
        sudo -n env DEPLOY_USER="$DEPLOY_USER" PHASE01_DIR="$PHASE01_DIR" CLIENT_HOST="$CLIENT_HOST" CLIENT_IP="$(cut -d ' ' -f1 <<<"${SSH_CONNECTION:-}")" SSH_PORT="$ssh_port" REPO_URL="$REPO_URL" bash -s <<'VERIFY'
set -Eeuo pipefail
fail() { printf '[FAIL] %s\n' "$*" >&2; exit 1; }
for command in git docker dockerd python3 age rclone zstd tar sshd ufw fail2ban-client; do command -v "$command" >/dev/null || fail "missing $command"; done
docker compose version >/dev/null || fail "Docker Compose v2 is unavailable"
systemctl is-active --quiet docker || fail "Docker Engine is not active"
docker --host unix:///var/run/docker.sock info --format '{{.ServerVersion}}' >/dev/null || fail "Docker Engine is not responding"
python3 - <<'PY'
import json
with open('/etc/docker/daemon.json', encoding='utf-8') as source:
    config = json.load(source)
assert config.get('log-driver') == 'local'
assert config.get('log-opts', {}).get('max-size') == '20m'
assert config.get('log-opts', {}).get('max-file') == '5'
assert config.get('live-restore') is True
PY
sshd -t || fail "sshd -t failed"
effective="$(sshd -T -C "user=$DEPLOY_USER,host=$CLIENT_HOST,addr=$CLIENT_IP")"
for expected in 'permitrootlogin no' 'passwordauthentication no' 'kbdinteractiveauthentication no' 'pubkeyauthentication yes' 'maxauthtries 3'; do
    grep -Fqx -- "$expected" <<<"$effective" || fail "effective SSH policy lacks: $expected"
done
[[ "$(sysctl -n vm.swappiness)" == 10 ]] || fail "vm.swappiness"
[[ "$(sysctl -n vm.overcommit_memory)" == 1 ]] || fail "vm.overcommit_memory"
[[ "$(sysctl -n net.core.somaxconn)" == 4096 ]] || fail "net.core.somaxconn"
[[ "$(sysctl -n net.ipv4.tcp_max_syn_backlog)" == 4096 ]] || fail "net.ipv4.tcp_max_syn_backlog"
[[ "$(sysctl -n fs.inotify.max_user_watches)" == 524288 ]] || fail "fs.inotify.max_user_watches"
swapon --show --noheadings | grep -q . || fail "no active swap"
if [[ -e /swapfile ]]; then [[ "$(stat -c %s /swapfile)" -ge 4294967296 ]] || fail "/swapfile is smaller than 4 GiB"; fi
ufw status verbose | grep -q '^Status: active$' || fail "UFW is not active"
ufw status verbose | grep -Eq '^Default: deny \(incoming\), allow \(outgoing\)' || fail "UFW defaults are not deny-in/allow-out"
[[ "$SSH_PORT" =~ ^[0-9]+$ ]] || fail "SSH_PORT is invalid"
for port in 22 "$SSH_PORT" 80 443; do ufw status | grep -Eq "^$port/tcp[[:space:]].*ALLOW" || fail "UFW lacks $port/tcp"; done
systemctl is-active --quiet fail2ban || fail "fail2ban is not active"
systemctl is-enabled --quiet apt-daily.timer || fail "apt-daily.timer is not enabled"
systemctl is-enabled --quiet apt-daily-upgrade.timer || fail "apt-daily-upgrade.timer is not enabled"
[[ "$(fail2ban-client get sshd maxretry)" == *5* ]] || fail "fail2ban maxretry is not 5"
[[ "$(fail2ban-client get sshd bantime)" == *3600* ]] || fail "fail2ban bantime is not one hour"
[[ "$(fail2ban-client get sshd findtime)" == *600* ]] || fail "fail2ban findtime is not ten minutes"
apt-config shell REBOOT Unattended-Upgrade::Automatic-Reboot | grep -Fq false || fail "automatic reboot is not disabled"
origins="$(apt-config dump | grep -E '^Unattended-Upgrade::(Allowed-Origins|Origins-Pattern)::' || true)"
[[ "$(grep -c . <<<"$origins")" -eq 1 ]] || fail "only one unattended update origin must be enabled"
grep -Fq 'Allowed-Origins::' <<<"$origins" || fail "security origin is not in Allowed-Origins"
grep -q -- '-security' <<<"$origins" || fail "security update origin is missing"
if grep -q 'Origins-Pattern::' <<<"$origins"; then fail "unattended update pattern origins are enabled"; fi
for key in "$PHASE01_DIR"/authorized_keys; do
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ -z "$line" || "$line" == \\#* ]] && continue
        grep -Fqx -- "$line" "$(getent passwd "$DEPLOY_USER" | cut -d: -f6)/.ssh/authorized_keys" || fail "a supplied device key is missing"
    done < "$key"
done
ssh_dir="$(getent passwd "$DEPLOY_USER" | cut -d: -f6)/.ssh"
[[ "$(stat -c %a "$ssh_dir")" == 700 ]] || fail ".ssh mode is not 700"
[[ "$(stat -c %a "$ssh_dir/authorized_keys")" == 600 ]] || fail "authorized_keys mode is not 600"
[[ "$(stat -c %a "$ssh_dir/github_deploy_ed25519")" == 600 ]] || fail "GitHub private-key mode is not 600"
[[ "$(stat -c %a "$ssh_dir/github_deploy_ed25519.pub")" == 644 ]] || fail "GitHub public-key mode is not 644"
groups="$(id -nG "$DEPLOY_USER")"
grep -Eq '(^| )sudo( |$)' <<<"$groups" || fail "deploy user lacks sudo group"
grep -Eq '(^| )docker( |$)' <<<"$groups" || fail "deploy user lacks docker group"
docker_state="$(systemctl show docker --property=ActiveState,MainPID,ActiveEnterTimestampMonotonic --value)"
printf 'HOST=%s\n' "$(hostname -f)"
printf 'OS=%s\n' "$(grep '^PRETTY_NAME=' /etc/os-release | cut -d= -f2- | tr -d '"')"
git --version
docker --version
docker compose version
python3 --version
age --version
rclone --version | head -n 1
zstd --version | head -n 1
tar --version | head -n 1
printf 'SWAP=%s\n' "$(swapon --show --noheadings | tr '\n' ';')"
printf 'DOCKER_STATE=%s\n' "$docker_state"
printf 'FAIL2BAN=%s\n' "$(fail2ban-client status sshd | tr '\n' ';')"
github="$(runuser -u "$DEPLOY_USER" -- ssh -o BatchMode=yes -T git@github.com 2>&1 || true)"
grep -Fq 'successfully authenticated' <<<"$github" || fail "GitHub deploy key is not registered/accepted; response withheld."
runuser -u "$DEPLOY_USER" -- git ls-remote "$REPO_URL" HEAD >/dev/null || fail "Read-only GitHub repository access failed."
VERIFY
        ;;
    *) printf 'Expected prepare, confirm or verify.\n' >&2; exit 2 ;;
esac

