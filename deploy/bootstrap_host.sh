#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

readonly DOCKER_KEY_URL="https://download.docker.com/linux"
dry_run=0 confirm_ssh_keys=0
deploy_user="" authorized_keys_file="" repo_url="" target_host="" client_host="" client_ip=""

usage() {
    cat <<'USAGE'
Usage: bash deploy/bootstrap_host.sh --target-host HOST --deploy-user NAME \
  --authorized-keys FILE --repo-url git@github.com:OWNER/REPO.git [options]

  --dry-run             Validate inputs and print a redacted plan; make no changes.
  --confirm-ssh-keys    Apply SSH lock-down after a second key session is proven.
  --client-host NAME    Client host context for sshd -T when confirming lock-down.
  --client-ip ADDRESS   Client address for sshd -T when confirming lock-down.
  --help                Show this help.

Apply only as root on Debian 12 or Ubuntu 24.04. SSH lock-down requires an SSH
session owned by the deploy user, sudo, and an interactive YES confirmation.
USAGE
}
die() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --dry-run) dry_run=1; shift ;;
        --confirm-ssh-keys) confirm_ssh_keys=1; shift ;;
        --target-host) (($# >= 2)) || { usage >&2; exit 2; }; target_host="$2"; shift 2 ;;
        --deploy-user) (($# >= 2)) || { usage >&2; exit 2; }; deploy_user="$2"; shift 2 ;;
        --authorized-keys) (($# >= 2)) || { usage >&2; exit 2; }; authorized_keys_file="$2"; shift 2 ;;
        --repo-url) (($# >= 2)) || { usage >&2; exit 2; }; repo_url="$2"; shift 2 ;;
        --client-host) (($# >= 2)) || { usage >&2; exit 2; }; client_host="$2"; shift 2 ;;
        --client-ip) (($# >= 2)) || { usage >&2; exit 2; }; client_ip="$2"; shift 2 ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

[[ "$target_host" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "Provide a valid explicit --target-host."
[[ "$deploy_user" =~ ^[a-z_][a-z0-9_-]{0,30}\$?$ ]] || die "--deploy-user must be a valid Linux account name."
[[ "$repo_url" =~ ^git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\.git)?$ ]] \
    || die "--repo-url must use the GitHub SSH form git@github.com:OWNER/REPO.git."
[[ -f "$authorized_keys_file" && -r "$authorized_keys_file" ]] \
    || die "--authorized-keys must name a readable public-key file."

key_count=0
while IFS= read -r key_line || [[ -n "$key_line" ]]; do
    [[ -z "$key_line" || "$key_line" == \#* ]] && continue
    read -r key_type key_blob _ <<<"$key_line"
    [[ "$key_type" == ssh-ed25519 && -n "$key_blob" ]] || die "Only plain ssh-ed25519 public keys are accepted."
    key_hex="$(printf '%s' "$key_blob" | base64 --decode 2>/dev/null | od -An -tx1 | tr -d ' \n')" \
        || die "Invalid public-key encoding in --authorized-keys."
    [[ "${#key_hex}" -eq 102 && "${key_hex:0:38}" == "0000000b7373682d6564323535313900000020" ]] \
        || die "Invalid ed25519 public-key blob in --authorized-keys."
    ((key_count += 1))
done < "$authorized_keys_file"
((key_count > 0)) || die "The public-key file contains no ssh-ed25519 keys."

[[ -r /etc/os-release ]] || die "Cannot identify the operating system."
# shellcheck disable=SC1091
source /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
    debian:12) os_family=debian; os_codename="${VERSION_CODENAME:-bookworm}" ;;
    ubuntu:24.04) os_family=ubuntu; os_codename="${VERSION_CODENAME:-noble}" ;;
    *) die "Supported hosts are Debian 12 and Ubuntu 24.04; found ${PRETTY_NAME:-unknown}." ;;
esac

if ((confirm_ssh_keys)); then
    [[ "$client_host" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "--confirm-ssh-keys requires a valid --client-host."
    [[ -n "${SSH_CONNECTION:-}" && "${SUDO_USER:-}" == "$deploy_user" ]] \
        || die "SSH lock-down is allowed only from an SSH session logged in as $deploy_user and using sudo."
    read -r actual_client_ip _ _ <<<"$SSH_CONNECTION"
    [[ "$client_ip" == "$actual_client_ip" ]] || die "--client-ip must equal the source address from SSH_CONNECTION ($actual_client_ip)."
    [[ "$client_ip" =~ ^[0-9A-Fa-f:.]+$ ]] || die "--client-ip must be an IPv4 or IPv6 address."
fi

if ((dry_run)); then
    printf 'Dry-run target: %s (%s %s)\n' "$target_host" "$ID" "$VERSION_ID"
    printf 'Deploy account: %s; validated ed25519 keys: %s\n' "$deploy_user" "$key_count"
    printf 'Repository: %s\n' "$repo_url"
    cat <<'PLAN'
Would install signed-repository host tools without upgrading installed packages.
Would preserve existing user keys, unrelated sysctl/daemon/apt settings and Docker state.
Would add 4 GiB swap only when no swap is active; stage Docker settings without restarting an existing daemon.
Would enable SSH lock-down only after a second deploy-key SSH session and explicit confirmation.
Would allow SSH, HTTP and HTTPS through UFW; Cloudflare-only Docker origin rules remain Phase 3.
Would configure fail2ban and security-only unattended updates without automatic reboot.
No files, packages, services or network settings were changed.
PLAN
    exit 0
fi
[[ $EUID -eq 0 ]] || die "Apply mode requires root on the explicitly selected disposable host."
[[ $confirm_ssh_keys -eq 0 || -t 0 ]] || die "SSH confirmation requires an interactive terminal."

exec 9>/run/lock/lms-host-bootstrap.lock
flock -n 9 || die "Another LMS host bootstrap is already running."

readonly packages=(age ca-certificates coreutils curl fail2ban git gnupg openssh-server python3 rclone sudo tar ufw unattended-upgrades util-linux zstd)
docker_was_installed=0
if command -v docker >/dev/null 2>&1; then
    docker_was_installed=1
elif command -v dockerd >/dev/null 2>&1 || systemctl is-active --quiet docker; then
    die "A Docker daemon exists but its CLI is missing; inspect the host before installing or starting Docker."
elif [[ -d /var/lib/docker ]] && find /var/lib/docker -mindepth 1 -print -quit | grep -q .; then
    die "Docker data exists without its CLI; inspect it before installing or starting Docker."
fi
if ((docker_was_installed == 0)) || ! docker compose version >/dev/null 2>&1; then
    for package in docker.io docker-compose docker-doc docker-buildx podman-docker containerd runc; do
        if dpkg-query -W -f='${db:Status-Abbrev}' "$package" 2>/dev/null | grep -q '^ii'; then
            die "Conflicting Docker package $package is installed; refusing to remove or replace existing container packages. Resolve it manually on the disposable host."
        fi
    done
fi
if ((docker_was_installed)); then
    systemctl is-active --quiet docker || die "The existing Docker CLI has no active local Docker Engine; inspect or start it manually before bootstrap."
    docker --host unix:///var/run/docker.sock info --format '{{.ServerVersion}}' >/dev/null \
        || die "The existing local Docker Engine is not responding; inspect it before bootstrap."
fi
export DEBIAN_FRONTEND=noninteractive
info "Installing signed-repository host tools on $PRETTY_NAME."
apt-get update
apt-get install -y --no-upgrade --no-remove "${packages[@]}"

write_docker_config() {
    python3 - /etc/docker/daemon.json <<'PY'
import json, os, stat, sys, tempfile
path = sys.argv[1]
os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
if os.path.islink(path): raise SystemExit("Docker daemon.json is a symlink; it was not changed.")
try:
    existing = os.stat(path, follow_symlinks=False)
    with open(path, encoding="utf-8") as source: original = source.read()
    config = json.loads(original)
    mode, owner, group = stat.S_IMODE(existing.st_mode), existing.st_uid, existing.st_gid
except FileNotFoundError:
    config, original, mode, owner, group = {}, None, 0o644, 0, 0
if not isinstance(config, dict): raise SystemExit("Docker daemon.json must contain a JSON object; it was not changed.")
log_options = config.get("log-opts", {})
if not isinstance(log_options, dict): raise SystemExit("Existing Docker log-opts is not an object; config was not changed.")
config.update({"log-driver": "local", "live-restore": True})
config["log-opts"] = {**log_options, "max-size": "20m", "max-file": "5"}
rendered = json.dumps(config, indent=2, sort_keys=True) + "\n"
if original == rendered: raise SystemExit(0)
fd, temporary = tempfile.mkstemp(prefix=".daemon.json.", dir=os.path.dirname(path), text=True)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as target:
        target.write(rendered)
    os.chmod(temporary, mode)
    os.chown(temporary, owner, group)
    os.replace(temporary, path)
except BaseException:
    try: os.unlink(temporary)
    except FileNotFoundError: pass
    raise
PY
}

write_managed_block() {
    local path="$1" start="$2" end="$3" body
    body="$(cat)"
    python3 - "$path" "$start" "$end" "$body" <<'PY'
import os, stat, sys, tempfile
path, start, end, body = sys.argv[1:]
if os.path.islink(path): raise SystemExit(f"Managed config {path} is a symlink; it was not changed.")
try:
    existing = os.stat(path, follow_symlinks=False)
    with open(path, encoding="utf-8") as source: original = source.read()
    lines = original.splitlines()
    mode, owner, group = stat.S_IMODE(existing.st_mode), existing.st_uid, existing.st_gid
except FileNotFoundError: lines, original, mode, owner, group = [], None, 0o644, 0, 0
starts = [i for i, line in enumerate(lines) if line == start]
ends = [i for i, line in enumerate(lines) if line == end]
if len(starts) != len(ends) or len(starts) > 1 or (starts and starts[0] >= ends[0]):
    raise SystemExit(f"Malformed managed settings block in {path}; file was not changed.")
if starts: lines = lines[:starts[0]] + lines[ends[0] + 1:]
block = [start, *body.splitlines(), end]
text = "\n".join([*lines, *block]).rstrip() + "\n"
if text == original: raise SystemExit(0)
os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
fd, temporary = tempfile.mkstemp(prefix=".lms-managed.", dir=os.path.dirname(path), text=True)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as target: target.write(text)
    os.chmod(temporary, mode)
    os.chown(temporary, owner, group)
    os.replace(temporary, path)
except BaseException:
    try: os.unlink(temporary)
    except FileNotFoundError: pass
    raise
PY
}

write_docker_config
if ((docker_was_installed == 0)) || ! docker compose version >/dev/null 2>&1; then
    install -d -m 0755 /etc/apt/keyrings
    if [[ ! -s /etc/apt/keyrings/docker.asc ]]; then
        docker_key_tmp="$(mktemp /etc/apt/keyrings/docker.asc.XXXXXX)"
        if ! curl --fail --silent --show-error --location "$DOCKER_KEY_URL/$os_family/gpg" -o "$docker_key_tmp"; then
            rm -f "$docker_key_tmp"; die "Could not download the Docker repository signing key."
        fi
        gpg --show-keys --with-colons "$docker_key_tmp" >/dev/null || { rm -f "$docker_key_tmp"; die "Downloaded Docker signing key is invalid."; }
        chmod 0644 "$docker_key_tmp"; mv "$docker_key_tmp" /etc/apt/keyrings/docker.asc
    fi
    gpg --show-keys --with-colons /etc/apt/keyrings/docker.asc >/dev/null || die "Existing Docker signing key is invalid."
    docker_uri="$DOCKER_KEY_URL/$os_family"
    docker_arch="$(dpkg --print-architecture)"
    docker_list=/etc/apt/sources.list.d/docker.list
    docker_sources=/etc/apt/sources.list.d/docker.sources
    if [[ -f "$docker_list" && -f "$docker_sources" ]]; then die "Both Docker source formats exist; resolve the duplicate repository first."; fi
    if [[ -f "$docker_sources" ]]; then
        grep -Fqx 'Types: deb' "$docker_sources" \
            && grep -Fqx "URIs: $docker_uri" "$docker_sources" \
            && grep -Fqx "Suites: $os_codename" "$docker_sources" \
            && grep -Fqx 'Components: stable' "$docker_sources" \
            && grep -Fqx "Architectures: $docker_arch" "$docker_sources" \
            && grep -Fqx 'Signed-By: /etc/apt/keyrings/docker.asc' "$docker_sources" \
            || die "Existing Docker deb822 source differs from the supported signed source; inspect $docker_sources."
    elif [[ -f "$docker_list" ]]; then
        docker_source="deb [arch=$docker_arch signed-by=/etc/apt/keyrings/docker.asc] $docker_uri $os_codename stable"
        grep -Fqx -- "$docker_source" "$docker_list" \
            || die "Existing Docker source differs from the supported signed source; inspect $docker_list."
    else
        docker_sources_tmp="$(mktemp /etc/apt/sources.list.d/docker.sources.XXXXXX)"
        cat > "$docker_sources_tmp" <<EOF
Types: deb
URIs: $docker_uri
Suites: $os_codename
Components: stable
Architectures: $docker_arch
Signed-By: /etc/apt/keyrings/docker.asc
EOF
        chmod 0644 "$docker_sources_tmp"
        mv "$docker_sources_tmp" "$docker_sources"
    fi
    apt-get update
    if ((docker_was_installed == 0)); then
        apt-get install -y --no-upgrade --no-remove docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
        systemctl enable --now docker
    else
        apt-get install -y --no-upgrade --no-remove docker-compose-plugin
    fi
fi

getent group docker >/dev/null || groupadd docker
if getent passwd "$deploy_user" >/dev/null; then
    usermod -aG sudo,docker "$deploy_user"
else
    useradd --create-home --shell /bin/bash --groups sudo,docker --password '!' "$deploy_user"
fi
deploy_home="$(getent passwd "$deploy_user" | cut -d: -f6)"
deploy_group="$(id -gn "$deploy_user")"
[[ "$deploy_home" == /* && -d "$deploy_home" ]] || die "Could not identify the deploy user's existing home directory."
[[ ! -L "$deploy_home" ]] || die "The deploy user's home directory is a symlink; inspect it before bootstrap."
ssh_dir="$deploy_home/.ssh"
[[ ! -L "$ssh_dir" ]] || die "The deploy user's .ssh path is a symlink; inspect it before bootstrap."
install -d -m 0700 -o "$deploy_user" -g "$deploy_group" "$ssh_dir"
authorized_keys_path="$ssh_dir/authorized_keys"
if [[ -e "$authorized_keys_path" || -L "$authorized_keys_path" ]]; then
    [[ -f "$authorized_keys_path" && ! -L "$authorized_keys_path" ]] || die "Refusing to replace a non-regular authorized-key path at $authorized_keys_path."
else
    install -m 0600 -o "$deploy_user" -g "$deploy_group" /dev/null "$authorized_keys_path"
fi
chmod 0600 "$authorized_keys_path"
while IFS= read -r key_line || [[ -n "$key_line" ]]; do
    [[ -z "$key_line" || "$key_line" == \#* ]] && continue
    if ! grep -Fqx -- "$key_line" "$authorized_keys_path"; then printf '%s\n' "$key_line" >> "$authorized_keys_path"; fi
done < "$authorized_keys_file"
chown "$deploy_user:$deploy_group" "$authorized_keys_path"

github_private="$ssh_dir/github_deploy_ed25519"
github_public="$github_private.pub"
[[ ! -L "$github_private" && ! -L "$github_public" ]] || die "A GitHub deploy-key path is a symlink; refusing to follow it."
if [[ -e "$github_private" || -e "$github_public" ]]; then
    [[ -s "$github_private" && -s "$github_public" ]] || die "Only one GitHub deploy-key file exists; refusing to overwrite it."
    ssh-keygen -y -f "$github_private" 2>/dev/null | awk '{print $1 " " $2}' | cmp -s - <(awk '{print $1 " " $2}' "$github_public") \
        || die "The existing GitHub deploy-key pair does not match."
else
    runuser -u "$deploy_user" -- ssh-keygen -q -t ed25519 -N '' -C "${deploy_user}@github-readonly" -f "$github_private"
fi
chmod 0600 "$github_private"; chmod 0644 "$github_public"
chown "$deploy_user:$deploy_group" "$github_private" "$github_public"
python3 - "$ssh_dir/config" "$github_private" <<'PY'
import os, stat, sys, tempfile
path, identity = sys.argv[1:]
if os.path.islink(path): raise SystemExit("The deploy user's SSH config is a symlink; it was not changed.")
start, end = "# BEGIN LMS readonly GitHub deploy key", "# END LMS readonly GitHub deploy key"
block = f"{start}\nHost github.com\n  HostName github.com\n  User git\n  IdentityFile {identity}\n  IdentitiesOnly yes\n  StrictHostKeyChecking accept-new\n{end}"
try:
    with open(path, encoding="utf-8") as source: original = source.read()
except FileNotFoundError: original = ""
lines = original.splitlines()
starts = [i for i, line in enumerate(lines) if line == start]
ends = [i for i, line in enumerate(lines) if line == end]
if len(starts) != len(ends) or len(starts) > 1 or (starts and starts[0] >= ends[0]):
    raise SystemExit("Malformed managed GitHub SSH config block; config was not changed.")
if starts: lines = lines[:starts[0]] + lines[ends[0] + 1:]
elif any(fields[:1] == ["host"] and "github.com" in fields[1:] for fields in (line.lower().split() for line in lines)):
    raise SystemExit("An unmanaged Host github.com stanza exists; merge it manually before bootstrap.")
text = block + (("\n" + "\n".join(lines).lstrip("\n")) if lines else "") + "\n"
if text == original: raise SystemExit(0)
os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
fd, temporary = tempfile.mkstemp(prefix=".ssh-config.", dir=os.path.dirname(path), text=True)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as target: target.write(text)
    os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR); os.replace(temporary, path)
except BaseException:
    try: os.unlink(temporary)
    except FileNotFoundError: pass
    raise
PY
chown "$deploy_user:$deploy_group" "$ssh_dir/config"

sysctl_path=/etc/sysctl.d/99-lms-tuning.conf
sysctl_backup="$(mktemp)"; sysctl_existed=0
if [[ -e "$sysctl_path" ]]; then cp -a "$sysctl_path" "$sysctl_backup"; sysctl_existed=1; fi
python3 - "$sysctl_path" <<'PY'
import os, re, stat, sys, tempfile
path = sys.argv[1]
values = {"vm.swappiness":"10", "vm.overcommit_memory":"1", "net.core.somaxconn":"4096", "net.ipv4.tcp_max_syn_backlog":"4096", "fs.inotify.max_user_watches":"524288"}
if os.path.islink(path): raise SystemExit(f"Managed sysctl config {path} is a symlink; it was not changed.")
try:
    existing = os.stat(path, follow_symlinks=False)
    with open(path, encoding="utf-8") as source: original = source.read()
    lines = original.splitlines(keepends=True)
    mode, owner, group = stat.S_IMODE(existing.st_mode), existing.st_uid, existing.st_gid
except FileNotFoundError:
    lines, original, mode, owner, group = [], None, 0o644, 0, 0
seen, result = set(), []
for line in lines:
    match = re.match(r"^\s*([A-Za-z0-9_.]+)\s*=", line)
    key = match.group(1) if match else None
    if key not in values: result.append(line)
    elif key not in seen: result.append(f"{key} = {values[key]}\n"); seen.add(key)
if result and not result[-1].endswith(("\n", "\r")): result[-1] += "\n"
result.extend(f"{key} = {value}\n" for key, value in values.items() if key not in seen)
rendered = "".join(result)
if rendered == original: raise SystemExit(0)
os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
fd, temporary = tempfile.mkstemp(prefix=".lms-sysctl.", dir=os.path.dirname(path), text=True)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as target: target.write(rendered)
    os.chmod(temporary, mode); os.chown(temporary, owner, group); os.replace(temporary, path)
except BaseException:
    try: os.unlink(temporary)
    except FileNotFoundError: pass
    raise
PY
if ! sysctl --system >/dev/null; then
    if ((sysctl_existed)); then cp -a "$sysctl_backup" "$sysctl_path"; else rm -f "$sysctl_path"; fi
    sysctl --system >/dev/null 2>&1 || true; rm -f "$sysctl_backup"
    die "Kernel sysctl settings failed; the previous managed file was restored."
fi
for setting in 'vm.swappiness 10' 'vm.overcommit_memory 1' 'net.core.somaxconn 4096' 'net.ipv4.tcp_max_syn_backlog 4096' 'fs.inotify.max_user_watches 524288'; do
    read -r key expected <<<"$setting"; actual="$(sysctl -n "$key")"
    if [[ "$actual" != "$expected" ]]; then
        if ((sysctl_existed)); then cp -a "$sysctl_backup" "$sysctl_path"; else rm -f "$sysctl_path"; fi
        sysctl --system >/dev/null 2>&1 || true; rm -f "$sysctl_backup"
        die "Kernel setting $key is $actual, expected $expected; previous file restored."
    fi
done
rm -f "$sysctl_backup"

if ! swapon --show --noheadings | grep -q .; then
    [[ ! -e /swapfile && ! -L /swapfile ]] || die "/swapfile exists but no swap is active; inspect it manually instead of overwriting it."
    ! grep -Eq '^/swapfile[[:space:]]' /etc/fstab || die "An inactive /swapfile fstab entry exists; inspect it manually."
    [[ ! -L /etc/fstab ]] || die "/etc/fstab is a symlink; refusing to replace it."
    root_fs="$(findmnt -no FSTYPE /)"
    case "$root_fs" in ext4|xfs) ;; *) die "Automatic swap creation supports ext4/xfs; root filesystem is $root_fs." ;; esac
    free_kb="$(df -Pk / | awk 'NR==2 {print $4}')"
    ((free_kb >= 4500000)) || die "At least 4.5 GiB free root space is required for 4 GiB swap."
    swap_tmp="$(mktemp /swapfile.lms.XXXXXX)"
    if ! fallocate -l 4G "$swap_tmp"; then rm -f "$swap_tmp"; die "Could not allocate 4 GiB swapfile."; fi
    if ! chmod 0600 "$swap_tmp"; then rm -f "$swap_tmp"; die "Could not secure the temporary swapfile."; fi
    if ! mkswap "$swap_tmp" >/dev/null; then rm -f "$swap_tmp"; die "Could not initialize the 4 GiB swapfile."; fi
    if ! mv "$swap_tmp" /swapfile; then rm -f "$swap_tmp"; die "Could not install the new swapfile."; fi
    if ! fstab_backup="$(mktemp)"; then rm -f /swapfile; die "Could not create an fstab rollback copy; the new swapfile was removed."; fi
    if ! cp -a /etc/fstab "$fstab_backup"; then rm -f /swapfile "$fstab_backup"; die "Could not back up fstab; the new swapfile was removed."; fi
    if ! fstab_tmp="$(mktemp /etc/fstab.lms.XXXXXX)"; then rm -f /swapfile "$fstab_backup"; die "Could not stage an fstab update; the new swapfile was removed."; fi
    if ! cp -a /etc/fstab "$fstab_tmp"; then rm -f /swapfile "$fstab_tmp" "$fstab_backup"; die "Could not stage fstab; the new swapfile was removed."; fi
    if ! printf '\n/swapfile none swap sw 0 0\n' >> "$fstab_tmp"; then rm -f /swapfile "$fstab_tmp" "$fstab_backup"; die "Could not write the fstab entry; the new swapfile was removed."; fi
    if ! mv "$fstab_tmp" /etc/fstab; then
        rm -f "$fstab_tmp" /swapfile "$fstab_backup"
        die "Could not atomically install the fstab entry; the new swapfile was removed."
    fi
    if ! swapon /swapfile; then
        if ! cp -a "$fstab_backup" /etc/fstab; then
            die "swapon failed and fstab restoration also failed; preserve the backup at $fstab_backup and repair fstab before reboot."
        fi
        rm -f /swapfile "$fstab_backup"
        die "swapon failed; the new file and fstab entry were rolled back."
    fi
    rm -f "$fstab_backup"
else
    info "Existing swap is active; leaving swap and fstab unchanged."
fi

write_managed_block /etc/apt/apt.conf.d/99zz-lms-security-upgrades \
    '// BEGIN LMS security updates' '// END LMS security updates' <<'APTSEC'
#clear Unattended-Upgrade::Allowed-Origins;
#clear Unattended-Upgrade::Origins-Pattern;
Unattended-Upgrade::Allowed-Origins {
  "${distro_id}:${distro_codename}-security";
};
Unattended-Upgrade::Automatic-Reboot "false";
APTSEC
write_managed_block /etc/apt/apt.conf.d/99zz-lms-auto-upgrades \
    '// BEGIN LMS automatic updates' '// END LMS automatic updates' <<'APTAUTO'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APTAUTO
write_managed_block /etc/fail2ban/jail.d/99-lms-sshd.local \
    '# BEGIN LMS sshd jail' '# END LMS sshd jail' <<'F2B'
[sshd]
enabled = true
bantime = 1h
findtime = 10m
maxretry = 5
F2B

systemctl enable --now ssh
sshd_output="$(sshd -T)" || die "The current OpenSSH configuration is invalid."
mapfile -t ssh_ports < <(awk '$1 == "port" {print $2}' <<<"$sshd_output" | sort -nu)
[[ "${#ssh_ports[@]}" -gt 0 ]] || ssh_ports=(22)
if [[ -n "${SSH_CONNECTION:-}" ]]; then read -r _ _ _ incoming_port <<<"$SSH_CONNECTION"; [[ "$incoming_port" =~ ^[0-9]+$ ]] && ssh_ports+=("$incoming_port"); fi
mapfile -t allowed_ports < <(printf '%s\n' "${ssh_ports[@]}" 22 80 443 | sort -nu)
for port in "${allowed_ports[@]}"; do ufw allow "$port/tcp" >/dev/null; done
ufw default deny incoming >/dev/null; ufw default allow outgoing >/dev/null; ufw --force enable >/dev/null
ufw status verbose | grep -q '^Status: active$' || die "UFW did not become active."
systemctl enable --now fail2ban apt-daily.timer apt-daily-upgrade.timer
fail2ban-client reload >/dev/null
fail2ban-client status sshd >/dev/null || die "fail2ban sshd jail is not active."

if ((confirm_ssh_keys)); then
    printf '\nA second key SSH session and sudo were observed for %s@%s. Keep this session open. Type YES to apply key-only SSH: ' "$deploy_user" "$target_host"
    read -r answer
    [[ "$answer" == YES ]] || die "SSH hardening cancelled; SSH settings were not changed."
    sshd_dropin=/etc/ssh/sshd_config.d/99-lms-hardening.conf
    [[ ! -L "$sshd_dropin" ]] || die "Refusing to follow an SSH hardening drop-in symlink."
    sshd_dropin_created=0
    sshd_dropin_expected="$(cat <<'SSHCFG'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
MaxAuthTries 3
SSHCFG
    )"
    if [[ -e "$sshd_dropin" ]]; then
        cmp -s -- "$sshd_dropin" <(printf '%s\n' "$sshd_dropin_expected") \
            || die "Existing $sshd_dropin differs; inspect and reconcile it manually before applying SSH lock-down."
    else
        sshd_tmp="$(mktemp /etc/ssh/sshd_config.d/.99-lms-hardening.XXXXXX)"
        printf '%s\n' "$sshd_dropin_expected" > "$sshd_tmp"
        chmod 0644 "$sshd_tmp"
        if ! ln -- "$sshd_tmp" "$sshd_dropin"; then
            rm -f -- "$sshd_tmp"
            die "The SSH hardening drop-in appeared during installation; inspect it and retry."
        fi
        sshd_dropin_created=1
        if ! rm -f -- "$sshd_tmp"; then
            rm -f -- "$sshd_dropin"
            die "Could not remove the SSH hardening staging file; the new drop-in was removed."
        fi
    fi
    effective_ok=1
    if ! sshd -t; then effective_ok=0; fi
    if ((effective_ok)); then
        effective="$(sshd -T -C "user=$deploy_user,host=$client_host,addr=$client_ip")" || effective_ok=0
        for expected in 'permitrootlogin no' 'passwordauthentication no' 'kbdinteractiveauthentication no' 'pubkeyauthentication yes' 'maxauthtries 3'; do
            if ! grep -Fqx -- "$expected" <<<"$effective"; then
                printf 'SSH conflict: effective policy lacks "%s" for user=%s host=%s addr=%s.\n' "$expected" "$deploy_user" "$client_host" "$client_ip" >&2
                effective_ok=0
            fi
        done
    fi
    if ((!effective_ok)); then
        if ((sshd_dropin_created)); then rm -f -- "$sshd_dropin"; fi
        die "SSH policy validation failed; the new drop-in was removed if needed. Resolve earlier settings/Match rules and retry."
    fi
    if ! systemctl reload ssh 2>/dev/null && ! systemctl reload sshd 2>/dev/null; then
        if ((sshd_dropin_created)); then rm -f -- "$sshd_dropin"; fi
        systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
        die "OpenSSH reload failed; the new drop-in was removed if needed. Keep the original session open."
    fi
else
    info "SSH root/password settings are unchanged. Verify a second key session, then rerun with --confirm-ssh-keys --client-host NAME --client-ip ADDRESS."
fi

printf '\n[INFO] Bootstrap completed for %s.\n' "$target_host"
printf '[INFO] Docker settings staged at /etc/docker/daemon.json; do not restart an existing daemon during traffic.\n'
printf '[INFO] GitHub deploy key: %s.pub\n' "$github_public"
printf '[INFO] Register this key in %s as a repository Deploy key with read-only access. Public key: ' "$repo_url"
cat "$github_public"
printf '[INFO] Private deploy key was not printed.\n'
printf '[INFO] Docker-published ports can bypass UFW; Phase 3 adds Cloudflare-only origin filtering after verification.\n'

