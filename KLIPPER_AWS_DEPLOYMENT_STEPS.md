# Deploy HoneyPrint Klipper on one AWS EC2 instance

The existing Mainsail UI, Moonraker and simulated AVR printer run on one EC2 instance. Mainsail is reachable over HTTP on TCP **80** and **8080**, and HTTPS on TCP **443**. The host redirects TCP 80 to the same Klipper web listener on 8080. The analyst dashboard uses loopback TCP **8090** through Systems Manager. The host recorder runs through systemd and uses an independent encrypted EBS volume. EC2, EBS, VPC Flow Logs and S3 can incur charges.

## Quick start without S3 or an IAM instance role

Use Ohio (`us-east-2`) for the deployment discussed here. Launch one Ubuntu Server 24.04 LTS **x86-64** EC2 instance with a key pair, a **30 GiB encrypted gp3** root disk and a separate **250 GiB encrypted gp3** evidence disk if following the two-month storage estimate. Turn off **Delete on termination** for the evidence disk. Set IMDSv2 to required and hop limit to 1. Leave the IAM instance profile blank. Allow admin TCP 22 only from your own IP, and web TCP 80, 8080 and 443 from your commissioning IP.

Connect as `ubuntu` on TCP 22 with your EC2 key. Clone the repository and prepare the separate EBS disk by serial using the storage steps below. Run bootstrap from the checkout after `findmnt /data/honeyprint` shows the evidence disk.

```bash
sudo bash deployment/aws/klipper/bootstrap.sh --no-s3 --region us-east-2 --enable-decoys
sudo bash deployment/aws/klipper/verify.sh
```

Use an SSH tunnel from your Mac to reach the private dashboard. The example uses local port 18090 so a Mac dashboard already listening on 8090 can stay open.

```bash
ssh -N -i ~/Downloads/honeyprint-klipper.pem \
    -L 127.0.0.1:18090:127.0.0.1:8090 ubuntu@EC2_PUBLIC_IP
```

Open `http://127.0.0.1:18090/` to view logs directly; no dashboard login is required. Keep port 8090 closed to public traffic. The following AWS Console sections also cover the optional S3 and SSM path.

## A. AWS Console

1. Select **US East (N. Virginia), us-east-1**, or record your chosen region. Pick a unique general purpose S3 bucket name and a deployment ID such as `klipper-study-01`. Use that ID in both the IAM policy and the deployment configuration.
2. In **S3 → Create bucket**, create the bucket in the EC2 region. Enable **Block all public access**, **Bucket owner enforced**, **versioning** and default **SSE-S3 (AES-256)**. Apply [the TLS-only bucket policy](deployment/aws/klipper/bucket-policy.example.json) after substituting the bucket name. If institutional policy requires SSE-KMS, set `encryption` to `aws:kms` and `kms_key_id` to the key ARN in the configuration. Give the role `kms:GenerateDataKey` and `kms:Decrypt` on that key and allow that role in the key policy. Review storage lifecycle separately. An optional rule can abort incomplete multipart uploads after seven days. Keep completed objects and versions for the approved retention period. A killed multipart upload is retried from local evidence. The optional S3 lifecycle rule handles parts that could not be aborted before the outage.
3. In **IAM → Roles → Create role**, select **AWS service → EC2**. Attach `AmazonSSMManagedInstanceCore` and add an inline policy from [iam-policy.example.json](deployment/aws/klipper/iam-policy.example.json). Replace both the bucket and deployment ID variables. Replace the prefix in that policy if changing it in the configuration. The example grants read, write and verify within the two deployment prefixes and can abort an incomplete upload. Use a separate authorized researcher role to retrieve evidence from a laptop.
4. Create a dedicated VPC and public subnet. Attach an internet gateway and associate a route table with `0.0.0.0/0` through the internet gateway. Avoid routing the subnet to your institutional networks. Leave EC2 outbound access sufficient for AWS SSM, S3, DNS and package installation. The workload has a separate host egress policy.
5. Create a Security Group allowing inbound TCP **80, 8080 and 443** from the investigator's IP during commissioning. If using SSH for administration, allow **TCP 22 from your own IP only** and use the EC2 key pair. After verification, allow decoy ports **2223, 23 and 1883** from approved test IPs. Leave **8090, 7125 and 8883** closed.
6. Launch **Ubuntu Server 24.04 LTS, x86-64** as **t3.medium** with **30 GiB encrypted gp3** for the root volume and **100 GiB encrypted gp3** for a separate evidence volume in the same Availability Zone. Disable **Delete on termination** for the evidence volume. Attach the instance profile. Under advanced metadata options set **IMDSv2 required** and the **response hop limit to 1**. Use an Ubuntu AMI with SSM Agent and check **Systems Manager → Fleet Manager** for a managed instance. If SSM cannot reach the instance, verify its agent status, instance role, subnet route and outbound HTTPS.
7. Allocate and associate an **Elastic IP**. Optionally configure **VPC Flow Logs** with traffic type **ALL** and approved retention. They provide accepted and rejected flow metadata. A host recorder cannot see packets rejected upstream by Security Groups or NACLs.
8. Open **Systems Manager → Session Manager → Start session** for the instance.

