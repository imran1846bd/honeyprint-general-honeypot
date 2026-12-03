#!/usr/bin/env bash
set -euo pipefail
systemctl --no-pager status klipper-app.service klipper-monitor.service klipper-capture.service || true
systemctl list-timers --no-pager 'klipper-*.timer'
mountpoint -q /data/honeyprint
df -h /data/honeyprint
base=/data/honeyprint/klipper
for name in deployment.json state/collector.json; do
    if [[ -f $base/$name ]]; then
        cat "$base/$name"
    fi
done
