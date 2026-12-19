#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin PYTHONDONTWRITEBYTECODE=1
base=/opt/honeyprint-klipper/current
cd "$base"
[[ $EUID == 0 ]] || { echo 'Run verify with sudo.' >&2; exit 1; }
python3 -m deployment.aws.klipper.host mount
nft list chain inet honeyprint_klipper output >/dev/null
systemctl is-active --quiet klipper-guard.service
for attempt in {1..40}; do
    if python3 - "$(systemctl show -p MainPID --value klipper-capture.service)" <<'PY'
from datetime import datetime, timedelta
import sys
from deployment.aws.klipper.common import ROOT, now, read_json
s = read_json(ROOT / 'state' / 'collector.json', {})
raise SystemExit(not (s.get('status') == 'running' and s.get('collector_pid') == int(sys.argv[1]) and
    now() - datetime.fromisoformat(s['updated_at']) < timedelta(seconds=40)))
PY
    then break
    fi
    if [[ $attempt == 40 ]]; then
        echo 'Packet capture did not become ready. Review journalctl -u klipper-capture.' >&2
        exit 1
    fi
    sleep 1
done
systemctl is-active --quiet klipper-capture.service

uid=$(id -u hp-klipper)
engine=(runuser -u hp-klipper -- env "DOCKER_HOST=unix:///run/user/$uid/docker.sock" docker)
"${engine[@]}" info --format '{{json .SecurityOptions}}' | grep -q 'rootless'
if runuser -u hp-klipper -- test -w /run/docker.sock; then
    echo 'The public application has access to the rootful Docker socket.' >&2
    exit 1
fi
runuser -u hp-klipper -- python3 - <<'PY'
import os
import socket
from pathlib import Path
root = Path('/data/honeyprint/klipper')
for name in ('admin', 'active', 'segments', 'pcap', 'archives', 'collector_logs', 'upload_state'):
    if os.access(root / name, os.R_OK | os.X_OK):
        raise SystemExit(f'Public workload can access private {name}')
for address, port in [('169.254.169.254', 80), ('127.0.0.1', 8090)]:
    try:
        with socket.create_connection((address, port), timeout=2):
            raise SystemExit(f'Public workload unexpectedly connected to {address}:{port}')
    except OSError:
        pass
PY
if [[ ${1:-} == gate ]]; then
    if [[ ${2:-} == start ]]; then
        mapfile -t stale < <("${engine[@]}" ps -aq --filter 'label=org.honeyprint.aws.klipper')
        if (( ${#stale[@]} )); then
            "${engine[@]}" rm -f "${stale[@]}"
        fi
    fi
    exit 0
fi

# Klipper and its simulated MCU can need a few minutes on a small instance after a restart.
last_state=unknown
for attempt in {1..240}; do
    info=$(curl --noproxy '*' --max-time 2 -fsS http://127.0.0.1:8080/server/info 2>/dev/null || true)
    last_state=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["result"]["klippy_state"])' <<< "$info" 2>/dev/null || echo unreachable)
    if [[ $last_state == ready ]]; then
        break
    fi
    if [[ $attempt == 240 ]]; then
        echo "Moonraker did not report Klipper ready (last state: $last_state)." >&2
        exit 1
    fi
    sleep 1
done
for port in 80 8080; do
    mainsail=$(curl --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:$port/")
    grep -qi mainsail <<< "$mainsail"
    curl --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:$port/config.json" |
        python3 -c 'import json,sys; assert json.load(sys.stdin)["port"] == int(sys.argv[1])' "$port"
    curl --noproxy '*' --max-time 5 -fsS "http://127.0.0.1:$port/server/info" |
        python3 -c 'import json,sys; assert json.load(sys.stdin)["result"]["klippy_state"] == "ready"'
done
pin=$(openssl x509 -in /etc/honeyprint-klipper/tls/server.crt -pubkey -noout |
    openssl pkey -pubin -outform DER | openssl dgst -sha256 -binary | openssl base64 -A)
# Verify the provisioned key over localhost even when its certificate is for the public IP.
https=(curl --noproxy '*' --max-time 5 --insecure --pinnedpubkey "sha256//$pin" -fsS)
mainsail=$("${https[@]}" https://127.0.0.1/)
grep -qi mainsail <<< "$mainsail"
"${https[@]}" https://127.0.0.1/config.json |
    python3 -c 'import json,sys; assert json.load(sys.stdin)["port"] == 443'
"${https[@]}" https://127.0.0.1/server/info |
    python3 -c 'import json,sys; assert json.load(sys.stdin)["result"]["klippy_state"] == "ready"'
systemctl is-active --quiet klipper-https.service
# Wait for the monitor socket after systemd starts the Python process.
dashboard_deadline=$((SECONDS + 120))
until curl --noproxy '*' --max-time 3 -fsS -o /dev/null http://127.0.0.1:8090/health 2>/dev/null; do
    if (( SECONDS >= dashboard_deadline )); then
        echo 'Dashboard readiness timed out. Inspect journalctl -u klipper-monitor.service.' >&2
        exit 1
    fi
    sleep 1
done
[[ $(curl --noproxy '*' --max-time 5 -sS -w '%{http_code}' -o /dev/null http://127.0.0.1:8090/api/events) == 200 ]]
[[ $(curl --noproxy '*' --max-time 5 -sS -w '%{http_code}' -o /dev/null http://127.0.0.1:8090/) == 200 ]]
dashboard_bind=$(.venv/bin/python -c 'from deployment.aws.klipper.common import dashboard_public_ip; print("0.0.0.0:8090" if dashboard_public_ip() else "127.0.0.1:8090")')
[[ $(ss -ltnH '( sport = :8090 )' | awk '{print $4}') == "$dashboard_bind" ]]
python3 - <<'PY_SERVICES'
import socket
import time
from deployment.aws.klipper.common import DECOY_PORTS, config

enabled = config()['decoys']
for service, port in DECOY_PORTS.items():
    if not enabled[service]:
        continue
    # Decoys start after the printer stack, dashboard and analysis; allow ~150 s.
    for attempt in range(600):
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                break
        except OSError:
            if attempt == 599:
                raise SystemExit(f'{service} decoy did not listen on TCP {port}')
            time.sleep(0.25)
    print(f'{service} decoy ready on TCP {port}')
PY_SERVICES
mapfile -t containers < <("${engine[@]}" ps --filter 'label=org.honeyprint.owner' --format '{{.ID}}')
[[ ${#containers[@]} == 1 ]]
"${engine[@]}" inspect --format '{{json .HostConfig}}' "${containers[0]}" | python3 -c '
import json, sys
c=json.load(sys.stdin)
assert c["NetworkMode"] == "none" and c["ReadonlyRootfs"] and not c["Privileged"]
assert not c.get("Binds") and not c.get("Devices") and not c.get("PortBindings")
assert "ALL" in c["CapDrop"] and "no-new-privileges" in c["SecurityOpt"]
assert 0 < c["Memory"] <= 1024**3 and 0 < c["PidsLimit"] <= 128
'
systemctl is-active --quiet klipper-monitor.service klipper-app.service
echo 'Capture, containment, Moonraker, Klipper readiness, and private dashboard verified.'
