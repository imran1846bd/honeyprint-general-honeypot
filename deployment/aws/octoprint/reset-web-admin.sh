#!/usr/bin/env bash
set -euo pipefail

[[ $EUID == 0 ]] || { echo 'Run with sudo on the OctoPrint EC2 host.' >&2; exit 2; }
mode=prompt
case ${1:-} in
    --generate) mode=generate; shift ;;
    --private-demo) mode=private-demo; shift ;;
esac
[[ $mode != prompt || -t 0 ]] || { echo 'Use an interactive terminal or pass --generate.' >&2; exit 2; }
[[ $# -le 1 ]] || { echo 'Usage: reset-web-admin.sh [--generate|--private-demo] [instance-id]' >&2; exit 2; }
instance_id=${1:-octo_01}
[[ $instance_id =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || { echo 'Invalid instance ID.' >&2; exit 2; }

mountpoint -q /data/honeyprint || { echo 'Evidence volume is not mounted.' >&2; exit 1; }
cd /opt/honeyprint-octoprint/current
runtime="/data/honeyprint/octoprint/interaction_logs/$instance_id"
[[ -f "$runtime/users.yaml" && -x .honeyprint/octoprint-python ]] ||
    { echo "The installed OctoPrint runtime is missing for $instance_id." >&2; exit 1; }

restart_web() {
    systemctl start octoprint-app.service octoprint-https.service
}

systemctl stop octoprint-https.service octoprint-app.service
trap restart_web EXIT
runuser -u hp-octoprint -g hp-interactions -- .honeyprint/octoprint-python -c '
import getpass
import json
import secrets
from pathlib import Path
import sys
from deployment.aws.octoprint.common import atomic_json
from octoprint.access.groups import FilebasedGroupManager
from octoprint.access.users import FilebasedUserManager
from octoprint.settings import settings

base = Path(sys.argv[1])
config = settings(init=True, basedir=str(base))
users = FilebasedUserManager(FilebasedGroupManager(), settings=config)
if users.find_user(userid="admin") is None:
    raise SystemExit("The OctoPrint admin user does not exist.")

mode = sys.argv[2]
if mode == "private-demo":
    password = "admin"
elif mode == "generate":
    password = secrets.token_urlsafe(24)
else:
    password = getpass.getpass("New OctoPrint web password: ")
    if len(password) < 12:
        raise SystemExit("Use at least 12 characters.")
    if password != getpass.getpass("Confirm new password: "):
        raise SystemExit("Passwords did not match.")

users.change_user_password("admin", password)
if not users.check_password("admin", password):
    raise SystemExit("The new password could not be verified.")
credentials = base / "credentials.json"
if credentials.is_file():
    saved = json.loads(credentials.read_text())
    saved.pop("password", None)
    atomic_json(credentials, saved, mode=0o600)
print("OctoPrint web password updated.")
if mode == "generate":
    print(f"OctoPrint web login: admin / {password}")
' "$runtime" "$mode"
demo_marker=/etc/honeyprint-octoprint/private-demo-admin
if [[ $mode == private-demo ]]; then
    install -m 0644 /dev/null "$demo_marker"
elif [[ -e $demo_marker ]]; then
    unlink "$demo_marker"
fi
trap - EXIT
restart_web
