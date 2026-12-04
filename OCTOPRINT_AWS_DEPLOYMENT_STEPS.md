# HoneyPrint OctoPrint on AWS EC2

This deploys **managed native OctoPrint with its Virtual Printer**, the audit
bridge, SSH/Telnet/MQTT decoys, an independent host PCAP recorder, daily and
weekly evidence organization, and a private analyst dashboard. It is a
separate deployment from the Klipper EC2 instance. No physical printer is
connected. The OctoPrint UI is public on TCP 80 and 8080, HTTPS on 443; the
OctoPrint backend listens only on 127.0.0.1:8081. The dashboard listens only
on 127.0.0.1:8090 and is reached by an SSH or SSM tunnel, without an
application login. Bootstrap runs native Python and systemd services on Ubuntu.
Docker is not required.

## 1. Create the instance and evidence disk

In the chosen AWS Region, create a new EC2 key pair and launch Ubuntu Server
24.04 LTS **x86-64** with at least 2 vCPUs and 4 GiB RAM (for example,
`t3.medium`). Use an encrypted root EBS volume, such as 30 GiB. Require
IMDSv2 with hop limit 1. Allocate an Elastic IP in the same Region and
associate it **before** bootstrap, so the generated HTTPS certificate refers
to the final address. Create a separate encrypted gp3 evidence volume in the
instance's Availability Zone, attach it, and turn off Delete on termination
for that volume if evidence must survive instance deletion. A 150 GiB volume
matches the previous study; choose capacity from your retention estimate.

Keep TCP 22 limited to the administrator's IP during initial setup. Add
TCP 2222 from the administrator's IP before moving administrative SSH.
After deployment verification, allow TCP 22, 23 and 1883 from the
approved decoy audience and TCP 80, 8080 and 443 from the approved web
audience. Keep backend ports 2223 and 2323 and dashboard port 8090 private.
All public service traffic crosses the instance's external interface and
is eligible for the service-port PCAP filter. Review AWS charges for EC2,
EBS and public IPv4 before leaving the instance running.

## 2. Connect and clone the OctoPrint branch

On the Mac, save the new Region's PEM key under
`~/Desktop/aws-server-credential/`, then run:

```bash
chmod 400 ~/Desktop/aws-server-credential/NEW_KEY.pem
ssh -i ~/Desktop/aws-server-credential/NEW_KEY.pem ubuntu@NEW_ELASTIC_IP
```

Before deploying the SSH decoy, move Ubuntu's socket-activated admin SSH
to TCP 2222. Add 2222 to the Security Group from your IP first, and keep
the original session open while testing the new route.

```bash
sudo systemctl is-active ssh.socket
sudo install -d -m 0755 /etc/systemd/system/ssh.socket.d
printf '[Socket]\nListenStream=\nListenStream=0.0.0.0:22\nListenStream=0.0.0.0:2222\n' |
  sudo tee /etc/systemd/system/ssh.socket.d/99-honeyprint-admin.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart ssh.socket ssh.service
```

On the Mac, verify a second login with `ssh -p 2222 -i PATH_TO_KEY ubuntu@NEW_ELASTIC_IP`.
From that verified session, remove TCP 22 from the admin socket.

```bash
printf '[Socket]\nListenStream=\nListenStream=0.0.0.0:2222\n' |
  sudo tee /etc/systemd/system/ssh.socket.d/99-honeyprint-admin.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart ssh.socket ssh.service
sudo ss -ltnp '( sport = :22 or sport = :2222 )'
```

Confirm a fresh admin login on 2222 before deploying. OctoPrint bootstrap
restarts the recorder to apply the new public ports to the PCAP filter.

On the new EC2 instance:

```bash
sudo apt-get update
sudo apt-get install -y git
git clone --branch octoprint --single-branch \
  https://github.com/imran1846bd/honeyprint-general-honeypot.git
cd ~/honeyprint-general-honeypot
git branch --show-current
lsblk -o NAME,PATH,SIZE,FSTYPE,MODEL,SERIAL,MOUNTPOINTS
```

`git branch --show-current` must print `octoprint`. From `lsblk`, identify
the new, blank evidence EBS disk by size **and EBS serial**. Do not use the
root disk. Substitute its actual path below; `/dev/nvme1n1` is an example.

