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

for attempt in {1..90}; do
    if curl --noproxy '*' --max-time 2 -fsS http://127.0.0.1:8081/api/version 2>/dev/null |
        python3 -c 'import json,sys; assert json.load(sys.stdin)["server"]' 2>/dev/null; then
        break
    fi
    if [[ $attempt == 90 ]]; then
        echo 'OctoPrint did not become ready. Review journalctl -u octoprint-app.' >&2
        exit 1
    fi
    sleep 1
done
python3 - <<'PY'
import json
from pathlib import Path
from urllib.request import Request, urlopen
root = Path('/data/honeyprint/octoprint/interaction_logs')
files = list(root.glob('*/credentials.json'))
assert len(files) == 1, 'Expected one managed OctoPrint credential file'
credentials = json.loads(files[0].read_text())
headers = {'X-Api-Key': credentials['api_key']}
for path in ('/api/connection', '/api/printer'):
    with urlopen(Request('http://127.0.0.1:8081' + path, headers=headers), timeout=5) as response:
        data = json.load(response)
    if path == '/api/connection':
        assert data['current']['port'] == 'VIRTUAL'
    else:
        assert data['state']['flags']['operational']
PY
for port in 80 8080; do
    curl --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:$port/api/version" |
        python3 -c 'import json,sys; assert json.load(sys.stdin)["server"]'
done
pin=$(openssl x509 -in /etc/honeyprint-octoprint/tls/server.crt -pubkey -noout |
    openssl pkey -pubin -outform DER | openssl dgst -sha256 -binary | openssl base64 -A)
curl --noproxy '*' --max-time 5 --insecure --pinnedpubkey "sha256//$pin" -fsS \
    https://127.0.0.1/api/version |
    python3 -c 'import json,sys; assert json.load(sys.stdin)["server"]'
systemctl is-active --quiet octoprint-https.service
[[ $(curl --noproxy '*' --max-time 5 -sS -w '%{http_code}' -o /dev/null http://127.0.0.1:8090/api/events) == 200 ]]
[[ $(curl --noproxy '*' --max-time 5 -sS -w '%{http_code}' -o /dev/null http://127.0.0.1:8090/) == 200 ]]
[[ $(ss -ltnH '( sport = :8090 )' | awk '{print $4}') == 127.0.0.1:8090 ]]
[[ $(ss -ltnH '( sport = :8081 )' | awk '{print $4}') == 127.0.0.1:8081 ]]
python3 - <<'PY'
import socket
from deployment.aws.octoprint.common import DECOY_PORTS, config
for name, port in DECOY_PORTS.items():
    if config()['decoys'][name]:
        with socket.create_connection(('127.0.0.1', port), timeout=2):
            print(f'{name} decoy ready on TCP {port}')
PY
systemctl is-active --quiet octoprint-monitor.service octoprint-app.service
echo 'Capture, containment, OctoPrint virtual printer, and private dashboard verified.'