`t3.medium` meets the bootstrap's CPU and memory checks. Sustained simulated printing can exhaust T3 CPU credits and delay or stall heater/MCU timing. Check `CPUCreditBalance` and `CPUSurplusCreditBalance` in CloudWatch and run a representative print before collecting research data. Use a non-burstable 4-vCPU instance if sustained simulation timing falls outside your research limits. Native EC2 sizing and elapsed print timing still need to be measured.

## B. EC2 terminal

If Git is absent, run `sudo apt-get update && sudo apt-get install -y git`. Clone the reviewed commit using your standard HTTPS or SSH authentication for the repository. Keep the working tree free of private data and unreviewed files because the bootstrap copies source as root.

```bash
git clone --branch klipper --single-branch https://github.com/imran1846bd/honeyprint-general-honeypot.git
cd honeyprint-general-honeypot
lsblk -o NAME,PATH,SIZE,FSTYPE,MODEL,SERIAL,MOUNTPOINTS
```

Match the selected 100 GiB disk serial to the EBS volume ID in the Console. Use the actual device path below. The storage script rejects the root disk, an EBS disk with child partitions, mount conflicts and unknown filesystem signatures. It reuses ext4 and validates the live mount options. A blank disk needs the separate explicit formatting flag.

```bash
sudo bash deployment/aws/klipper/prepare-storage.sh /dev/nvme1n1
# Run only after verifying that the requested device is the blank evidence disk.
sudo bash deployment/aws/klipper/prepare-storage.sh /dev/nvme1n1 --format-blank
sudo bash deployment/aws/klipper/preflight.sh
```

Copy the configuration template outside the clone. Set `deployment_id` to the ID in the IAM policy. The default interface selection uses the Linux default route. For multiple routes set `capture.interface` to the intended ENI after checking `ip -br link` and `ip route show default`. Leave the default 8080 backend and private 8090 listener as documented.

```bash
cp deployment/aws/klipper/config.example.json ~/honeyprint-klipper.json
nano ~/honeyprint-klipper.json
sudo install -d -m 0755 /etc/honeyprint-klipper
sudo install -m 0644 ~/honeyprint-klipper.json /etc/honeyprint-klipper/config.json
sudo bash deployment/aws/klipper/bootstrap.sh --s3-bucket MY_BUCKET_NAME --region us-east-1
sudo bash deployment/aws/klipper/status.sh
sudo bash deployment/aws/klipper/verify.sh
```

The bootstrap installs packages and scoped systemd units, builds the existing simulator image, checks rootless Docker, activates host filtering, validates S3 with a private `manifests/_preflight.json` object and starts capture before allowing the web service. First image build time depends on package downloads and CPU. For a local-only study, replace `--s3-bucket MY_BUCKET_NAME` with `--no-s3`. Verify the bucket policy and the private probe in S3 before opening collection to visitors.

New deployments enable the simulated SSH console on TCP 2223, MQTT on TCP 1883 and Telnet console on TCP 23. Administrative SSH keeps the standard TCP 22 port and is excluded from PCAP. Existing hosts already using administrative SSH on 2222 can keep using that port until standard SSH on 22 is configured and verified. For an existing deployment, rerun bootstrap with `--enable-decoys` to enable all three and add their ports to the capture filter. The `decoys` keys can disable individual listeners. MQTT has no TLS listener on 8883, and Moonraker has no published 7125 endpoint.

