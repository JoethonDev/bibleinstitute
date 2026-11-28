#!/usr/bin/env bash
set -Eeuo pipefail

usage() {
    cat <<'USAGE'
Usage: bash load_tests/smoke/phase01_host.sh --ssh-host HOST --deploy-user NAME [options]

  --authorized-keys FILE   Ed25519 device public keys; prompted if omitted.
  --repo-url URL           GitHub SSH repository URL; prompted if omitted.
  --client-host NAME       sshd Match Host context; defaults to the observed source IP.
  --identity FILE          Require this local SSH private key; rerun for each device.
  --help                   Show this help.

This tool applies changes only to the explicitly confirmed disposable host.
USAGE
}
die() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
ssh_cmd() {
    if [[ -n "$identity" ]]; then
        ssh -i "$identity" -o IdentitiesOnly=yes -o PreferredAuthentications=publickey -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o StrictHostKeyChecking=yes -o ConnectTimeout=12 "$@"
    else
        ssh -o PreferredAuthentications=publickey -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o StrictHostKeyChecking=yes -o ConnectTimeout=12 "$@"
    fi
}
scp_cmd() {
    if [[ -n "$identity" ]]; then
        scp -i "$identity" -o IdentitiesOnly=yes -o PreferredAuthentications=publickey -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o StrictHostKeyChecking=yes -o ConnectTimeout=12 "$@"
    else
        scp -o PreferredAuthentications=publickey -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no -o StrictHostKeyChecking=yes -o ConnectTimeout=12 "$@"
    fi
}

ssh_host="" deploy_user="" keys_file="" repo_url="" client_host="" identity=""
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --ssh-host) (($# >= 2)) || { usage >&2; exit 2; }; ssh_host="$2"; shift 2 ;;
        --deploy-user) (($# >= 2)) || { usage >&2; exit 2; }; deploy_user="$2"; shift 2 ;;
        --authorized-keys) (($# >= 2)) || { usage >&2; exit 2; }; keys_file="$2"; shift 2 ;;
        --repo-url) (($# >= 2)) || { usage >&2; exit 2; }; repo_url="$2"; shift 2 ;;
        --client-host) (($# >= 2)) || { usage >&2; exit 2; }; client_host="$2"; shift 2 ;;
        --identity) (($# >= 2)) || { usage >&2; exit 2; }; identity="$2"; shift 2 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done
[[ "$ssh_host" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "An explicit --ssh-host is required."
[[ "$deploy_user" =~ ^[a-z_][a-z0-9_-]{0,30}\$?$ ]] || die "A valid --deploy-user is required."
if [[ -z "$keys_file" ]]; then
    [[ -t 0 ]] || die "Pass --authorized-keys FILE in non-interactive mode."
    read -r -p "Path to the device public-key file: " keys_file
fi
if [[ -z "$repo_url" ]]; then
    [[ -t 0 ]] || die "Pass --repo-url in non-interactive mode."
    read -r -p "GitHub SSH repository URL: " repo_url
fi
[[ -f "$keys_file" && -r "$keys_file" ]] || die "The public-key file is not readable."
[[ "$repo_url" =~ ^git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\.git)?$ ]] || die "Use git@github.com:OWNER/REPO.git."
if [[ -n "$identity" ]]; then [[ -r "$identity" ]] || die "The selected SSH private key is not readable."; fi
for command in ssh scp; do command -v "$command" >/dev/null || die "Required command is unavailable: $command"; done
[[ -t 0 ]] || die "An interactive terminal is required to confirm the disposable host."
printf 'Target: %s@%s\n' "$deploy_user" "$ssh_host"
printf 'This applies host changes to that machine. Type DISPOSABLE-VM to continue: '
read -r disposable_answer
[[ "$disposable_answer" == DISPOSABLE-VM ]] || die "Target was not confirmed as disposable."

target="$deploy_user@$ssh_host"
repo_root="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
remote_dir="$(ssh_cmd "$target" 'umask 077; mktemp -d /tmp/lms-phase01.XXXXXXXX')"
[[ "$remote_dir" =~ ^/tmp/lms-phase01\.[A-Za-z0-9]+$ ]] || die "The remote temporary directory did not match the expected safe path."
cleanup() {
    ssh_cmd "$target" "case '$remote_dir' in /tmp/lms-phase01.*) rm -rf -- '$remote_dir' ;; esac" >/dev/null 2>&1 || true
}
trap cleanup EXIT
scp_cmd "$keys_file" "$target:$remote_dir/authorized_keys"
scp_cmd "$repo_root/deploy/bootstrap_host.sh" "$target:$remote_dir/bootstrap_host.sh"
scp_cmd "$repo_root/load_tests/smoke/phase01_host_remote.sh" "$target:$remote_dir/phase01_host_remote.sh"
client_ip="$(ssh_cmd "$target" 'echo "$SSH_CONNECTION" | cut -d " " -f1')"
[[ "$client_ip" =~ ^[0-9A-Fa-f:.]+$ ]] || die "Could not read the actual source IP from SSH_CONNECTION."
if [[ -z "$client_host" ]]; then client_host="$client_ip"; fi
[[ "$client_host" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "Invalid --client-host."

remote_env="PHASE01_DIR='$remote_dir' DEPLOY_USER='$deploy_user' TARGET_HOST='$ssh_host' REPO_URL='$repo_url' CLIENT_HOST='$client_host'"
printf 'Device key used for this run: %s\n' "${identity:-the SSH client configuration}"
printf 'Observed source address: %s (sshd Match Host: %s)\n' "$client_ip" "$client_host"
printf '\nStarting idempotency and bootstrap checks. Sudo may ask for the deploy account password.\n'
ssh_cmd -tt "$target" "$remote_env bash '$remote_dir/phase01_host_remote.sh' prepare"

printf '\nThe preparation session closed. A new SSH session will verify this device key and sudo.\n'
ssh_cmd -tt "$target" 'sudo -v && printf "Separate SSH key and sudo session passed.\\n"'
printf 'Type CONFIRM-SSH to apply key-only SSH in a separate session: '
read -r confirm_answer
[[ "$confirm_answer" == CONFIRM-SSH ]] || die "SSH hardening was not confirmed."
ssh_cmd -tt "$target" "$remote_env bash '$remote_dir/phase01_host_remote.sh' confirm"

printf '\nPhase 1 host validation passed on %s.\n' "$ssh_host"
printf 'Run this command with --identity for every required device key.\n'

