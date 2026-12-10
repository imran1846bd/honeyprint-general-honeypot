# HoneyPrint Klipper EC2 package

Use this package on a dedicated Ubuntu 24.04 x86-64 EC2 instance. Start with the [EC2 operator guide](KLIPPER_AWS_DEPLOYMENT_STEPS.md). It covers preparing the verified evidence volume, setting ingress, and starting the services.

| Setting | Value |
| --- | --- |
| Application | TCP 8080 for Mainsail |
| Analyst dashboard | EC2 loopback `127.0.0.1:8090` via SSM to laptop port `18091` |
| Evidence volume | `/data/honeyprint` |
| Evidence root | `/data/honeyprint/klipper` |
| Interaction database | `/data/honeyprint/klipper/interaction_logs/events.sqlite3` |
| Capture files and archives | `/data/honeyprint/klipper/pcap/` and `/data/honeyprint/klipper/archives/` |
| Optional S3 namespace | `honeyprint/klipper/DEPLOYMENT_ID/` |
| Instance configuration | [config.example.json](deployment/aws/klipper/config.example.json) |

Transfer the directory with its files intact and run the following from the package root after preparing storage. Use `--no-s3` for a new local-only deployment.

```bash
sudo bash install-ec2.sh --no-s3
sudo bash deployment/aws/klipper/verify.sh
```

The package contains application source and configuration templates. EC2 creates its own runtime data and credentials on the instance. Use the operator guide for upgrades on an existing evidence volume.
