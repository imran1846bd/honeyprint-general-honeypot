#!/usr/bin/env bash
set -euo pipefail
case "${1:-app}" in
    app) exec systemctl stop klipper-app.service ;;
    capture) exec systemctl stop klipper-capture.service ;;
    all)
        systemctl stop klipper-app.service klipper-monitor.service
        systemctl stop klipper-finalize.timer klipper-upload.timer klipper-capture.service
        ;;
    *) echo 'Usage: stop.sh [app|capture|all]' >&2; exit 2 ;;
esac
