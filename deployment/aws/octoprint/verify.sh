#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin PYTHONDONTWRITEBYTECODE=1
base=/opt/honeyprint-octoprint/current
cd "$base"
[[ $EUID == 0 ]] || { echo 'Run verify with sudo.' >&2; exit 1; }
python3 -m deployment.aws.octoprint.host mount
nft list chain inet honeyprint_octoprint output >/dev/null
systemctl is-active --quiet octoprint-guard.service
for attempt in {1..40}; do
    if python3 - "$(systemctl show -p MainPID --value octoprint-capture.service)" <<'PY'
from datetime import datetime, timedelta
import sys
from deployment.aws.octoprint.common import ROOT, now, read_json
s = read_json(ROOT / 'state' / 'collector.json', {})
raise SystemExit(not (s.get('status') == 'running' and s.get('collector_pid') == int(sys.argv[1]) and
    now() - datetime.fromisoformat(s['updated_at']) < timedelta(seconds=40)))
PY
    then break; fi
    if [[ $attempt == 40 ]]; then
        echo 'Packet capture did not become ready.' >&2; exit 1
    fi
    sleep 1
done
systemctl is-active --quiet octoprint-capture.service
runuser -u hp-octoprint -- python3 - <<'PY'
import os
import socket
from pathlib import Path
root = Path('/data/honeyprint/octoprint')
for name in ('active', 'segments', 'pcap', 'archives', 'collector_logs', 'upload_state'):
    if os.access(root / name, os.R_OK | os.X_OK):
        raise SystemExit(f'Public workload can access private {name}')
for address, port in [('169.254.169.254', 80), ('127.0.0.1', 8090)]:
    try:
        with socket.create_connection((address, port), timeout=2):
            raise SystemExit(f'Public workload unexpectedly connected to {address}:{port}')
    except OSError:
        pass
PY
if [[ ${1:-} == gate ]]; then exit 0; fi

.venv/bin/python - <<'PY'
import http.client
import json
import os
from pathlib import Path
from time import monotonic, sleep

import yaml

from deployment.env_config import read_env

values = read_env(Path('/etc/honeyprint-octoprint/app.env'))
instance_id = values.get('HONEYPRINT_INSTANCE_ID') or 'octo_01'
if instance_id == 'auto':
    instance_id = 'octo_01'
if Path(instance_id).name != instance_id or instance_id in ('.', '..'):
    raise SystemExit('Invalid OctoPrint instance ID in app.env.')
credentials_path = Path('/data/honeyprint/octoprint/interaction_logs') / instance_id / 'credentials.json'