```bash
sudo wipefs -n /dev/nvme1n1
sudo bash deployment/aws/octoprint/prepare-storage.sh \
  /dev/nvme1n1 --format-blank
findmnt /data/honeyprint
sudo bash deployment/aws/octoprint/preflight.sh
```

`--format-blank` erases the selected disk. Use it only after verifying the
new disk is blank and is the evidence disk. The storage helper refuses the
root disk, existing signatures and unsafe mounts. An already prepared
evidence disk can be reused by omitting `--format-blank`.

## 3. Common `.env` and OctoPrint YAML

The bootstrap creates the active common environment file at
`/etc/honeyprint-octoprint/app.env` from
`deployment/aws/octoprint/app.env.example`. That installed file is kept on
later updates. Inspect or edit it before starting another version:

```bash
sudo nano /etc/honeyprint-octoprint/app.env
```

Use it for `HONEYPRINT_PRINTER_NAME`, build width/depth/height, nozzle,
heated bed, preheat, capture flags and analysis settings. The
deployment requires `HONEYPRINT_PLATFORM=octoprint`, internal
`HONEYPRINT_PORT=8081`, runtime path
`/data/honeyprint/octoprint/interaction_logs`,
`HONEYPRINT_ANALYST_ENABLED=false`, and the source/Python lines shown in
the template. Do not change these fixed fields: the proxy, evidence services
and private dashboard depend on them. In particular, `ANALYST_ENABLED=false`
only disables a second dashboard inside the application; the dedicated
private EC2 dashboard still starts on 8090.

New installations enable the bundled demo webcam by default. Nginx serves it
at `/webcam/stream` on the OctoPrint web ports, and the camera listener stays on
`127.0.0.1:8082`. Updates preserve the installed camera preference. Set
`HONEYPRINT_CAMERA_ENABLED=true` in the installed app.env to enable it on an
older deployment, or set it to `false` to skip the webcam stream check.

To apply supported changes in the installed app.env:

```bash
sudo systemctl restart octoprint-app.service octoprint-https.service
sudo bash /home/ubuntu/honeyprint-general-honeypot/deployment/aws/octoprint/verify.sh
```

For OctoPrint-only appearance, upload size or virtual firmware behavior,
edit the repository's `configs/platforms/octoprint.yaml` **before bootstrap**,
commit or otherwise preserve that reviewed change, and rerun bootstrap.
The shipped `source: plat/OctoPrint-dev` builds the checked-in native
OctoPrint source. The common app.env deliberately leaves
`HONEYPRINT_OCTOPRINT_SOURCE` blank at runtime because bootstrap already
built the source and pinned its interpreter.

Packet capture, decoy enablement and optional S3 settings live in
`/etc/honeyprint-octoprint/config.json`, created at bootstrap from
`deployment/aws/octoprint/config.example.json`. The app.env decoy enabled,
host and port fields must agree with this configuration. For a new
deployment with all decoys, use `--enable-decoys`; the default template
matches it. The external Telnet port 23 redirects to the internal 2323
listener.

## 4. Bootstrap and verify

```bash
cd ~/honeyprint-general-honeypot
sudo bash deployment/aws/octoprint/bootstrap.sh --no-s3 --enable-decoys
sudo bash deployment/aws/octoprint/verify.sh
sudo bash deployment/aws/octoprint/status.sh
```

The first bootstrap installs packages and the pinned native OctoPrint
source. It also creates dedicated users, enables systemd services, installs
the Nginx HTTP/HTTPS proxy and nftables containment, and prepares the
database on the evidence disk. It may take time. A successful verification
ends with `Capture, containment, OctoPrint virtual printer, and private
dashboard verified.` Do not use readiness of a dependency build alone as
proof that the honeypot is ready.

OctoPrint web UI: `http://NEW_ELASTIC_IP/`,
`http://NEW_ELASTIC_IP:8080/` or `https://NEW_ELASTIC_IP/`. The first HTTPS
certificate is self-signed unless an approved certificate was installed
before bootstrap. The managed lab OctoPrint account is `admin`/`admin` by
default; replace these credentials before exposing the service beyond the
intended research audience. The decoy console defaults are likewise lab
credentials.

