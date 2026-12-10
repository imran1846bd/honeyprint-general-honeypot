# HoneyPrint OctoPrint EC2 package

Use this package on a dedicated Ubuntu 24.04 x86-64 EC2 instance. Start with the [EC2 operator guide](OCTOPRINT_AWS_DEPLOYMENT_STEPS.md). It covers preparing the verified evidence volume, setting ingress, and starting the services.

| Setting | Value |
| --- | --- |
| Application | TCP 8080 and 443 through nginx, with optional TCP 80 ingress |
| Analyst dashboard | EC2 loopback `127.0.0.1:8090` via SSM to laptop port `18090` |
| Evidence volume | `/data/honeyprint` |
| Evidence root | `/data/honeyprint/octoprint` |
| Interaction database | `/data/honeyprint/octoprint/interaction_logs/events.sqlite3` |
| Capture files and archives | `/data/honeyprint/octoprint/pcap/` and `/data/honeyprint/octoprint/archives/` |
| Optional S3 namespace | `honeyprint/octoprint/DEPLOYMENT_ID/` |
| Instance configuration | [config.example.json](deployment/aws/octoprint/config.example.json) |

Clone the `octoprint` branch and run the following from the checkout after preparing storage. Use `--no-s3` for a new local-only deployment.

```bash
git clone --branch octoprint --single-branch https://github.com/imran1846bd/honeyprint-general-honeypot.git
cd honeyprint-general-honeypot
sudo bash install-ec2.sh --no-s3
sudo bash deployment/aws/octoprint/verify.sh
```

The package contains application source and configuration templates. EC2 creates its own runtime data and credentials on the instance. Use the operator guide for upgrades on an existing evidence volume.