For the default lab credentials, connect with `ssh -p 2223 admin@EC2_ELASTIC_IP` or `telnet EC2_ELASTIC_IP 23` and use the password `admin`. Try the simulated `help` and `status` commands. An MQTT client can subscribe to `honeyprint/klipper_01/#` on 1883 with the same lab credentials. Keep SSH administration credentials separate from these simulated services. Use the [interaction command reference](commands.md) for supported printer actions and topics.

From an authorized outside client, open `http://EC2_ELASTIC_IP/` and `http://EC2_ELASTIC_IP:8080/`. The HTTPS endpoint is `https://EC2_ELASTIC_IP/`. First bootstrap creates a self-signed certificate for the instance's public IP if you have not installed a certificate. A browser will require trust for that certificate. For normal browser trust, install a matching full-chain certificate and private key as `/etc/honeyprint-klipper/tls/server.crt` and `/etc/honeyprint-klipper/tls/server.key` before bootstrap, then access HTTPS using the hostname or IP in the certificate. Bootstrap preserves existing files. Renew or replace the certificate before it expires and restart `klipper-https.service`. PCAP captures TLS packets on 443. HTTPS request contents are encrypted in the capture, while application interactions still appear in the dashboard. Confirm that files, history and console connect to that same origin and Moonraker reports Klipper ready. The host bridge serves Mainsail and Moonraker. HoneyPrint's own nginx service terminates TLS on 443 and forwards it to that bridge. Make a controlled request from that client and check the host capture counter after a heartbeat. A local loopback health check alone does not traverse the ENI.

### Dashboard from your laptop

Install AWS CLI v2 and the AWS Session Manager plugin on the laptop. Your AWS identity needs `ssm:StartSession` on the instance and the `AWS-StartPortForwardingSession` document, and session termination permissions. Keep the SSM Agent running on EC2.

```bash
aws ssm start-session --target INSTANCE_ID --document-name AWS-StartPortForwardingSession \
    --parameters '{"portNumber":["8090"],"localPortNumber":["8090"]}' --region us-east-1
```

Open `http://localhost:8090/` to view interactions and network evidence directly. There is no dashboard login. The browser uses local HTTP through the encrypted SSM tunnel. The service binds only to EC2 loopback; keep inbound TCP 8090 closed in the Security Group and grant tunnel access only to authorized operators.

## C. Operations

Run these in the EC2 checkout. The installed source and its Python environment are under `/opt/honeyprint-klipper/current`. Event SQLite and evidence remain on EBS. systemd starts the recorder independently of the public application on reboot.

```bash
sudo bash deployment/aws/klipper/status.sh
sudo bash deployment/aws/klipper/verify.sh
sudo bash deployment/aws/klipper/stop.sh app
sudo bash deployment/aws/klipper/start.sh app
sudo bash deployment/aws/klipper/stop.sh capture
sudo bash deployment/aws/klipper/start.sh capture
sudo systemctl restart klipper-app.service
sudo journalctl -u klipper-capture.service -u klipper-app.service -u klipper-finalize.service -u klipper-upload.service --since today
sudo find /data/honeyprint/klipper/active -maxdepth 1 -type f -printf '%f %s bytes\n'
sudo find /data/honeyprint/klipper/pcap -type f -name '*.pcap'
sudo ls -lh /data/honeyprint/klipper/archives
sudo ls /data/honeyprint/klipper/upload_state
df -h /data/honeyprint
sudo bash deployment/aws/klipper/archive-now.sh
sudo bash deployment/aws/klipper/retry-upload.sh
```

Stop only the app to keep collecting host packets. Stopping capture flushes and preserves its current segments. `stop.sh all` stops the application, dashboard, capture and timers. After such a stop on the same boot, run `sudo systemctl start klipper-finalize.timer klipper-upload.timer` and use the documented start commands. A normal `sudo systemctl reboot` invokes the systemd stop sequence and enabled services restart. For an update, review the new commit, run `git pull --ff-only` as the checkout owner and run `sudo bash deployment/aws/klipper/update.sh`. The existing configuration is reused unless you pass `--file /path/to/config.json`. An application-only update leaves the recorder running. Restart `klipper-capture.service` to activate a change to its code or detector settings. Its operational history records the restart gap.