From an approved Mac IP, test the decoy consoles separately from
administrative SSH:

```bash
ssh admin@NEW_ELASTIC_IP
telnet NEW_ELASTIC_IP 23
mosquitto_sub -h NEW_ELASTIC_IP -p 1883 -u admin -P admin \
  -t 'honeyprint/octo_01/#' -v
```

The default instance ID is `octo_01`; change the MQTT topic if
`HONEYPRINT_INSTANCE_ID` is changed. These console services send commands
to the selected virtual printer and write interaction evidence. The
administrative EC2 SSH connection uses port 2222 with the PEM key.

## 5. Dashboard from the Mac

Open a **separate Mac Terminal** and leave the tunnel running:

```bash
ssh -p 2222 -i ~/Desktop/aws-server-credential/NEW_KEY.pem \
  -L 127.0.0.1:18090:127.0.0.1:8090 ubuntu@NEW_ELASTIC_IP
```

Open `http://127.0.0.1:18090/` in the Mac browser. The dashboard includes
interaction events, analysis and the network-evidence view. Port 8090 is
never added to the Security Group.

## 6. Find and download evidence

On EC2:

```bash
sudo cat /data/honeyprint/octoprint/state/collector.json
sudo find /data/honeyprint/octoprint/active \
  /data/honeyprint/octoprint/segments \
  /data/honeyprint/octoprint/pcap \
  /data/honeyprint/octoprint/archives \
  -type f -printf '%p  %s bytes\n' | sort
```

`active/` is the growing current-day capture. `segments/` contains closed
parts. `pcap/octoprint_week_N/YYYY-MM-DD.pcap` holds each finalized UTC day.
`archives/octoprint_week_N.tar.gz` holds each completed seven-day week, with
Week 1 starting on the recorded deployment date in UTC. Updates retain that
date and the existing evidence. These folders are on the **new instance's separate
EBS volume**, not the Mac. Interactions and findings are under
`/data/honeyprint/octoprint/interaction_logs/` as `events.sqlite3` and
`analysis.sqlite3`. The dashboard downloads interactions; PCAP is copied
separately.

On the Mac, to stream closed/finalized evidence into Desktop:

```bash
mkdir -p ~/Desktop/HoneyPrint-OctoPrint-PCAP
set -o pipefail
ssh -p 2222 -i ~/Desktop/aws-server-credential/NEW_KEY.pem ubuntu@NEW_ELASTIC_IP \
  'sudo -n tar -C /data/honeyprint/octoprint -cf - segments pcap archives' \
  | tar -C ~/Desktop/HoneyPrint-OctoPrint-PCAP -xf -
```

To copy a readable snapshot of the current active PCAP without stopping
capture, run on the Mac:

```bash
ssh -p 2222 -i ~/Desktop/aws-server-credential/NEW_KEY.pem ubuntu@NEW_ELASTIC_IP \
  'pcap=$(sudo -n find /data/honeyprint/octoprint/active -maxdepth 1 -type f -name "*.pcap" -print -quit); test -n "$pcap" && sudo -n tcpdump -r "$pcap" -w -' \
  > ~/Desktop/HoneyPrint-OctoPrint-PCAP/active-snapshot.pcap
```

## 7. Operations and updates

```bash
sudo bash deployment/aws/octoprint/status.sh
sudo bash deployment/aws/octoprint/verify.sh
sudo systemctl status octoprint-app.service octoprint-monitor.service octoprint-capture.service --no-pager
sudo journalctl -u octoprint-app.service -u octoprint-capture.service --since today --no-pager
```

To update the checked-out `octoprint` branch while preserving EBS evidence:

```bash
cd ~/honeyprint-general-honeypot
git pull --ff-only origin octoprint
sudo bash deployment/aws/octoprint/update.sh --no-s3 --enable-decoys
sudo bash deployment/aws/octoprint/verify.sh
```

For S3, provide a bucket and matching region via `--s3-bucket NAME
--region REGION`, and configure the instance role and the policy examples in
`deployment/aws/octoprint/`. The `--no-s3` procedure above needs neither an
S3 bucket nor an S3 IAM role.
