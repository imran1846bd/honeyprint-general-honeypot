#!/usr/bin/env bash
set -euo pipefail
systemctl --no-pager status octoprint-app.service octoprint-monitor.service octoprint-capture.service || true
systemctl list-timers --no-pager 'octoprint-*.timer'
mountpoint -q /data/honeyprint
df -h /data/honeyprint
base=/data/honeyprint/octoprint
for name in deployment.json state/collector.json; do
    if [[ -f $base/$name ]]; then
        cat "$base/$name"
    fi
done