def ready():
    credentials = json.loads(credentials_path.read_text())
    headers = {'X-Api-Key': credentials['api_key']}

    def get(path):
        connection = http.client.HTTPConnection('127.0.0.1', 8081, timeout=2)
        try:
            connection.request('GET', path, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError('OctoPrint API is not ready')
            return json.load(response)
        finally:
            connection.close()

    version = get('/api/version')
    connection = get('/api/connection')['current']
    flags = get('/api/printer')['state']['flags']
    # Stock activity can start printing before deployment verification runs.
    connected = any(flags.get(name, False) for name in ('operational', 'printing', 'paused'))
    # Visitor-facing API responses use the audit plugin's serial-port alias.
    return (version.get('server') and connection['port'] in ('VIRTUAL', '/dev/ttyUSB0')
            and connected and not flags.get('error') and not flags.get('closedOrError'))

deadline = monotonic() + 240
while monotonic() < deadline:
    try:
        if ready():
            break
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        # OctoPrint's intermediary startup server can return a bare 404 body.
        pass
    sleep(1)
else:
    raise SystemExit('OctoPrint did not become ready. Review journalctl -u octoprint-app.')

if values.get('HONEYPRINT_CAMERA_ENABLED', 'false').lower() == 'true':
    native_config = yaml.safe_load(credentials_path.with_name('config.yaml').read_text())
    renderer = native_config.get('webcam', {}).get('ffmpeg')
    if not renderer or not Path(renderer).is_file() or not os.access(renderer, os.X_OK):
        raise SystemExit('OctoPrint Timelapse requires an executable FFmpeg in its native configuration.')
PY
for port in 80 8080; do
    curl --noproxy '*' --max-time 5 -fsS -o /dev/null "http://127.0.0.1:$port/"
done
pin=$(openssl x509 -in /etc/honeyprint-octoprint/tls/server.crt -pubkey -noout |
    openssl pkey -pubin -outform DER | openssl dgst -sha256 -binary | openssl base64 -A)
curl --noproxy '*' --max-time 5 --insecure --pinnedpubkey "sha256//$pin" -fsS -o /dev/null \
    https://127.0.0.1/
systemctl is-active --quiet octoprint-https.service
# Type=exec reports started before the dashboard finishes imports and opens its socket.
dashboard_deadline=$((SECONDS + 120))
until curl --noproxy '*' --max-time 3 -fsS -o /dev/null http://127.0.0.1:8090/health 2>/dev/null; do
    if (( SECONDS >= dashboard_deadline )); then
        echo 'Dashboard readiness timed out. Inspect journalctl -u octoprint-monitor.service.' >&2
        exit 1
    fi
    sleep 1
done
[[ $(curl --noproxy '*' --max-time 5 -sS -w '%{http_code}' -o /dev/null http://127.0.0.1:8090/api/events) == 200 ]]
[[ $(curl --noproxy '*' --max-time 5 -sS -w '%{http_code}' -o /dev/null http://127.0.0.1:8090/) == 200 ]]
dashboard_bind=$(.venv/bin/python -c 'from deployment.aws.octoprint.common import dashboard_public_ip; print("0.0.0.0:8090" if dashboard_public_ip() else "127.0.0.1:8090")')
[[ $(ss -ltnH '( sport = :8090 )' | awk '{print $4}') == "$dashboard_bind" ]]
[[ $(ss -ltnH '( sport = :8081 )' | awk '{print $4}') == 127.0.0.1:8081 ]]
.venv/bin/python - <<'PY'
import http.client
from pathlib import Path
import subprocess
from deployment.env_config import read_env

settings = read_env(Path('/etc/honeyprint-octoprint/app.env'))
listeners = subprocess.check_output(['ss', '-ltnH', '( sport = :8082 )'], text=True)
addresses = [row.split()[3] for row in listeners.splitlines()]
if any(address != '127.0.0.1:8082' for address in addresses):
    raise SystemExit('OctoPrint webcam must listen on loopback.')
if settings.get('HONEYPRINT_CAMERA_ENABLED', 'false').lower() != 'true':
    raise SystemExit(0)
if addresses != ['127.0.0.1:8082']:
    raise SystemExit('OctoPrint webcam is enabled but its listener is missing on TCP 8082.')

connection = http.client.HTTPConnection('127.0.0.1', 8082, timeout=5)
try:
    connection.request('GET', '/snapshot')
    with connection.getresponse() as response:
        if (response.status != 200
                or response.headers.get_content_type() != 'image/jpeg'
                or response.read(2) != b'\xff\xd8'):
            raise SystemExit('OctoPrint webcam did not serve a JPEG snapshot on loopback TCP 8082.')
finally:
    connection.close()

for port in (80, 8080):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request('GET', '/webcam/stream')
        with connection.getresponse() as response:
            if (response.status != 200
                    or response.headers.get_content_type() != 'multipart/x-mixed-replace'
                    or b'\xff\xd8' not in response.read(256)):
                raise SystemExit(f'OctoPrint webcam did not serve a JPEG stream on TCP {port}.')
    finally:
        connection.close()
PY
python3 - <<'PY'
import socket
from time import monotonic, sleep
from deployment.aws.octoprint.common import DECOY_LISTEN_PORTS, DECOY_PORTS, config

enabled = config()['decoys']
pending = {name: port for name, port in DECOY_LISTEN_PORTS.items() if enabled[name]}
# Decoys start only after OctoPrint, the dashboard and analysis are up.
deadline = monotonic() + 150
while pending:
    for name, port in list(pending.items()):
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                pass
            if DECOY_PORTS[name] != port:
                with socket.create_connection(('127.0.0.1', DECOY_PORTS[name]), timeout=1):
                    pass
        except OSError:
            continue
        print(f'{name} decoy ready on TCP {DECOY_PORTS[name]}')
        del pending[name]
    if pending:
        if monotonic() >= deadline:
            services = ', '.join(f'{name} (listener {port}, service {DECOY_PORTS[name]})'
                                 for name, port in pending.items())
            raise SystemExit(f'Decoy readiness timed out: {services}. Review journalctl -u octoprint-app.')
        sleep(1)
PY
systemctl is-active --quiet octoprint-monitor.service octoprint-app.service
echo 'Capture, containment, OctoPrint virtual printer, and interaction dashboard verified.'
