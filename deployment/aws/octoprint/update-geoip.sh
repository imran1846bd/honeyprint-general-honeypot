#!/usr/bin/env bash
set -euo pipefail
umask 022
cd /opt/honeyprint-octoprint/current
.venv/bin/python -c 'from deployment.aws.octoprint.common import require_mount; require_mount()'
.venv/bin/python -m dashboard.geoip_update --runtime-dir /data/honeyprint/octoprint --public-read
systemctl try-restart octoprint-monitor.service