Store interactions at `interaction_logs/events.sqlite3` and analysis at `interaction_logs/analysis.sqlite3`. The application and dashboard share SQLite directly. Avoid copying a live SQLite database with a plain file copy while relying on consistency. Use SQLite's online backup method or stop the writers first.

### Evidence layout and timing

```text
/data/honeyprint/klipper/
  deployment.json
  state/                         Collector state, cached dashboard summary and worker locks
  active/                        One or more open UTC date segments
  segments/                      Closed originals, including invalid segments retained for review
  pcap/klipper_week_N/
    YYYY-MM-DD.pcap
    SHA256SUMS.txt
    metadata.json
  archives/klipper_week_N.tar.gz
  interaction_logs/
  collector_logs/
  analysis/
  admin/
  upload_state/
```

Day 1 is the UTC date stored in `deployment.json`. Each week spans seven deployment-relative UTC dates. The collector splits the unbuffered stream by packet time and keeps a short grace window for midnight buffering. The maintenance timer runs every five minutes. Finalization waits five minutes after UTC midnight and skips open files. New processes use unique segment filenames. A valid zero-packet day has a PCAP header and a count of zero. A missing or invalid capture is recorded separately. A crash can leave a truncated segment which is preserved and listed in metadata. Late segments arriving after a day was finalized remain available for manual review. Archives are immutable after publication.

Use the dashboard's **Network evidence** page for the most recent heartbeat, operational gaps, packet counts, file hashes and backup state. Network aggregates cover finalized captures. Host/S3/SSM traffic can share IP ranges or TLS port 443. The broad mode captures IP/IPv6 traffic visible to the selected ENI and excludes dashboard/admin ports, IMDS addresses and configured CIDRs. Add explicit infrastructure CIDRs only when justified, since excluding a shared range can also remove study traffic. The service-port filter captures TCP on selected ports, including unsuccessful connections. Limits in analysis and packet drops are reported where measurable. No capture mode guarantees zero loss.

The disk monitor warns at 70% and 85%, pauses capture at 95%, and automatically resumes after space is available. Evidence is preserved by default. An explicit nonzero `retention_days` (at least 14) enables cleanup of redundant validated segments and the local weekly archive only after a fresh S3 checksum recheck and the retention interval. Final daily PCAPs and invalid or late originals still remain. Increase the EBS volume and its filesystem if the approved retained data requires it.

### Verify and analyze an archived week

Use a secure analysis machine with an authorized IAM identity. Confirm that bucket versioning is enabled and use the recorded Version IDs for chain-of-custody retrieval when appropriate. The external manifest contains the complete archive SHA-256 and the recorded version. The uploader uses S3 SHA-256 transport checks and independently streams remote bytes to verify the complete checksum, including multipart archives.

```bash
BUCKET=MY_BUCKET_NAME
DEPLOYMENT=MY_DEPLOYMENT_ID
KEY="honeyprint/klipper/$DEPLOYMENT"
aws s3 cp "s3://$BUCKET/$KEY/manifests/klipper_week_1.json" klipper_week_1.json --region us-east-1
aws s3 cp "s3://$BUCKET/$KEY/archives/klipper_week_1.tar.gz" klipper_week_1.tar.gz --region us-east-1
python3 -c 'import json; print(json.load(open("klipper_week_1.json"))["sha256"] + "  klipper_week_1.tar.gz")' | sha256sum -c
mkdir evidence-review
tar -xzf klipper_week_1.tar.gz -C evidence-review
cd evidence-review/klipper_week_1
sha256sum -c SHA256SUMS.txt
```

Use an actual daily filename from the weekly directory. Wireshark can open the file offline. Disable network name resolution, keep packet payloads on authorized systems and use display filters for protocol and conversations. TCP port number alone is an observation about routing. Application protocol labels below come from decoding. SSH, HTTPS and MQTT TLS payloads generally remain encrypted.

```bash
tcpdump -nn -r 2026-12-03.pcap
tcpdump -nn -r 2026-12-03.pcap 'tcp port 80 or tcp port 8080'
tcpdump -nn -r 2026-12-03.pcap 'tcp port 2223 or tcp port 23'
tcpdump -nn -r 2026-12-03.pcap 'tcp port 1883'
tshark -n -r 2026-12-03.pcap -Y mqtt
tshark -n -r 2026-12-03.pcap -q -z io,phs
tshark -n -r 2026-12-03.pcap -q -z conv,ip
tshark -n -r 2026-12-03.pcap -T fields -E header=y -E separator=, -E quote=d \
    -e frame.time_epoch -e ip.src -e ipv6.src -e tcp.dstport -e udp.dstport -e frame.cap_len > features.csv
```

