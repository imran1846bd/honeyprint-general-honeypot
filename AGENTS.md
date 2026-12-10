# HoneyPrint OctoPrint EC2 package

Work on this package's AWS deployment under `deployment/aws/octoprint/`. Keep the authenticated dashboard on loopback 8090 for SSM access. Keep the packet recorder on the external ENI as a separate systemd service. Retain existing evidence, deployment-relative UTC week numbering, and private storage when updating.

Use the [OctoPrint operator guide](OCTOPRINT_AWS_DEPLOYMENT_STEPS.md) for this package's deployment requirements.
