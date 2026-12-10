# Deploy HoneyPrint Klipper on one AWS EC2 instance

The existing Mainsail UI, Moonraker and simulated AVR printer run on one EC2 instance. The public web listener uses TCP **8080**. The analyst dashboard uses loopback TCP **8090** through Systems Manager. The host recorder runs through systemd and uses an independent encrypted EBS volume. EC2, EBS, VPC Flow Logs and S3 can incur charges.

## A. AWS Console

1. Select **US East (N. Virginia), us-east-1**, or record your chosen region. Pick a unique general purpose S3 bucket name and a deployment ID such as `klipper-study-01`. Use that ID in both the IAM policy and the deployment configuration.
2. In **S3 → Create bucket**, create the bucket in the EC2 region. Enable **Block all public access**, **Bucket owner enforced**, **versioning** and default **SSE-S3 (AES-256)**. Apply [the TLS-only bucket policy](deployment/aws/klipper/bucket-policy.example.json) after substituting the bucket name. If institutional policy requires SSE-KMS, set `encryption` to `aws:kms` and `kms_key_id` to the key ARN in the configuration. Give the role `kms:GenerateDataKey` and `kms:Decrypt` on that key and allow that role in the key policy. Review storage lifecycle separately. An optional rule can abort incomplete multipart uploads after seven days. Keep completed objects and versions for the approved retention period. A killed multipart upload is retried from local evidence. The optional S3 lifecycle rule handles parts that could not be aborted before the outage.
3. In **IAM → Roles → Create role**, select **AWS service → EC2**. Attach `AmazonSSMManagedInstanceCore` and add an inline policy from [iam-policy.example.json](deployment/aws/klipper/iam-policy.example.json). Replace both the bucket and deployment ID variables. Replace the prefix in that policy if changing it in the configuration. The example grants read, write and verify within the two deployment prefixes and can abort an incomplete upload. Use a separate authorized researcher role to retrieve evidence from a laptop.
4. Create a dedicated VPC and public subnet. Attach an internet gateway and associate a route table with `0.0.0.0/0` through the internet gateway. Avoid routing the subnet to your institutional networks. Leave EC2 outbound access sufficient for AWS SSM, S3, DNS and package installation. The workload has a separate host egress policy.
5. Create a Security Group allowing inbound TCP **8080** from your approved audience. Start with the investigator's IP for commissioning. For an authorized Internet-facing study, widen to `0.0.0.0/0` after completing the final checklist. Leave **8090, 7125, 22, 1883 and 8883** closed initially. Optionally open 22 or 1883 only after enabling and verifying the corresponding decoy. Prefer SSM for administration. If using real SSH, configure it on 2222 and restrict its Security Group rule to the administrator's IP. Never assign real SSH to decoy port 22.
6. Launch **Ubuntu Server 24.04 LTS, x86-64** as **t3.medium** with **30 GiB encrypted gp3** for the root volume and **100 GiB encrypted gp3** for a separate evidence volume in the same Availability Zone. Disable **Delete on termination** for the evidence volume. Attach the instance profile. Under advanced metadata options set **IMDSv2 required** and the **response hop limit to 1**. Use an Ubuntu AMI with SSM Agent and check **Systems Manager → Fleet Manager** for a managed instance. If SSM cannot reach the instance, verify its agent status, instance role, subnet route and outbound HTTPS.
7. Allocate and associate an **Elastic IP**. Optionally configure **VPC Flow Logs** with traffic type **ALL** and approved retention. They provide accepted and rejected flow metadata. A host recorder cannot see packets rejected upstream by Security Groups or NACLs.
8. Open **Systems Manager → Session Manager → Start session** for the instance.

`t3.medium` meets the bootstrap's CPU and memory checks. Sustained simulated printing can exhaust T3 CPU credits and delay or stall heater/MCU timing. Check `CPUCreditBalance` and `CPUSurplusCreditBalance` in CloudWatch and run a representative print before collecting research data. Use a non-burstable 4-vCPU instance if sustained simulation timing falls outside your research limits. Native EC2 sizing and elapsed print timing still need to be measured.

