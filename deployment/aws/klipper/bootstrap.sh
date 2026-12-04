#!/usr/bin/env bash
set -euo pipefail
umask 022
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin
export PYTHONDONTWRITEBYTECODE=1 DEBIAN_FRONTEND=noninteractive
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)
cd "$repo"
[[ $EUID == 0 ]] || { echo 'Run bootstrap with sudo.' >&2; exit 1; }
[[ $# != 1 || $1 != --help ]] || {
    echo 'Usage: sudo bash deployment/aws/klipper/bootstrap.sh [--s3-bucket NAME | --no-s3] [--region REGION] [--file /path/to/config.json] [--enable-decoys]'
    exit 0
}
exec 9>/run/lock/honeyprint-bootstrap.lock
flock -n 9 || { echo 'Another Klipper bootstrap is running.' >&2; exit 1; }
python3 -m deployment.aws.klipper.host preflight
backup_mode=$(python3 -m deployment.aws.klipper.host check-config "$@")

base=/opt/honeyprint-klipper
settings=/etc/honeyprint-klipper
data=/data/honeyprint/klipper
scratch=$(mktemp -d)
release=''
cleanup() {
    rm -rf -- "$scratch"
    if [[ -n $release && $(readlink "$base/current" 2>/dev/null || true) != "$release" ]]; then
        rm -rf -- "$release"
    fi
}
trap cleanup EXIT
apt-get update
# Avoid enabling TShark capture for general users.
printf 'wireshark-common wireshark-common/install-setuid boolean false\n' | debconf-set-selections
apt-get install -y --no-install-recommends     ca-certificates curl git gnupg iproute2 nftables python3 python3-venv tcpdump tshark     unzip uidmap dbus-user-session slirp4netns fuse-overlayfs openssl util-linux

# Install nginx without starting its distribution default site on port 80.
if [[ ! -x /usr/sbin/nginx ]]; then
    systemctl mask nginx.service
    apt-get install -y --no-install-recommends nginx
fi

# Use the official Docker packages. Refuse a conflicting existing installation
# so a dedicated EC2 bootstrap never uninstalls someone else's engine.
if ! dpkg -s docker-ce docker-ce-rootless-extras docker-compose-plugin >/dev/null 2>&1; then
    conflicts=$(dpkg-query -W -f='${binary:Package} ${db:Status-Status}\n' docker.io docker-compose docker-compose-v2 podman-docker containerd runc 2>/dev/null | awk '$2 == "installed" { print $1 }' || true)
    [[ -z $conflicts ]] || { printf 'Conflicting Docker packages installed: %s\n' "$conflicts" >&2; exit 1; }
    install -d -m 0755 /etc/apt/keyrings
    curl --proto '=https' --tlsv1.2 --fail --silent --show-error \
        https://download.docker.com/linux/ubuntu/gpg -o "$scratch/docker.asc"
    fingerprint=$(gpg --batch --show-keys --with-colons "$scratch/docker.asc" | awk -F: '$1 == "fpr" && !printed { print $10; printed=1 }')
    [[ $fingerprint == 9DC858229FC7DD38854AE2D88D81803C0EBFCD88 ]] || { echo 'Unexpected Docker signing key.' >&2; exit 1; }
    install -m 0644 "$scratch/docker.asc" /etc/apt/keyrings/honeyprint-docker.asc
    cat > /etc/apt/sources.list.d/honeyprint-docker.sources <<'APT'
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Architectures: amd64
Signed-By: /etc/apt/keyrings/honeyprint-docker.asc
APT
    apt-get update
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin docker-ce-rootless-extras
fi
docker compose version
if [[ $backup_mode == s3 ]]; then
    if ! aws --version 2>&1 | grep -q '^aws-cli/2\.'; then
        curl --proto '=https' --tlsv1.2 --fail --silent --show-error \
            https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip -o "$scratch/aws.zip"
        unzip -q "$scratch/aws.zip" -d "$scratch"
        "$scratch/aws/install" --update
    fi
    aws --version
fi
command -v tcpdump tshark mergecap capinfos docker

for group in hp-interactions hp-evidence; do
    getent group "$group" >/dev/null || groupadd --system "$group"
done
for account in hp-klipper hp-capture hp-monitor hp-https; do
    if ! id "$account" >/dev/null 2>&1; then
        if [[ $account == hp-klipper ]]; then
            # Regular allocated uid ensures Ubuntu useradd creates subuid/subgid ranges.
            useradd --create-home --home-dir /var/lib/hp-klipper --shell /usr/sbin/nologin -g hp-interactions "$account"
        else
            useradd --system --no-create-home --shell /usr/sbin/nologin "$account"
        fi
    fi
done
usermod -aG hp-evidence hp-monitor
if id -nG hp-klipper | grep -Eq '(^| )(docker|sudo|adm|hp-evidence)( |$)'; then
    echo 'The Klipper account belongs to a privileged or evidence group.' >&2
    exit 1
fi
for subid in /etc/subuid /etc/subgid; do
    awk -F: '$1 == "hp-klipper" && $3 >= 65536 { found=1 } END { exit !found }' "$subid"
done
chmod 0700 /var/lib/hp-klipper
install -d -m 0755 "$base/releases" "$settings"
chmod 0711 /data/honeyprint
install -d -m 0711 "$data"
for directory in state active segments pcap archives collector_logs analysis upload_state; do
    install -d -o hp-capture -g hp-evidence -m 2750 "$data/$directory"
done
install -d -o hp-klipper -g hp-interactions -m 2770 "$data/interaction_logs"
install -d -o hp-monitor -g hp-monitor -m 0700 "$data/admin"

python3 -m deployment.aws.klipper.host configure "$@"
python3 -m deployment.aws.klipper.host prepare-https
install -m 0644 deployment/aws/klipper/nginx-https.conf "$settings/nginx-https.conf"
chmod 0644 "$data/deployment.json"
uid=$(id -u hp-klipper)
install -d "/etc/systemd/system/user@$uid.service.d" /etc/systemd/system/klipper-app.service.d
cat > "/etc/systemd/system/user@$uid.service.d/honeyprint-delegate.conf" <<'UNIT'
[Service]
Delegate=cpu cpuset io memory pids
UNIT
cat > /etc/systemd/system/klipper-app.service.d/rootless.conf <<UNIT
[Unit]
Requires=user@$uid.service
After=user@$uid.service
UNIT
systemctl daemon-reload

# Install an immutable release from the Git worktree, respecting ignore rules.
release=$(mktemp -d "$base/releases/release-XXXXXXXX")
chmod 0755 "$release"
git -c "safe.directory=$repo" ls-files --cached --others --exclude-standard -z |
    sort -zu | tar --null -T - --no-recursion -cf - |
    tar --no-same-owner --no-same-permissions -xf - -C "$release"
install -d -m 0755 "$release/.honeyprint"
install -d -o hp-klipper -g hp-interactions -m 0700 "$release/.honeyprint/launch"
cd "$release"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-ml.txt -r deployment/aws/klipper/requirements.txt

# The trusted bootstrap builds with the system daemon. Only the resulting
# image is supplied to the dedicated rootless runtime, with no rootful socket.
systemctl start docker.service
unset DOCKER_HOST DOCKER_CONTEXT DOCKER_CONFIG BUILDX_CONFIG
.venv/bin/python - <<'PY' > "$scratch/provenance"
import os
from deployment.bootstrap import install_selected
from deployment.platform_config import load_platform_settings
from pathlib import Path
source = load_platform_settings('klipper', Path.cwd())['HONEYPRINT_KLIPPER_SOURCE']
install_selected({'instances': [{'platform': 'klipper', 'frontend': 'mainsail'}]}, klipper_source=source or None)
for key in ('_HONEYPRINT_KLIPPER_IMAGE', '_HONEYPRINT_KLIPPER_REV', '_HONEYPRINT_KLIPPER_SOURCE_SHA256'):
    if key in os.environ:
        print(key + '=' + os.environ[key])
PY
grep '^_HONEYPRINT_' "$scratch/provenance" > "$scratch/provenance.env" || true
chmod -R a+rX "$release/.honeyprint/mainsail"
image=$(sed -n 's/^_HONEYPRINT_KLIPPER_IMAGE=//p' "$scratch/provenance.env")
image=${image:-honeyprint-klipper:1}

# Enforce the UID's egress policy before starting its daemon or the web listener.
python3 -m deployment.aws.klipper.host firewall
loginctl enable-linger hp-klipper
systemctl start "user@$uid.service"
usercmd=(runuser -u hp-klipper -- env "HOME=/var/lib/hp-klipper" "XDG_RUNTIME_DIR=/run/user/$uid" "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus")
if [[ ! -f /var/lib/hp-klipper/.config/systemd/user/docker.service ]]; then
    "${usercmd[@]}" dockerd-rootless-setuptool.sh install --force
fi
"${usercmd[@]}" systemctl --user enable --now docker.service
rootless="unix:///run/user/$uid/docker.sock"
rootless_docker=("${usercmd[@]}" "DOCKER_HOST=$rootless" docker)
"${rootless_docker[@]}" info --format '{{json .SecurityOptions}}' | grep -q 'rootless'
"${rootless_docker[@]}" info --format '{{.CgroupVersion}} {{.CgroupDriver}}' | grep -qx '2 systemd'
if [[ $(docker image inspect --format '{{.Id}}' "$image") != $("${rootless_docker[@]}" image inspect --format '{{.Id}}' "$image" 2>/dev/null || true) ]]; then
    docker save "$image" | "${rootless_docker[@]}" load
fi

# Bootstrap the existing storage schemas before the dashboard starts, also on
# a new volume where the public app has never run.
runuser -u hp-klipper -g hp-interactions -- "$release/.venv/bin/python" - <<'PY'
import os
from pathlib import Path
from contextlib import closing
from telemetry.sqlite_storage import SQLiteStorage
from telemetry.analysis.alerts import AlertStore
from telemetry.analysis.ml_service import open_store
os.umask(0o007)
runtime=Path('/data/honeyprint/klipper/interaction_logs')
with SQLiteStorage(runtime / 'events.sqlite3'), AlertStore(runtime / 'analysis.sqlite3'):
    pass
with closing(open_store(runtime / 'analysis.sqlite3')):
    pass
PY
runuser -u hp-monitor -- "$release/.venv/bin/python" -m deployment.aws.klipper.admin initialize

# S3 preflight is a private idempotent probe in this deployment namespace.
runuser -u hp-capture -g hp-evidence -- env AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \
    "$release/.venv/bin/python" - <<'PY'
from deployment.aws.klipper.backup import S3Backup
from deployment.aws.klipper.common import ROOT, config, read_json
cfg = config()
if cfg['s3']['bucket']:
    identity = read_json(ROOT / 'deployment.json')
    backup = S3Backup(cfg['s3'], identity)
    backup.manifest('_preflight.json', {'deployment_id': identity['deployment_id'], 'probe': 'HoneyPrint S3 write/read'})
PY

install -m 0644 deployment/aws/klipper/systemd/* /etc/systemd/system/
for unit in klipper-https.service klipper-app.service klipper-monitor.service; do
    if systemctl is-active --quiet "$unit"; then systemctl stop "$unit"; fi
done
cat "$scratch/provenance.env" > "$scratch/engine.env"
cat >> "$scratch/engine.env" <<ENV
DOCKER_HOST=$rootless
HONEYPRINT_KLIPPER_NO_NETWORK=1
HONEYPRINT_KLIPPER_WEB_HOST=0.0.0.0
ENV
install -m 0644 "$scratch/engine.env" "$settings/engine.env"
.venv/bin/python - <<'PY' > "$scratch/app.env"
from pathlib import Path
from deployment.aws.klipper.common import DECOY_LISTEN_PORTS, ROOT, config
cfg = config()
for key, value in {
    'PLATFORM': 'klipper', 'PORT': '8080', 'RUNTIME_DIR': ROOT / 'interaction_logs',
    'KLIPPER_SOURCE': '', 'ANALYST_ENABLED': 'false', 'ANALYSIS_ENABLED': 'true',
    'ML_MODEL_ZIP': Path.cwd() / 'models/HoneyPrint_ATTACK_Model_v10.zip',
    **{f'{service.upper()}_{field}': value
       for service, port in DECOY_LISTEN_PORTS.items()
       for field, value in {'ENABLED': str(cfg['decoys'][service]).lower(),
                            'HOST': '0.0.0.0', 'PORT': port}.items()},
}.items():
    print(f'HONEYPRINT_{key}={value}')
PY
install -m 0644 "$scratch/app.env" "$settings/app.env"
link="$base/.current-${release##*/}"
ln -s "$release" "$link"
mv -Tf "$link" "$base/current"
systemctl daemon-reload
systemctl restart klipper-guard.service
if systemctl is-active --quiet klipper-capture.service && ! python3 - <<'PY_CHECK_CAPTURE'
from deployment.aws.klipper.common import ROOT, config, read_json
state = read_json(ROOT / 'state' / 'collector.json', {})
raise SystemExit(set(state.get('ports', [])) != set(config()['capture']['monitored_ports']))
PY_CHECK_CAPTURE
then
    systemctl restart klipper-capture.service
fi
systemctl enable --now klipper-capture.service klipper-finalize.timer klipper-upload.timer
"$base/current/deployment/aws/klipper/verify.sh" gate
systemctl enable --now klipper-monitor.service klipper-app.service
if ! systemctl start klipper-https.service || ! "$base/current/deployment/aws/klipper/verify.sh"; then
    systemctl stop klipper-app.service
    echo 'Public Klipper stopped because deployment verification failed. Capture remains independent.' >&2
    exit 1
fi
echo 'Klipper Mainsail is on TCP 80, 8080 and HTTPS 443. Dashboard 127.0.0.1:8090 is accessible through SSM.'
echo 'First dashboard login uses temporary admin/admin and requires a password change.'
echo 'Capture, evidence archives, and deployment state are under /data/honeyprint/klipper.'
