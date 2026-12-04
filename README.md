# HoneyPrint | Generalized Additive Manufacturing Honeypot Framework

HoneyPrint is a research framework for running virtual additive manufacturing
services and collecting interaction evidence. The `main` branch provides the
general launcher and common configuration for native OctoPrint, OctoPrint Main,
Klipper and researcher-defined HTTP services.

**Researcher:** Imran Hasan

**Supervisor:** Efren Lopez Morales

For an AWS EC2 deployment with host PCAP capture and weekly evidence archives,
use the platform branch and its guide:
[OctoPrint on EC2](https://github.com/imran1846bd/honeyprint-general-honeypot/blob/octoprint/OCTOPRINT_AWS_DEPLOYMENT_STEPS.md)
or [Klipper on EC2](https://github.com/imran1846bd/honeyprint-general-honeypot/blob/klipper/KLIPPER_AWS_DEPLOYMENT_STEPS.md).

## One configuration and one honeypot URL

HoneyPrint uses one `.env` file to select the honeypot. Choose OctoPrint, Klipper or custom, then run the same launcher. Each single-platform selection serves its own interface at the same address: **http://127.0.0.1:8084**. Keep the port and runtime directory unchanged when switching platforms so the address stays the same. Managed framework modes write evidence to the shared runtime database.

```text
.env
  |
  +-- HONEYPRINT_PLATFORM=octoprint      --> Native OctoPrint + Virtual Printer
  +-- HONEYPRINT_PLATFORM=octoprint-main --> OctoPrint Main (bundled simulator)
  +-- HONEYPRINT_PLATFORM=klipper   --> Mainsail + Moonraker + Klipper AVR
  +-- HONEYPRINT_PLATFORM=custom    --> Built-in lab / own code / existing API
                                       |
                                       v
                             http://127.0.0.1:8084
```

One platform runs at a time in this flow. Changing `.env` takes effect after a restart; it does not replace a running instance automatically.

## Download and run

Run the commands from the root of the extracted or cloned project. The ZIP example uses the macOS Desktop.

### 1. Download the project

Open [the HoneyPrint GitHub repository](https://github.com/imran1846bd/honeyprint-general-honeypot), choose **Code → Download ZIP**, extract it, and place the resulting `honeyprint-general-honeypot-main` folder on your Desktop. Open Terminal:

```bash
cd "$HOME/Desktop/honeyprint-general-honeypot-main"
ls run.sh .env.example
```

If you extracted it elsewhere, change the `cd` path to that folder. To use Git instead of a ZIP, run:

```bash
cd "$HOME/Desktop"
git clone --branch main --single-branch https://github.com/imran1846bd/honeyprint-general-honeypot.git
cd honeyprint-general-honeypot
```

### 2. Check the prerequisites

- Install Python **3.11, 3.12 or 3.13**. Python 3.13 is recommended for this project. The launcher chooses an installed supported version automatically even if `python3` points to Python 3.15. If no supported version exists, it stops with a clear message. Check for Python 3.13 with `python3.13 --version`.
- Internet access is needed on the first run to install pinned Python packages and prepare the selected platform. A first build may take several minutes.
- Docker is required **only** when selecting `klipper` or `octoprint-main`. Start Docker before those selections; `docker info` should succeed. The default native OctoPrint selection does not require Docker.
- Run `./run.sh` to install the required packages. You do not need to run `pip install -r requirements.txt` manually.

If you previously tried the project with Python 3.15, the current launcher saves that incompatible `.venv` inside `.honeyprint/` and builds a new one with a supported Python. An incomplete OctoPrint source installation is rebuilt automatically. Your `.env` and saved evidence are preserved.

### 3. Select one honeypot in `.env`

The launcher creates `.env` from `.env.example` on first run. To edit settings before starting, create it without overwriting an existing file and open it in TextEdit:

```bash
[ -f .env ] || cp .env.example .env
open -e .env  # macOS; on Linux use nano .env
```

For the default OctoPrint run, keep these values:

```dotenv
HONEYPRINT_PLATFORM=octoprint
HONEYPRINT_PORT=8084
HONEYPRINT_RUNTIME_DIR=.honeyprint/quickstart
HONEYPRINT_ANALYST_ENABLED=true
HONEYPRINT_DASHBOARD_PORT=8090
```

Set `HONEYPRINT_PLATFORM=klipper` for Mainsail/Klipper, `octoprint-main` for the bundled simulator, or `custom` for the custom lab. Each selection uses the same `HONEYPRINT_PORT` but a different interface. The common file is `.env`; edit `configs/platforms/octoprint.yaml`, `klipper.yaml` or `custom.yaml` only for platform-specific options. Save the file before starting. Do not run `source .env`: the launcher reads it as literal settings.

Use [`.env.example`](.env.example) as the shared settings reference. It covers
platform and ports, printer geometry, evidence paths, capture categories,
analysis, and supported preheat and camera options. The launcher reads the
local `.env` at startup. Keep deployment credentials and machine-specific paths
in that local file.

SSH, Telnet and MQTT are **off by default**. To enable one, change its `HONEYPRINT_*_ENABLED` value in `.env` to `true`. Their default ports are 2223, 2323 and 1884, respectively. The analyst dashboard is on by default.

### 4. Start and open the interfaces

From the folder containing `run.sh`, run:

```bash
./run.sh
```

Wait until Terminal prints **`Local services ready`**. Keep that Terminal window open; Ctrl-C stops the honeypot. If Terminal says `Permission denied`, run `chmod +x run.sh` and try again.

| Interface | Default address | When available |
| --- | --- | --- |
| Selected honeypot | `http://127.0.0.1:8084` | After readiness; uses the selected platform's UI |
| Analyst dashboard | `http://127.0.0.1:8090` | When `HONEYPRINT_ANALYST_ENABLED=true` |
| SSH console | `ssh -p 2223 admin@127.0.0.1` | When `HONEYPRINT_SSH_ENABLED=true` |
| Telnet console | `telnet 127.0.0.1 2323` | When `HONEYPRINT_TELNET_ENABLED=true` |
| MQTT broker | `127.0.0.1:1884` | When `HONEYPRINT_MQTT_ENABLED=true` |

The managed OctoPrint research login is `admin` / `admin` unless you changed its credentials. For console commands and MQTT topics, see [commands.md](commands.md). The analyst dashboard shows captured events; its address is separate from the honeypot UI.

### 5. Stop, switch or restart

Press **Ctrl-C** in the running Terminal and wait for `Stopped cleanly`. Edit `.env`, save it, then run `./run.sh` again. Configuration changes are read at startup, not while a honeypot is running. Run only one selected platform on the common port at a time.

If the original Terminal window is gone and the launcher says `This runtime is already running`, request a graceful stop from a new Terminal in the project folder:

```bash
./.venv/bin/python main.py stop --runtime-dir .honeyprint/quickstart
```

Wait for shutdown before starting again. If you changed `HONEYPRINT_RUNTIME_DIR`, use that value in the stop command. Uploaded G-code and evidence stay in the runtime directory across normal restarts; a fresh ZIP extraction starts with fresh runtime data unless you move those local files yourself.

### 6. Find logs and handle common startup errors

With the default runtime directory, raw interaction evidence is in `.honeyprint/quickstart/events.sqlite3`, analysis and ML results are in `.honeyprint/quickstart/analysis.sqlite3`, and the dashboard is at port 8090. The launcher also prints these paths after readiness.

- **Python 3.15 / incompatible OctoPrint:** use the current GitHub download and ensure Python 3.11–3.13 is installed. The current launcher picks a compatible interpreter and replaces only generated, incompatible environments.
- **Port already in use:** stop the earlier HoneyPrint run. If a different app owns the port, change `HONEYPRINT_PORT` or `HONEYPRINT_DASHBOARD_PORT` in `.env`, save, and restart. The printed URL changes with the port.
- **Klipper or OctoPrint Main build fails:** verify Docker is running with `docker info`, then retry `./run.sh`.
- **Dashboard does not open:** check that `.env` has `HONEYPRINT_ANALYST_ENABLED=true`, wait for the readiness message, and use the printed dashboard URL.

For a short verification that stops automatically after readiness, run `./run.sh --duration 5`. This starts the selected services, keeps them ready for five seconds, then closes them cleanly.

## General framework architecture

![HoneyPrint general framework architecture](docs/images/generalized-architecture.png)

A platform adapter connects the selected web and console interfaces to a
virtual printer or custom backend. Supported observations flow through the
shared telemetry pipeline into SQLite and the analyst dashboard. The
diagram includes research extensions alongside the implemented pathways.

## Custom adapters

Select `HONEYPRINT_PLATFORM=custom`, then use
[`configs/platforms/custom.yaml`](configs/platforms/custom.yaml).

| Selection | Configuration |
| --- | --- |
| Built-in virtual printer lab | Leave `code` and `api_url` blank. |
| Developer-owned HTTP service | Set `code` to a trusted Python entry file. See [the example](examples/custom_server.py). |
| Existing HTTP(S) API | Set `api_url` and `health_path`. HoneyPrint observes requests sent through its bridge. |

### Advanced configuration

Use the [common environment template](.env.example) for local settings,
including the evidence path, printer profile, capture flags and analysis.
Native platform overrides live in [`configs/platforms/`](configs/platforms/).
For an explicit instance configuration, use `./run.sh --config PATH`.
The [console command guide](commands.md) covers SSH, Telnet and MQTT.

## Evidence and analysis

By default, interactions are written to
`.honeyprint/quickstart/events.sqlite3`. Analysis results are written to
`.honeyprint/quickstart/analysis.sqlite3`. The analyst dashboard shows stored
interactions, AM process mappings and available classifications. A
classification flags activity for review and does not establish attacker intent.

## Packet capture (PCAP)

The general `./run.sh` launcher records application interactions in
`events.sqlite3`. For a local experiment that also needs packets, start
`tcpdump` separately from the project directory in a second terminal.
Use `lo0` on macOS or `lo` on Linux. The example captures both directions
on the default web port and the optional console ports. Replace the port
numbers if you change them in `.env`.

```bash
mkdir -p .honeyprint/pcap
CAPTURE_IFACE=lo0  # Use lo on Linux
PCAP=".honeyprint/pcap/local-$(date -u +%Y%m%dT%H%M%SZ).pcap"

sudo tcpdump -i "$CAPTURE_IFACE" -nn -s 128 -U -w "$PCAP" \
  'tcp and (port 8084 or port 2223 or port 2323 or port 1884)'
```

Interact with your local honeypot, then press Ctrl-C in the capture terminal.
Run the following in that same terminal to check the file and read a packet summary:

```bash
ls -lh "$PCAP"
sudo tcpdump -nn -r "$PCAP" -c 20
```

The 128-byte snapshot limit reduces storage by retaining only the first
128 bytes of each matching packet. Packet counts are unaffected by this
limit. Use the PCAP for endpoints, timings and TCP flags, and the interaction
database for application events. HTTPS contents remain encrypted in the
capture.

The OctoPrint and Klipper EC2 branches provide a separate systemd collector
on the instance's external network interface. Their current templates also
use a 128-byte limit. On EC2, check the running filter, selected ports and
status in `/data/honeyprint/<platform>/state/collector.json`. Active PCAPs
are written to `active/`, closed parts go to `segments/`, and finalized UTC
days go to `pcap/<platform>_week_N/YYYY-MM-DD.pcap` under the same evidence
root. Completed weeks are archived in `archives/`. See the platform
deployment guides above for installation and download commands.