## B. EC2 terminal

If Git is absent, run `sudo apt-get update && sudo apt-get install -y git`. Clone the reviewed commit using your standard HTTPS or SSH authentication for the repository. Keep the working tree free of private data and unreviewed files because the bootstrap copies source as root.

```bash
git clone https://github.com/imran1846bd/honeyprint-general-honeypot.git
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

Copy the configuration template outside the clone. Set `deployment_id` to the ID in the IAM policy. The default interface selection uses the Linux default route. For multiple routes set `capture.interface` to the intended ENI after checking `ip -br link` and `ip route show default`. Leave the default 8080 and 8090 listeners as documented.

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

If enabling the SSH decoy, open a verified SSM session first. Mask the system OpenSSH services and socket on this dedicated instance. Set `decoys.ssh` in the configuration, rerun the bootstrap with that file, confirm that port 22 serves only the HoneyPrint simulated console, then add the Security Group rule. An existing HoneyPrint MQTT service can be enabled through `decoys.mqtt` for TCP 1883. It never relays to an external broker. There is no MQTT TLS decoy on 8883. A configured capture port may still be observed without a listening service if the Security Group admits it. Moonraker communicates inside the container and has no published 7125 endpoint.

```bash
sudo systemctl mask --now ssh.service ssh.socket
```

From an authorized outside client, open `http://EC2_ELASTIC_IP:8080/`. Confirm that files, history and console connect to that same origin and Moonraker reports Klipper ready. The host bridge serves the existing Mainsail files and API, so an additional Docker port mapping or reverse proxy is unnecessary. Make a controlled request from that client and check the host capture counter after a heartbeat. A local loopback health check alone does not traverse the ENI.

### Dashboard from your laptop

Install AWS CLI v2 and the AWS Session Manager plugin on the laptop. Your AWS identity needs `ssm:StartSession` on the instance and the `AWS-StartPortForwardingSession` document, and session termination permissions. Keep the SSM Agent running on EC2.

```bash
aws ssm start-session --target INSTANCE_ID --document-name AWS-StartPortForwardingSession \
    --parameters '{"portNumber":["8090"],"localPortNumber":["8090"]}' --region us-east-1
```

Open `http://localhost:8090`. On an initialized deployment use **admin / admin** once and immediately set a new password of at least 12 bytes. Change the username on the same screen if desired. Until the password changes, the dashboard, interactions API, CSV and evidence downloads stay locked. The browser uses local HTTP to the encrypted SSM tunnel. Keep the listener private. Credential updates revoke existing sessions. Recovery uses a terminal and leaves the evidence untouched.

Install or refresh the country database from the EC2 shell.

```bash
sudo bash deployment/aws/klipper/update-geoip.sh
```

The Interactions page and CSV show the observed source IP and its approximate country when available. Country lookup uses the locally stored DB-IP Lite database. The update reloads the private dashboard. The network capture service continues recording separately, including traffic that never completes an application connection.

## C. Operations

Run these in the EC2 checkout. The installed source and its Python environment are under `/opt/honeyprint-klipper/current`. Dashboard credentials, event SQLite and evidence remain on EBS. systemd starts the recorder independently of the public application on reboot.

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
sudo bash deployment/aws/klipper/reset-admin.sh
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
tcpdump -nn -r 2026-12-03.pcap 'tcp port 8080'
tcpdump -nn -r 2026-12-03.pcap 'tcp port 22'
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
- [ ] Confirm the capture status and ENI, and verify from an authorized client that 8080 is observed.
- [ ] Confirm 8090 is absent from inbound rules and protected over SSM. Replace the temporary password.
- [ ] Confirm the guard, rootless Docker and no-network simulator checks pass.
- [ ] Confirm the private S3 probe, review IAM permissions and test a controlled archive retrieval.
- [ ] Complete a representative print on the chosen EC2 type, then confirm reboot and backup recovery in your environment.

See [implementation status](docs/KLIPPER_IMPLEMENTATION_STATUS.md) for the checks run with this source and the checks that still require AWS.
