#!/usr/bin/env bash
set -euo pipefail
umask 022
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin
export PYTHONDONTWRITEBYTECODE=1 DEBIAN_FRONTEND=noninteractive
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)
cd "$repo"
[[ $EUID == 0 ]] || { echo 'Run bootstrap with sudo.' >&2; exit 1; }
[[ $# != 1 || $1 != --help ]] || {
    echo 'Usage: sudo bash deployment/aws/octoprint/bootstrap.sh [--no-s3 | --s3-bucket NAME] [--region REGION] [--file CONFIG] [--enable-decoys]'
    exit 0
}
exec 9>/run/lock/honeyprint-octoprint-bootstrap.lock
flock -n 9 || { echo 'Another OctoPrint bootstrap is running.' >&2; exit 1; }
python3 -m deployment.aws.octoprint.host preflight
backup_mode=$(python3 -m deployment.aws.octoprint.host check-config "$@")
base=/opt/honeyprint-octoprint
settings=/etc/honeyprint-octoprint
data=/data/honeyprint/octoprint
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
printf 'wireshark-common wireshark-common/install-setuid boolean false\n' | debconf-set-selections
systemctl mask --now nginx.service || true
apt-get install -y --no-install-recommends ca-certificates curl git iproute2 nftables \
    python3 python3-venv python3-dev build-essential tcpdump tshark openssl nginx util-linux ffmpeg
if [[ $backup_mode == s3 ]]; then
    if ! aws --version 2>&1 | grep -q '^aws-cli/2\.'; then
        apt-get install -y --no-install-recommends unzip
        curl --proto '=https' --tlsv1.2 --fail --silent --show-error \
            https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip -o "$scratch/aws.zip"
        unzip -q "$scratch/aws.zip" -d "$scratch"
        "$scratch/aws/install" --update
    fi
fi
command -v tcpdump tshark mergecap capinfos nginx

for group in hp-interactions hp-evidence; do
    getent group "$group" >/dev/null || groupadd --system "$group"
done
for account in hp-octoprint hp-capture hp-monitor hp-https; do
    if ! id "$account" >/dev/null 2>&1; then
        useradd --system --no-create-home --shell /usr/sbin/nologin "$account"
    fi
done
usermod -aG hp-interactions hp-octoprint
usermod -aG hp-evidence hp-monitor
if id -nG hp-octoprint | grep -Eq '(^| )(docker|sudo|adm|hp-evidence)( |$)'; then
    echo 'OctoPrint workload has a privileged or evidence group.' >&2; exit 1
fi
install -d -m 0755 "$base/releases" "$settings"
chmod 0711 /data/honeyprint
install -d -m 0711 "$data"
for directory in state active segments pcap archives collector_logs analysis upload_state; do
    install -d -o hp-capture -g hp-evidence -m 2750 "$data/$directory"
done
install -d -o hp-octoprint -g hp-interactions -m 2770 "$data/interaction_logs"
install -d -o hp-monitor -g hp-monitor -m 0700 "$data/admin"
python3 -m deployment.aws.octoprint.host configure "$@"
python3 -m deployment.aws.octoprint.host prepare-https
install -m 0644 deployment/aws/octoprint/nginx.conf "$settings/nginx.conf"
install -d -o hp-https -g hp-https -m 0750 /run/honeyprint-octoprint-web
nginx -t -c "$settings/nginx.conf"
chown -R hp-https:hp-https /run/honeyprint-octoprint-web
chmod 0644 "$data/deployment.json"

# Build from the reviewed checkout into a separate release. Runtime evidence
# stays on EBS and is never copied into the release.
release=$(mktemp -d "$base/releases/release-XXXXXXXX")
chmod 0755 "$release"
# Build the release from committed files in the selected Git checkout.
git -c "safe.directory=$repo" archive --format=tar HEAD |
    tar --no-same-owner --no-same-permissions -xf - -C "$release"
install -d -m 0755 "$release/.honeyprint"
install -d -o hp-octoprint -g hp-interactions -m 0700 "$release/.honeyprint/launch"
cd "$release"
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-ml.txt -r deployment/aws/octoprint/requirements.txt

# Build the checked-in OctoPrint source once, under this immutable release.
# Invoke Python at its venv path so it finds the adjacent pyvenv.cfg.
.venv/bin/python - <<'PY' > "$scratch/octoprint.env"
import os
from pathlib import Path
from deployment.bootstrap import install_selected
from deployment.platform_config import load_platform_settings
source = load_platform_settings('octoprint', Path.cwd())['HONEYPRINT_OCTOPRINT_SOURCE']
python = install_selected({'instances': [{'platform': 'octoprint'}]}, octoprint_source=source or None)
print('OCTOPRINT_PYTHON=' + str(python))
for key in ('_HONEYPRINT_OCTOPRINT_VERSION', '_HONEYPRINT_OCTOPRINT_SOURCE_SHA256', '_HONEYPRINT_OCTOPRINT_SOURCE_DIR'):
    if key in os.environ:
        print(key + '=' + os.environ[key])
PY
python_path=$(sed -n 's/^OCTOPRINT_PYTHON=//p' "$scratch/octoprint.env")
[[ -x $python_path ]] || { echo 'OctoPrint Python build is unavailable.' >&2; exit 1; }
launcher="$release/.honeyprint/octoprint-python"
printf '#!/bin/bash\nexec %q "$@"\n' "$python_path" > "$launcher"
chmod 0755 "$launcher"
grep '^_HONEYPRINT_' "$scratch/octoprint.env" > "$scratch/engine.env" || true

if [[ ! -e $settings/app.env ]]; then
    .venv/bin/python - <<'PY_ENV' > "$scratch/app.env"
from pathlib import Path
from deployment.aws.octoprint.common import config

template = Path('deployment/aws/octoprint/app.env.example').read_text()
for name, enabled in config()['decoys'].items():
    flag = f'HONEYPRINT_{name.upper()}_ENABLED='
    template = template.replace(flag + 'false', flag + str(enabled).lower())
print(template, end='')
PY_ENV
    install -m 0640 -o root -g hp-interactions "$scratch/app.env" "$settings/app.env"
fi
.venv/bin/python - <<'PY'
from pathlib import Path
from deployment.env_config import read_env
from deployment.aws.octoprint.common import config
values = read_env(Path('/etc/honeyprint-octoprint/app.env'))
expected = {'HONEYPRINT_PLATFORM': 'octoprint', 'HONEYPRINT_PORT': '8081',
    'HONEYPRINT_RUNTIME_DIR': '/data/honeyprint/octoprint/interaction_logs',
    'HONEYPRINT_OCTOPRINT_SOURCE': '', 'HONEYPRINT_ANALYST_ENABLED': 'false',
    'HONEYPRINT_CAMERA_SOURCE': 'auto',
    'HONEYPRINT_OCTOPRINT_PYTHON': '/opt/honeyprint-octoprint/current/.honeyprint/octoprint-python'}
for name, value in expected.items():
    if values.get(name) != value:
        raise SystemExit(f'{name} must remain {value} in the EC2 app.env')
cfg = config()
for service, port in {'ssh': 2223, 'mqtt': 1883, 'telnet': 2323}.items():
    for suffix, value in {'ENABLED': str(cfg['decoys'][service]).lower(), 'PORT': str(port), 'HOST': '0.0.0.0'}.items():
        key = f'HONEYPRINT_{service.upper()}_{suffix}'
        if values.get(key) != value:
            raise SystemExit(f'{key} must match EC2 config: {value}')
PY

# Initialize the interaction and analysis databases for the private dashboard.
runuser -u hp-octoprint -g hp-interactions -- "$release/.venv/bin/python" - <<'PY'
import os
from pathlib import Path
from contextlib import closing
from telemetry.sqlite_storage import SQLiteStorage
from telemetry.analysis.alerts import AlertStore
from telemetry.analysis.ml_service import open_store
os.umask(0o007)
runtime = Path('/data/honeyprint/octoprint/interaction_logs')
with SQLiteStorage(runtime / 'events.sqlite3'), AlertStore(runtime / 'analysis.sqlite3'):
    pass
with closing(open_store(runtime / 'analysis.sqlite3')):
    pass
PY
runuser -u hp-monitor -- "$release/.venv/bin/python" -m deployment.aws.octoprint.admin initialize
runuser -u hp-capture -g hp-evidence -- env AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \
    "$release/.venv/bin/python" - <<'PY'
from deployment.aws.octoprint.backup import S3Backup
from deployment.aws.octoprint.common import ROOT, config, read_json
cfg = config()
if cfg['s3']['bucket']:
    identity = read_json(ROOT / 'deployment.json')
    S3Backup(cfg['s3'], identity).manifest('_preflight.json',
        {'deployment_id': identity['deployment_id'], 'probe': 'HoneyPrint S3 write/read'})
PY

for unit in octoprint-https.service octoprint-app.service octoprint-monitor.service; do
    if systemctl is-active --quiet "$unit"; then systemctl stop "$unit"; fi
done
install -m 0644 deployment/aws/octoprint/systemd/* /etc/systemd/system/
install -m 0644 "$scratch/engine.env" "$settings/engine.env"
link="$base/.current-${release##*/}"
ln -s "$release" "$link"
mv -Tf "$link" "$base/current"
systemctl daemon-reload
systemctl restart octoprint-guard.service
systemctl enable octoprint-capture.service
systemctl restart octoprint-capture.service
systemctl enable --now octoprint-finalize.timer octoprint-upload.timer
"$base/current/deployment/aws/octoprint/verify.sh" gate
systemctl enable --now octoprint-monitor.service octoprint-app.service
if ! systemctl start octoprint-https.service || ! "$base/current/deployment/aws/octoprint/verify.sh"; then
    systemctl stop octoprint-app.service
    echo 'Public OctoPrint stopped because deployment verification failed; capture remains independent.' >&2
    exit 1
fi
echo 'OctoPrint is on TCP 80, 8080 and HTTPS 443. Dashboard uses TCP 8090; dashboard-public-ip enables direct access.'
echo 'The interaction dashboard opens directly without a login.'
echo 'Capture, evidence archives and deployment state are under /data/honeyprint/octoprint.'
