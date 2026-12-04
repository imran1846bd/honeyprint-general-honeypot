#!/usr/bin/env bash
set -euo pipefail
case "${1:-app}" in
    app) exec systemctl start octoprint-monitor.service octoprint-app.service ;;
    capture) exec systemctl start octoprint-capture.service ;;
    *) echo 'Usage: start.sh [app|capture]' >&2; exit 2 ;;
esac
