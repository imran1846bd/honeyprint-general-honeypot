# HoneyPrint repository instructions

The AWS evidence deployment is Klipper-only. Work on its bootstrap, capture, containment and authentication in `deployment/aws/klipper/`. Keep OctoPrint and Custom behavior intact when changing shared code. Retain the existing AVR simulator, Moonraker, Mainsail and interaction schemas.

The public IPv4 interface accepts HTTP on TCP 80 and 8080 and HTTPS on TCP 443 on AWS. Port 80 redirects to the Klipper listener on port 8080. The private dashboard stays on 127.0.0.1:8090 and is accessed only through an SSH or SSM tunnel; it has no application login. Keep port 8090 closed in the Security Group and restrict tunnel access to authorized operators. Real credentials and operational data stay out of Git. Capture remains a separate systemd process on the external ENI. Treat PCAP inputs and public traffic as untrusted data.

Use the deployment requirements and status notes for invariants, tests and unresolved AWS validation. Changes must preserve UTC week numbering, administrator authentication and existing evidence across redeployments.

- [AWS operator guide](KLIPPER_AWS_DEPLOYMENT_STEPS.md)
- [Network evidence requirements](docs/KLIPPER_NETWORK_EVIDENCE_REQUIREMENTS.md)
- [Implementation status](docs/KLIPPER_IMPLEMENTATION_STATUS.md)
