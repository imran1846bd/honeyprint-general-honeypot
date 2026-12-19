# Update the existing OctoPrint EC2 instance

This procedure deploys the committed OctoPrint branch. The Mac checkout and its student exercises remain untouched. The release is built from the EC2 checkout's Git HEAD. Local Mac files and uncommitted changes are outside that release.

Finish any active print before updating. Run this block on the existing OctoPrint EC2 instance after SSH login. It assumes the checkout already exists at ~/honeyprint-general-honeypot and the evidence volume is mounted at /data/honeyprint. Keep port 8090 out of public ingress.

```bash
(
  set -euo pipefail
  cd ~/honeyprint-general-honeypot
  test "$(git branch --show-current)" = octoprint
  test -z "$(git status --porcelain --untracked-files=no)"
  findmnt --mountpoint /data/honeyprint
  sudo test -s /data/honeyprint/octoprint/deployment.json
  sudo test -f /data/honeyprint/octoprint/interaction_logs/events.sqlite3
  sudo test -s /etc/honeyprint-octoprint/config.json
  if sudo test -e /etc/honeyprint-octoprint/dashboard-public-ip; then
    printf '%s\n' 'Dashboard public binding is configured. Restore private access before updating.' >&2
    exit 1
  fi

  git pull --ff-only origin octoprint
  git log -1 --oneline
  sudo bash deployment/aws/octoprint/preflight.sh
  sudo bash deployment/aws/octoprint/update.sh
  sudo bash deployment/aws/octoprint/verify.sh
  sudo systemctl is-active octoprint-app.service octoprint-monitor.service octoprint-capture.service
  curl --fail --silent --show-error --max-time 8 http://127.0.0.1:8090/health
)
```

The existing installer preserves the deployment metadata, week numbering, evidence volume and saved settings. Running without configuration switches retains the saved decoy and S3 settings. The update restarts services and may rotate the current capture. Existing interaction databases, PCAP segments and archives remain under /data/honeyprint/octoprint/.

From the Mac, connect to the existing SSH host with local forwarding and leave the Terminal running.

```bash
ssh -N -o ExitOnForwardFailure=yes \
  -i ~/Desktop/aws-server-credential/honeyprint-klipper-us.pem \
  -L 127.0.0.1:18090:127.0.0.1:8090 \
  ubuntu@ec2-3-139-221-182.us-east-2.compute.amazonaws.com
```

Use the correct key or hostname if either changed. Open http://127.0.0.1:18090/ on the Mac. This guide was checked against the branch's installer. It has not been executed on your EC2 instance.
