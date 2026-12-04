# Klipper AWS implementation status

The repository now includes the single-instance bootstrap, alternate capture filters, volume guard, immutable daily and weekly evidence, automatic S3 verification, private dashboard authentication and operator commands. The AWS path adds a separate rootless Docker daemon and kernel egress rules. The normal local Klipper launch still uses its original loopback listener and internal container network. The optional dashboard integration leaves local OctoPrint and Custom routes and defaults intact.

## What was checked locally

- Seven Ubuntu 24.04 tests cover deployment identity, missing mount handling, pressure thresholds, external browser host configuration, daily rotation with restart recovery, actual PCAP merge and validation, archive integrity, mocked S3 retry and deduplication, protected dashboard access, credential persistence, CSRF and session expiry.
- An isolated two-container Ubuntu test captured actual HTTP on 8080, identifiable test traffic on 22 and 1883, and an RST after stopping the HTTP listener. Its PCAP excluded port 8090. Additional checks compiled the broad filter, verified kernel nftables restrictions for the workload UID, and captured a valid empty PCAP as an unprivileged user with only CAP_NET_RAW.
- ShellCheck passed for the deployment and test scripts. Ubuntu systemd verified the unit definitions and calendar expressions. This was static unit validation, not an EC2 systemd boot.
- The 26 existing focused checks passed with their matching image settings. The Docker-backed Klipper frontend and runtime checks exercised native interface behavior, upload, print, WebSocket and cleanup. A separate actual launcher smoke test reached Klipper ready and shut down cleanly using the new no-network container setting.
- S3 tests used an in-process fake with an injected retryable failure. AWS calls were not made.

The independent test files are kept locally and are not part of the deployment repository. The operator guide contains the shipped preflight and verification commands.

The accelerated tests supply dates directly to the splitter and finalizer. The installed services always use the real UTC clock.

## Klipper Mac and Ubuntu launch checks

- Mac local launch owns the HTTP listeners on 80 and 8080 and the HTTPS listener on 443. The launcher requests sudo for initial low-port binding and tcpdump. It checks the advertised ports before reporting readiness. The native Klipper simulator answered HTTP and HTTPS over three isolated listeners, returned two consecutive Moonraker RPC responses over WSS, and freed the inherited sockets on shutdown. This test used unprivileged alternate ports. Testing the complete launch on Mac's actual 80 and 443 requires interactive sudo.
- Ubuntu's HTTPS proxy and certificate, dual HTTP endpoints, packet filter, and systemd unit definitions passed isolated checks. Service-port capture includes 80, 443, 8080, 2223, 23 and 1883. Admin SSH 22 and the private dashboard 8090 are excluded. The `--no-s3` bootstrap does not install AWS CLI, and the guide documents private dashboard access with an SSH tunnel.
- The actual Ubuntu x86-64 EC2 bootstrap, evidence mount after reboot and remote access remain commissioning checks.

## Awaiting commissioning on AWS

- Run the complete bootstrap on a dedicated x86-64 Ubuntu 24.04 EC2 instance. Confirm the actual encrypted Nitro EBS device, mount restoration on reboot, user-systemd rootless Docker and cgroup delegation.
- Verify the Elastic IP, Security Group and SSM port forwarding from an authorized external client. The optional configured SSH and MQTT decoy listeners still need a native EC2 test.
- Verify the instance profile, S3 checksum retrieval, multipart upload on a sufficiently large test archive, and optional SSE-KMS or approved retention if enabled.
- Verify service recovery after reboot, a forced recorder exit, Docker restart and a controlled disk-pressure pause. Use authorized synthetic activity before collecting research traffic.
- Check representative print completion and timing on the actual instance type. The local simulator tests used Docker Desktop on arm64, so they do not establish sustained t3.medium performance.
- A same-instance host compromise can affect local evidence. External S3 versions and separate flow logs retain an independent record when configured. Capture excludes traffic only when the local filter can identify it and cannot include traffic AWS blocked before the ENI.

## Source layout

| Location | Role |
| --- | --- |
| `deployment/aws/klipper/bootstrap.sh`, `host.py`, `common.py`, `config.example.json` | EC2 installation, EBS and ENI validation, persistent configuration and containment |
| `deployment/aws/klipper/capture.py`, `evidence.py`, `backup.py` | Host capture, daily finalization, archive integrity and private S3 verification |
| `deployment/aws/klipper/admin.py`, `monitor.py`, `dashboard/server.py` | Authenticated dashboard integration and cached network evidence views |
| `deployment/aws/klipper/systemd/` and the adjacent operation scripts | Boot, independent service management, recovery and scheduled tasks |
| `deployment/aws/klipper/*policy.example.json` | Deployment-scoped IAM access and TLS-only bucket policy |
| `adapters/klipper/adapter.py`, `adapters/klipper/http_bridge.py`, `deployment/klipper_environment.py` | Opt-in public Klipper listener, browser origin and correlation metadata, isolated simulator network |
