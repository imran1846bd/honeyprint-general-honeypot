# HoneyPrint

HoneyPrint is a configurable honeypot framework for additive manufacturing research.

## Run locally

Use Python 3.11–3.13 and an internet connection for the first run.
Klipper and OctoPrint Main also require Docker.

```bash
git clone --branch main --single-branch https://github.com/imran1846bd/honeyprint-general-honeypot.git
cd honeyprint-general-honeypot
[ -f .env ] || cp .env.example .env
```

Set `HONEYPRINT_PLATFORM` in `.env`, then run `./run.sh`.

| Platform | Interface |
| --- | --- |
| `octoprint` (default) | Native OctoPrint with Virtual Printer |
| `octoprint-main` | Bundled OctoPrint simulator |
| `klipper` | Mainsail, Moonraker and Klipper with an AVR simulator |
| `custom` | Built-in lab, your Python HTTP service or an existing HTTP API |

Use [`.env.example`](.env.example) for common settings and [`configs/platforms/`](configs/platforms/) for platform settings. For custom code or an existing API, set `code` or `api_url` in [`custom.yaml`](configs/platforms/custom.yaml).

After `Local services ready`, open the [honeypot](http://127.0.0.1:8080/) or the [analyst dashboard](http://127.0.0.1:8090/).
Press Ctrl+C to stop before switching platforms or changing settings.
If the original terminal is unavailable, use:

```bash
./.venv/bin/python main.py stop --runtime-dir .honeyprint/quickstart
```

Optional local consoles are off by default. Enable the relevant `HONEYPRINT_*_ENABLED` setting in `.env`. Default ports are SSH `2223`, Telnet `2323`, and MQTT `1884`. See [console commands](commands.md).

Managed Klipper and OctoPrint start bundled G-code jobs during idle periods. Set `HONEYPRINT_ACTIVITY_ENABLED=false` in `.env` if you need an idle simulator.

## Architecture and evidence

![HoneyPrint general framework architecture](docs/images/generalized-architecture.png)

Platform adapters connect the selected interfaces to virtual printers or custom services. Supported observations flow into the shared evidence store.

| Default path | Contents |
| --- | --- |
| `.honeyprint/quickstart/events.sqlite3` | Interaction evidence |
| `.honeyprint/quickstart/analysis.sqlite3` | Analysis results and classifications |

To list the evidence databases from the project directory, run
`ls -lh .honeyprint/quickstart/*.sqlite3`. On macOS, run
`open .honeyprint/quickstart` to open that directory in Finder.
If you set `HONEYPRINT_RUNTIME_DIR`, use that path instead.

The dashboard records the source address on supported interactions. To add country estimates, download the DB-IP Lite database and restart the local dashboard.

```bash
./.venv/bin/python -m dashboard.geoip_update --runtime-dir .honeyprint/quickstart
```

## Packet capture

For local PCAP, run `tcpdump` in a separate terminal while HoneyPrint is running.
Use `lo0` on macOS or `lo` on Linux. Match the filter to the ports shown by
the launcher. For example, if the web port is `8080` and MQTT is `1883`,
use those ports in place of `8084` and `1884` below.
If an older `.env` contains `HONEYPRINT_LOCAL_PCAP_DIR`, comment out that line
before running the general launcher and choose the capture path in the command below.

```bash
mkdir -p .honeyprint/pcap
CAPTURE_IFACE=lo0  # Use lo on Linux
PCAP=".honeyprint/pcap/local-$(date -u +%Y%m%dT%H%M%SZ).pcap"

sudo tcpdump -i "$CAPTURE_IFACE" -nn -s 128 -U -w "$PCAP" \
  'tcp and (port 8084 or port 2223 or port 2323 or port 1884)'
```

Press Ctrl+C to end capture, then run `sudo tcpdump -nn -r "$PCAP" -c 20` to read a summary. The 128-byte limit keeps packet headers and can truncate payload. Use the interaction database for application events.

## AWS EC2

| Deployment | Guide |
| --- | --- |
| OctoPrint | [OctoPrint EC2 setup](https://github.com/imran1846bd/honeyprint-general-honeypot/blob/octoprint/OCTOPRINT_AWS_DEPLOYMENT_STEPS.md) |
| Klipper | [Klipper EC2 setup](https://github.com/imran1846bd/honeyprint-general-honeypot/blob/klipper/KLIPPER_AWS_DEPLOYMENT_STEPS.md) |

The EC2 collector stores evidence under `/data/honeyprint/<platform>/`. Check `state/collector.json` for the active filter and status. Live captures go to `active/`, finalized UTC days to `pcap/<platform>_week_N/`, and weekly archives to `archives/`.

## Research team

- **Imran Hasan**, researcher, New Mexico State University.
- **Efrén López-Morales**, supervisor, Assistant Professor, Department of Computer Science, New Mexico State University.

© 2026 Imran Hasan and Efrén López-Morales. Bundled third-party components retain their respective licenses.

## Klipper on Ubuntu EC2

This branch selects Klipper, Moonraker, Mainsail and the AVR simulator. Follow [the EC2 operator guide](KLIPPER_AWS_DEPLOYMENT_STEPS.md). Mainsail serves on TCP 8080, with aliases on 80 and 443. The logs dashboard uses TCP 8090 and opens without login. Direct access requires the public-IP setting described in the guide.

Capture runs independently. Active PCAPs are under /data/honeyprint/klipper/active, daily PCAPs under pcap/klipper_week_N, and weekly archives under archives. The default snaplen is 96 bytes per packet.
