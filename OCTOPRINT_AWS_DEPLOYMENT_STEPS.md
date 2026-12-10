# Deploy native OctoPrint on EC2

This package runs native OctoPrint with its Virtual Printer. Ubuntu launches the application, nginx, analyst dashboard, and independent packet recorder through systemd.

## Instance and storage

Use a dedicated Ubuntu Server 24.04 LTS x86-64 instance with at least 2 vCPUs, 4 GiB RAM, and an encrypted root disk. Attach a separate encrypted gp3 evidence volume in the same Availability Zone. Disable Delete on termination for the evidence volume if it should survive the instance. Require IMDSv2, attach the SSM instance role, and associate the public IPv4 address before bootstrap.

Start with Security Group ingress for your investigator on **8080** and **443**. nginx also serves TCP 80 if you open it for the study. Use SSM for administration, or restrict administrative SSH on 22 to authorized sources. Keep 8081, 8082, and 8090 private.

Clone the `octoprint` branch on the EC2 instance. Bootstrap uses the checked-out Git commit to create an application release under `/opt/honeyprint-octoprint/current`.

```bash
sudo apt-get update
sudo apt-get install -y git
git clone --branch octoprint --single-branch https://github.com/imran1846bd/honeyprint-general-honeypot.git
cd ~/honeyprint-general-honeypot
lsblk -o NAME,PATH,SIZE,FSTYPE,MODEL,SERIAL,MOUNTPOINTS
```

Match the disk serial to the EBS volume ID in the console. Use the actual evidence device in place of `/dev/nvme1n1`. For an existing prepared ext4 evidence volume, omit the formatting flag. The command with `--format-blank` is for an independently verified blank evidence volume.

```bash
sudo bash deployment/aws/octoprint/prepare-storage.sh /dev/nvme1n1 --format-blank
sudo bash deployment/aws/octoprint/preflight.sh
sudo bash install-ec2.sh --no-s3
sudo bash deployment/aws/octoprint/status.sh
sudo bash deployment/aws/octoprint/verify.sh
```

## Update an existing local-only deployment

Allow any active print to finish before upgrading. The update restarts OctoPrint and reuses the mounted evidence volume, installed configuration, and deployment week numbering.

```bash
cd ~/honeyprint-general-honeypot &&
git pull --ff-only origin octoprint &&
findmnt --mountpoint /data/honeyprint &&
sudo bash deployment/aws/octoprint/update.sh --no-s3 --enable-decoys &&
sudo bash deployment/aws/octoprint/verify.sh
```

The example enables SSH, Telnet, and MQTT on deployments that use those decoys. Omit `--enable-decoys` to leave the saved choices in place.

For optional S3 backup on a new deployment, choose a unique deployment ID, configure the EC2 role and private versioned bucket using the [IAM template](deployment/aws/octoprint/iam-policy.example.json) and [bucket policy](deployment/aws/octoprint/bucket-policy.example.json), and pass `--file /path/to/config.json --s3-bucket BUCKET --region REGION` instead of `--no-s3`. Use the [deployment configuration](deployment/aws/octoprint/config.example.json) as the starting point. S3 uploads use `honeyprint/octoprint/DEPLOYMENT_ID/` with the default prefix.

## Web interface and evidence dashboard

OctoPrint serves on TCP 8080 and 443 through nginx, with the backend on 127.0.0.1:8081. Bootstrap can generate a self-signed certificate for the instance's public IP. Install a trusted certificate pair at `/etc/honeyprint-octoprint/tls/server.crt` and `server.key` before using public TLS with a regular browser. The webcam stays on loopback 8082 and is available through nginx.

On first EC2 startup the app generates a random OctoPrint administrator password. Retrieve the initial credentials from `/data/honeyprint/octoprint/interaction_logs/octo_01/credentials.json` in an authorized SSM session and change the password in OctoPrint. The evidence dashboard opens directly without an account.

Bootstrap installs FFmpeg. With the bundled webcam enabled in `/etc/honeyprint-octoprint/app.env`, OctoPrint takes snapshots from `http://127.0.0.1:8082/snapshot` and uses FFmpeg to render timelapses. In the OctoPrint **Timelapse** tab, select **Timed** and save before starting a print. `verify.sh` checks both the snapshot and the configured renderer.

Forward the dashboard with AWS CLI and the Session Manager plugin, substituting the instance ID and region.

```bash
aws ssm start-session --target INSTANCE_ID --document-name AWS-StartPortForwardingSession   --parameters '{"portNumber":["8090"],"localPortNumber":["18090"]}' --region us-east-1
```

Open `http://localhost:18090`. The dashboard opens directly to HoneyPrint Interactions without a login. See recorded source IPs and country estimates in Interactions and the CSV export. Install or refresh the country database on EC2 with the following command.

```bash
sudo bash deployment/aws/octoprint/update-geoip.sh
```

## Configuration and evidence

- Edit `/etc/honeyprint-octoprint/app.env` for supported runtime settings such as printer name, stock activity, camera, and interaction capture. Restart `octoprint-app.service` to apply them.
- Edit the package's [OctoPrint platform settings](configs/platforms/octoprint.yaml) for the native printer and firmware options. Run the bootstrap on the updated package to apply them.
- The optional SSH, Telnet, and MQTT decoys are off initially. If enabling any, set the matching flags in the deployment configuration and app.env before exposing the corresponding ports. Their research ports are 2223, 23, and 1883, respectively.
- The evidence mount is `/data/honeyprint`. The OctoPrint subtree is `/data/honeyprint/octoprint/`. Interaction SQLite databases and retained uploads are in `interaction_logs/`. Active and closed PCAP segments go to `active/` and `segments/`. Final captures go to `pcap/octoprint_week_N/`, and weekly archives to `archives/`. The dashboard password store is in `admin/`.
- Week numbering begins on the persistent UTC start date in `deployment.json`. Keep the EBS volume and its contents when updating the deployment.
- Use `sudo bash deployment/aws/octoprint/reset-admin.sh` to recover the dashboard password. Use `sudo bash deployment/aws/octoprint/archive-now.sh` to run finalization and `sudo bash deployment/aws/octoprint/retry-upload.sh` for a configured S3 backup.

Commission the capture with a controlled request from outside EC2 and check counters and the resulting PCAP on the chosen ENI. Confirm instance sizing, systemd recovery, and optional S3 access in AWS.

## Direct dashboard access on TCP 8090

To use the printer at PUBLIC_IP:8080 and the interaction dashboard at PUBLIC_IP:8090, write the instance public IPv4 address into `/etc/honeyprint-octoprint/dashboard-public-ip`. This enables the dashboard listener on all IPv4 interfaces and permits the port through the deployment firewall. The dashboard requires no login. Anyone permitted to reach it can read and export evidence and use the log-clear action. Cross-origin request checks remain enabled. Add Security Group ingress TCP 8090 from your workstation's public IP (/32). Use a trusted network or the private tunnel for sensitive evidence.

After upgrading the deployment, enable direct access with the following commands, replacing PUBLIC_IP with the instance address.

```bash
printf '%s\n' PUBLIC_IP | sudo tee /etc/honeyprint-octoprint/dashboard-public-ip >/dev/null
sudo chmod 0644 /etc/honeyprint-octoprint/dashboard-public-ip
cd /opt/honeyprint-octoprint/current
sudo .venv/bin/python -m deployment.aws.octoprint.host firewall
sudo systemctl restart octoprint-monitor.service
sudo bash deployment/aws/octoprint/verify.sh
```

If the public IP changes, update that file and restart the monitor. Remove the file, reapply the firewall, and restart the monitor to restore loopback access.
