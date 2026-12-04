#!/usr/bin/env bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run retry-upload with sudo.' >&2; exit 1; }
cd /opt/honeyprint-octoprint/current
umask 027
exec runuser -u hp-capture -g hp-evidence -- env PYTHONDONTWRITEBYTECODE=1 AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \
    .venv/bin/python -m deployment.aws.octoprint.backup --force
