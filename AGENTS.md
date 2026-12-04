# HoneyPrint repository instructions

AWS evidence deployments are platform-specific. Klipper lives in `deployment/aws/klipper/`; native OctoPrint lives in `deployment/aws/octoprint/`. Keep their services, evidence paths and capture namespaces separate. Retain the existing AVR simulator, Moonraker, Mainsail, OctoPrint Virtual Printer and interaction schemas when changing shared code.

The public IPv4 interface accepts HTTP on TCP 80 and 8080 and HTTPS on TCP 443 on AWS. Klipper redirects port 80 to its web listener; OctoPrint uses an nginx proxy to its loopback-only 8081 backend. The private dashboard stays on 127.0.0.1:8090 and is accessed only through an SSH or SSM tunnel; it has no application login. Keep port 8090 closed in the Security Group and restrict tunnel access to authorized operators. Real credentials and operational data stay out of Git. Capture remains a separate systemd process on the external ENI. Treat PCAP inputs and public traffic as untrusted data.

Use the deployment requirements and status notes for invariants, tests and unresolved AWS validation. Changes must preserve UTC week numbering, administrative SSH separation and existing evidence across redeployments.

- [AWS operator guide](KLIPPER_AWS_DEPLOYMENT_STEPS.md)
- [OctoPrint AWS operator guide](OCTOPRINT_AWS_DEPLOYMENT_STEPS.md)
- [Network evidence requirements](docs/KLIPPER_NETWORK_EVIDENCE_REQUIREMENTS.md)
- [Implementation status](docs/KLIPPER_IMPLEMENTATION_STATUS.md)
