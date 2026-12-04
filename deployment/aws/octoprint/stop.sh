#!/usr/bin/env bash
set -euo pipefail
case "${1:-app}" in
    app) exec systemctl stop octoprint-app.service ;;
    capture) exec systemctl stop octoprint-capture.service ;;
    all)
        systemctl stop octoprint-app.service octoprint-monitor.service
        systemctl stop octoprint-finalize.timer octoprint-upload.timer octoprint-capture.service
        ;;
    *) echo 'Usage: stop.sh [app|capture|all]' >&2; exit 2 ;;
esac
