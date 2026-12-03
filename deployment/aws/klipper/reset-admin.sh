#!/usr/bin/env bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run from an interactive terminal with sudo.' >&2; exit 1; }
cd /opt/honeyprint-klipper/current
exec runuser -u hp-monitor -- env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m deployment.aws.klipper.admin recover
