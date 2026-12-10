#!/usr/bin/env bash
set -euo pipefail
# Run from the newer reviewed EC2 package.
exec bash "$(dirname -- "${BASH_SOURCE[0]}")/bootstrap.sh" "$@"
