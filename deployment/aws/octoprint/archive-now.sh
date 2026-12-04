#!/usr/bin/env bash
set -euo pipefail
exec systemctl start octoprint-finalize.service