Restrict evidence according to your research approval and retention policy. Host-level capture has the same trust boundary as the EC2 host. Treat suspected host compromise as a break in local chain of custody and validate against restricted S3 versions and independent flow logs.

## Before opening the Security Group

- [ ] Confirm encrypted EBS volumes, EBS device identity, IMDSv2 and hop limit 1.
- [ ] Confirm the capture status and ENI, and verify from an authorized client that 80, 8080 and 443 are observed.
- [ ] Confirm 8090 is absent from inbound rules and the dashboard opens only through an authorized SSH or SSM tunnel.
- [ ] Confirm the guard, rootless Docker and no-network simulator checks pass.
- [ ] Confirm the private S3 probe, review IAM permissions and test a controlled archive retrieval.
- [ ] Complete a representative print on the chosen EC2 type, then confirm reboot and backup recovery in your environment.

See [implementation status](docs/KLIPPER_IMPLEMENTATION_STATUS.md) for the checks run with this source and the checks that still require AWS.

## Update the General framework deployment

Allow an active print to finish, then update the existing checkout. This reuses the mounted evidence disk and its UTC week numbering.

```bash
cd ~/honeyprint-general-honeypot &&
git pull --ff-only origin klipper &&
findmnt --mountpoint /data/honeyprint &&
sudo bash deployment/aws/klipper/update.sh --no-s3 --enable-decoys &&
sudo bash deployment/aws/klipper/verify.sh
```

For a new checkout use `git clone --branch klipper --single-branch https://github.com/imran1846bd/honeyprint-general-honeypot.git`, then follow the storage and bootstrap steps above. Bootstrap requires Docker and prepares the rootless engine and pinned AVR simulator image.

## Direct logs on port 8090

Mainsail is available at PUBLIC_IP:8080. To open the General logs dashboard directly at PUBLIC_IP:8090, replace PUBLIC_IP below with the instance public IPv4 address. Enable Security Group TCP 8090 ingress from your workstation's public IP (/32). No dashboard login is required, so anyone with access can view, export and clear interaction logs.

```bash
printf '%s\n' PUBLIC_IP | sudo tee /etc/honeyprint-klipper/dashboard-public-ip >/dev/null
sudo chmod 0644 /etc/honeyprint-klipper/dashboard-public-ip
cd /opt/honeyprint-klipper/current &&
sudo .venv/bin/python -m deployment.aws.klipper.host firewall &&
sudo systemctl restart klipper-monitor.service &&
sudo bash deployment/aws/klipper/verify.sh
```

Update this file when the public IPv4 address changes. Removing the file, applying the firewall and restarting the monitor restores loopback access.

Packet capture stays on the external interface and excludes administrative SSH and dashboard traffic. The capture default is 96 bytes per packet, so packets can have truncated payloads. Daily PCAPs and weekly archives remain under `/data/honeyprint/klipper`. The Network evidence page links finalized files for download.

## MCU timing stability

The simulator now uses pace 0.3 to reserve scheduling headroom on small VMs. The container supervisor waits for the new AVR serial port before starting Klippy, including after firmware resets. Live ML inference and numerical libraries use one compute thread to reduce contention. MCU diagnostics include the AVR console.

This changes the Docker recipe fingerprint, so run the normal update script to rebuild the image and install the updated systemd unit. Copying only the Python files into a running release does not update the simulator image.

If troubleshooting temporarily disabled ML or stock print activity, restore those values in `/etc/honeyprint-klipper/app.env` after the update. The shipped values are `HONEYPRINT_ACTIVITY_ENABLED=true` and `HONEYPRINT_ML_MODEL_ZIP=/opt/honeyprint-klipper/current/models/HoneyPrint_ATTACK_Model_v10.zip`. Restart `klipper-app.service` and run the verifier after changing them. Evidence and UTC week numbering remain on the existing volume.

Validation used a local native AVR/Klipper/Moonraker container with two CPU and 1 GiB limits. Heating, job pause/resume/cancel and MCU reset are checked separately from EC2 deployment verification. Sustained host CPU starvation can still interrupt a software MCU.
