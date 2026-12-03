#!/usr/bin/env bash
set -euo pipefail
# Run after a reviewed git pull in the deployment checkout, as documented.
exec bash "$(dirname -- "${BASH_SOURCE[0]}")/bootstrap.sh" "$@"
