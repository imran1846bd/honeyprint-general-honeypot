#!/usr/bin/env bash
set -euo pipefail
umask 022
cd /opt/honeyprint-klipper/current
.venv/bin/python -c 'from deployment.aws.klipper.common import require_mount; require_mount()'
.venv/bin/python -m dashboard.geoip_update --runtime-dir /data/honeyprint/klipper --public-read
systemctl try-restart klipper-monitor.service
