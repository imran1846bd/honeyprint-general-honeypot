"""Start the local framework, alert watcher and evidence dashboard together."""
import argparse
import errno
from contextlib import closing
import http.client
from importlib.util import find_spec
import json
import math
from core.runtime_settings import resolve_settings
import os
from pathlib import Path
import signal
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time

ROOT = Path(__file__).resolve().parent


def stop_children(children, timeout=60):
    for process in reversed(children):
        if process.poll() is None:
            try:
                if process is children[0]:
                    process.send_signal(signal.SIGTERM)  # Core owns cleanup of its active Docker clients.
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError: pass
    for process in reversed(children):
        try: process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try: os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            process.wait(timeout=5)


def main(argv=None):
    parser=argparse.ArgumentParser(description='Run local HoneyPrint with analysis and dashboard.')
    parser.add_argument('--config',type=Path,help='Explicit YAML override of env selection')
    parser.add_argument('--env-file',type=Path,default=ROOT/'.env')
    parser.add_argument('--custom-code',type=Path)
    parser.add_argument('--custom-api-url')
    parser.add_argument('--analyst', dest='analyst_enabled', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--custom-python',type=Path)
    parser.add_argument('--custom-health-path')
    parser.add_argument('--runtime-dir',type=Path)
    parser.add_argument('--dashboard-port',type=int)
    parser.add_argument('--model-zip',type=Path,help='Trusted local advisory model archive')
    parser.add_argument('--octoprint-python',type=Path)
    parser.add_argument('--octoprint-source',type=Path)
    parser.add_argument('--klipper-source',type=Path)
    parser.add_argument('--attach-api-key-env')
    parser.add_argument('--no-bootstrap',action='store_true',help='Use already installed platform dependencies')
    parser.add_argument('--preserve-evidence', action='store_true', help='Keep historical lifecycle rows in the evidence store')
    parser.add_argument('--duration',type=float,help='Stop all services after this many ready seconds')
    args=parser.parse_args(argv)
    generated=None;selected=None;ready_directory=None;ssh_ready_directory=None;telnet_ready_directory=None;mqtt_ready_directory=None
    settings=resolve_settings()
    try:
        if args.config is None:
            from deployment.env_config import read_env, build_config
            values = read_env(args.env_file)
            folder=ROOT/'.honeyprint/launch';folder.mkdir(parents=True,exist_ok=True,mode=0o700)
            generated=tempfile.TemporaryDirectory(prefix='env-',dir=folder)
            selected=build_config(values,args.env_file.absolute().parent,Path(generated.name))
            args.config=selected['config_path']
            for field in ('runtime_dir','dashboard_port','model_zip','octoprint_python','custom_code','custom_python','custom_health_path','octoprint_source','klipper_source','custom_api_url','analyst_enabled'):
                if getattr(args,field) is None:setattr(args,field,selected[field])
        if args.analyst_enabled is None:args.analyst_enabled=True
        ssh_enabled=selected['ssh_enabled'] if selected else False
        ssh_host=selected['ssh_host'] if selected else '127.0.0.1'
        ssh_port=selected['ssh_port'] if selected else 2222
        telnet_enabled=selected['telnet_enabled'] if selected else False
        telnet_host=selected['telnet_host'] if selected else '127.0.0.1'
        telnet_port=selected['telnet_port'] if selected else 2323
        mqtt_enabled=selected['mqtt_enabled'] if selected else False
        mqtt_host=selected['mqtt_host'] if selected else '127.0.0.1'
        mqtt_port=selected['mqtt_port'] if selected else 1883
        args.runtime_dir=args.runtime_dir or ROOT/'.honeyprint/quickstart'
        args.dashboard_port=args.dashboard_port or 8090
        args.custom_health_path=args.custom_health_path or '/'
        if not 1 <= args.dashboard_port <= 65535:raise ValueError('Invalid dashboard port')
    except (OSError,ValueError,RuntimeError,subprocess.CalledProcessError) as error:
        if generated:generated.cleanup()
        parser.error(str(error))
    if args.duration is not None and (not math.isfinite(args.duration) or not 0 < args.duration <= 86400): parser.error('Invalid duration')
    terminal_parent = os.getppid() if sys.stdin.isatty() else None
    children=[];stopping=threading.Event()
    shutdown_signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    previous={sig:signal.getsignal(sig) for sig in shutdown_signals}
    for sig in previous:signal.signal(sig,lambda *_:stopping.set())
    try:
        from core.config_loader import load_config
        config=load_config(args.config)
        settings=resolve_settings(config.get('runtime', {}))
        if args.duration is None: args.duration=settings['run_duration_seconds'] or None
        main_variant = bool(selected and config['instances'][0]['platform'] == 'octoprint-main')
        if not main_variant:
            from core.builtin_registry import create_builtin_registry
            from core.validator import validate_config
            validate_config(config, create_builtin_registry(runtime_dir=args.runtime_dir, octoprint_python=args.octoprint_python,
                               custom_code=args.custom_code, custom_python=args.custom_python, custom_health_path=args.custom_health_path, custom_api_url=args.custom_api_url, runtime_settings=settings))
        # Diagnose a second launch before dependency preparation or child startup.
        import fcntl
        runtime_lock = args.runtime_dir / 'control.lock'
        if runtime_lock.exists():
            with runtime_lock.open('r') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise RuntimeError('This runtime is already running. Stop it with Ctrl-C or main.py stop --runtime-dir ' + str(args.runtime_dir) + ' and wait for shutdown before changing platforms') from None
        for instance in config['instances']:
            web_port = instance['services'].get('web_port')
            if instance['deployment'] == 'managed' and web_port:
                with socket.socket() as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:probe.bind(('127.0.0.1', web_port))
                    except OSError:
                        raise RuntimeError(f'Honeypot port {web_port} is already in use. Stop the previous run or change HONEYPRINT_PORT') from None
        if args.no_bootstrap and (args.octoprint_source or args.klipper_source):
            raise ValueError('Local sources require bootstrap to verify their builds')
        if main_variant and not args.no_bootstrap:
            from deployment.octoprint_main import prepare_image
            prepare_image()
        if not args.no_bootstrap and not main_variant:
            from deployment.bootstrap import install_selected
            args.octoprint_python = install_selected(config, args.octoprint_python, octoprint_source=args.octoprint_source, klipper_source=args.klipper_source)
        child_env = os.environ.copy()
        if main_variant:
            child_env['HONEYPRINT_MAIN_API_KEY'] = secrets.token_hex(32)
        if not config['instances']:raise ValueError('No configured instances')
        if args.analyst_enabled and any(args.dashboard_port in instance['services'].values() for instance in config['instances']):
            raise ValueError('Dashboard port conflicts with a platform port')
        if ssh_enabled:
            if len(config['instances']) != 1:
                raise ValueError('SSH decoy requires one selected platform instance')
            if ssh_port == args.dashboard_port and args.analyst_enabled:
                raise ValueError('SSH port conflicts with the analyst dashboard port')
            if any(ssh_port in instance['services'].values() for instance in config['instances']):
                raise ValueError('SSH port conflicts with a platform port')
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:probe.bind((ssh_host,ssh_port))
                except OSError:
                    raise RuntimeError(f'SSH port {ssh_port} is already in use. Change HONEYPRINT_SSH_PORT in .env') from None
        if telnet_enabled:
            if len(config['instances']) != 1:
                raise ValueError('Telnet decoy requires one selected platform instance')
            if telnet_port == args.dashboard_port and args.analyst_enabled:
                raise ValueError('Telnet port conflicts with the analyst dashboard port')
            if any(telnet_port in instance['services'].values() for instance in config['instances']):
                raise ValueError('Telnet port conflicts with a platform port')
            if ssh_enabled and telnet_port == ssh_port:
                raise ValueError('Telnet port conflicts with the SSH port')
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:probe.bind((telnet_host,telnet_port))
                except OSError:
                    raise RuntimeError(f'Telnet port {telnet_port} is already in use. Change HONEYPRINT_TELNET_PORT in .env') from None
        if mqtt_enabled:
            if len(config['instances']) != 1:
                raise ValueError('MQTT decoy requires one selected platform instance')
            used = {port for instance in config['instances'] for port in instance['services'].values()}
            if ((args.analyst_enabled and mqtt_port == args.dashboard_port)
                    or mqtt_port in used or (ssh_enabled and mqtt_port == ssh_port)
                    or (telnet_enabled and mqtt_port == telnet_port)):
                raise ValueError('MQTT port conflicts with another service port')
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:probe.bind((mqtt_host,mqtt_port))
                except OSError:
                    raise RuntimeError(f'MQTT port {mqtt_port} is already in use. Change HONEYPRINT_MQTT_PORT in .env') from None
        runtime=args.runtime_dir.absolute();database=runtime/settings['evidence_db_name'];alerts=runtime/settings['analysis_db_name']
        if database.resolve() == alerts.resolve(): raise ValueError('Evidence and analysis paths must differ')
        if args.analyst_enabled:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                probe.bind(('127.0.0.1',args.dashboard_port))
        ready_directory = tempfile.TemporaryDirectory(prefix='honeyprint-ready-')
        ready_file = Path(ready_directory.name) / 'ready'
        command=[sys.executable,str(ROOT/'main.py'),'run',str(args.config.absolute()),'--runtime-dir',str(runtime)]
        if args.octoprint_python:command+=['--octoprint-python',str(args.octoprint_python.absolute())]
        if args.attach_api_key_env:command+=['--attach-api-key-env',args.attach_api_key_env]
        if args.custom_code:command+=['--custom-code',str(args.custom_code.absolute())]
        if args.custom_api_url:command+=['--custom-api-url',args.custom_api_url]
        if args.custom_python:command+=['--custom-python',str(args.custom_python.absolute())]
        command+=['--custom-health-path',args.custom_health_path]
        if main_variant:
            command = [sys.executable, '-m', 'deployment.octoprint_main',
                       str(args.config), str(runtime)]
        command += ['--local-ready-file', str(ready_file)]
        children.append(subprocess.Popen(command,cwd=ROOT,env=child_env,start_new_session=True))
        deadline=time.monotonic()+settings['startup_timeout_seconds']
        while not ready_file.exists():
            if stopping.wait(0.1):return 0
            if children[0].poll() is not None or time.monotonic()>deadline:
                raise RuntimeError('Framework startup failed')
        # Remove startup and shutdown rows left by older local launchers.
        if not args.preserve_evidence:
            with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=rw', uri=True,
                                         timeout=settings['sqlite_busy_timeout_seconds'])) as connection:
                with connection:
                    connection.execute("DELETE FROM events WHERE json_extract(payload, '$.event_type') = 'framework.lifecycle'")
        if settings['analysis_enabled']:
            # Create the alert schema before the dashboard opens it; avoid a startup race.
            from telemetry.analysis.alerts import AlertStore
            with AlertStore(alerts, timeout=settings['sqlite_busy_timeout_seconds']): pass
            children.append(subprocess.Popen([sys.executable,'-m','telemetry.analysis.service','--database',str(database),
                '--alerts',str(alerts),'--watch','--interval',str(settings['analysis_interval_seconds']),
                '--batch-size',str(settings['analysis_batch_size']),
                '--sqlite-timeout',str(settings['sqlite_busy_timeout_seconds'])],cwd=ROOT,start_new_session=True))
        if args.model_zip and args.analyst_enabled:
            from telemetry.analysis.ml_service import open_store
            with closing(open_store(alerts)):
                pass
        if args.analyst_enabled:
            dashboard_command=[sys.executable,'-m','dashboard.server','--database',str(database),
                '--port',str(args.dashboard_port),'--page-size',str(settings['dashboard_page_size']),
                '--request-timeout',str(settings['dashboard_request_timeout_seconds']),
                '--sqlite-timeout',str(settings['sqlite_busy_timeout_seconds'])]
            if settings['analysis_enabled']: dashboard_command += ['--alerts',str(alerts)]
            if args.model_zip: dashboard_command += ['--predictions',str(alerts)]
            children.append(subprocess.Popen(dashboard_command,cwd=ROOT,start_new_session=True))
            deadline=time.monotonic()+settings['dashboard_startup_timeout_seconds']
            while True:
                if stopping.wait(0.1):return 0
                if any(p.poll() is not None for p in children):raise RuntimeError('A local service stopped unexpectedly')
                connection=http.client.HTTPConnection('127.0.0.1',args.dashboard_port,timeout=settings['dashboard_request_timeout_seconds'])
                try:
                    connection.request('GET','/health');response=connection.getresponse()
                    if response.status==200 and json.loads(response.read(4096)) == {'ready': True}:break
                except (OSError,ValueError,http.client.HTTPException):pass
                finally:connection.close()
                if time.monotonic()>deadline:raise RuntimeError('Dashboard startup failed')
        if ssh_enabled:
            instance=config['instances'][0]
            control_args=(['--control-port',str(instance['services']['web_port']),
                           '--runtime-dir',str(runtime)]
                          if instance['deployment']=='managed' and instance['platform'] in ('octoprint','octoprint-main','klipper','custom_lab')
                          and instance['simulation'] in ('virtual_printer','avr_sim','lab_sim') else [])
            ssh_ready_directory=tempfile.TemporaryDirectory(prefix='honeyprint-ssh-')
            ssh_ready=Path(ssh_ready_directory.name)/'ready'
            ssh_env=child_env.copy()
            ssh_env['HONEYPRINT_SSH_USERNAME']=selected['ssh_username']
            ssh_env['HONEYPRINT_SSH_PASSWORD']=selected['ssh_password']
            ssh_command=[sys.executable,'-m','services.ssh_decoy',
                '--host',ssh_host,'--port',str(ssh_port),'--database',str(database),
                '--instance-id',instance['id'],'--platform',instance['platform'],
                '--host-key',str(runtime/'ssh_host_key'),'--ready-file',str(ssh_ready),*control_args]
            children.append(subprocess.Popen(ssh_command,cwd=ROOT,env=ssh_env,start_new_session=True))
            deadline=time.monotonic()+settings['startup_timeout_seconds']
            while not ssh_ready.exists():
                if stopping.wait(0.1):return 0
                if any(p.poll() is not None for p in children) or time.monotonic()>deadline:
                    raise RuntimeError('SSH service startup failed')
        if telnet_enabled:
            instance=config['instances'][0]
            control_args=(['--control-port',str(instance['services']['web_port']),
                           '--runtime-dir',str(runtime)]
                          if instance['deployment']=='managed' and instance['platform'] in ('octoprint','octoprint-main','klipper','custom_lab')
                          and instance['simulation'] in ('virtual_printer','avr_sim','lab_sim') else [])
            telnet_ready_directory=tempfile.TemporaryDirectory(prefix='honeyprint-telnet-')
            telnet_ready=Path(telnet_ready_directory.name)/'ready'
            telnet_env=child_env.copy()
            telnet_env['HONEYPRINT_TELNET_USERNAME']=selected['telnet_username']
            telnet_env['HONEYPRINT_TELNET_PASSWORD']=selected['telnet_password']
            telnet_command=[sys.executable,'-m','services.telnet_decoy',
                '--host',telnet_host,'--port',str(telnet_port),'--database',str(database),
                '--instance-id',instance['id'],'--platform',instance['platform'],
                '--ready-file',str(telnet_ready),*control_args]
            children.append(subprocess.Popen(telnet_command,cwd=ROOT,env=telnet_env,start_new_session=True))
            deadline=time.monotonic()+settings['startup_timeout_seconds']
            while not telnet_ready.exists():
                if stopping.wait(0.1):return 0
                if any(p.poll() is not None for p in children) or time.monotonic()>deadline:
                    raise RuntimeError('Telnet service startup failed')
        if mqtt_enabled:
            instance=config['instances'][0]
            control_args=(['--control-port',str(instance['services']['web_port']),
                           '--runtime-dir',str(runtime)]
                          if instance['deployment']=='managed' and instance['platform'] in ('octoprint','octoprint-main','klipper','custom_lab')
                          and instance['simulation'] in ('virtual_printer','avr_sim','lab_sim') else [])
            mqtt_ready_directory=tempfile.TemporaryDirectory(prefix='honeyprint-mqtt-')
            mqtt_ready=Path(mqtt_ready_directory.name)/'ready'
            mqtt_env=child_env.copy()
            mqtt_env['HONEYPRINT_MQTT_USERNAME']=selected['mqtt_username']
            mqtt_env['HONEYPRINT_MQTT_PASSWORD']=selected['mqtt_password']
            mqtt_command=[sys.executable,'-m','services.mqtt_decoy',
                '--host',mqtt_host,'--port',str(mqtt_port),'--database',str(database),
                '--instance-id',instance['id'],'--platform',instance['platform'],
                '--ready-file',str(mqtt_ready),*control_args]
            children.append(subprocess.Popen(mqtt_command,cwd=ROOT,env=mqtt_env,start_new_session=True))
            deadline=time.monotonic()+settings['startup_timeout_seconds']
            while not mqtt_ready.exists():
                if stopping.wait(0.1):return 0
                if any(p.poll() is not None for p in children) or time.monotonic()>deadline:
                    raise RuntimeError('MQTT service startup failed')
        if args.model_zip:
            if any(find_spec(name) is None for name in ('catboost', 'joblib', 'pandas')):
                print('Installing pinned optional ML dependencies',flush=True)
                subprocess.run([sys.executable,'-m','pip','install','-r',str(ROOT/'requirements-ml.txt')],check=True)
            print('Loading advisory ML in the background', flush=True)
            children.append(subprocess.Popen([sys.executable,'-m','telemetry.analysis.ml_service','--database',str(database),
                '--predictions',str(alerts),'--model-zip',str(args.model_zip)],cwd=ROOT,start_new_session=True))
        links=', '.join(f'http://127.0.0.1:{i["services"]["web_port"]}' for i in config['instances'])
        print(f'Local services ready. Honeypot: {links}. Logs: {database}. Ctrl-C stops all services.',flush=True)
        if settings['analysis_enabled']:print(f'Analysis findings: {alerts}',flush=True)
        if ssh_enabled:print(f'SSH decoy: ssh -p {ssh_port} {selected["ssh_username"]}@127.0.0.1',flush=True)
        if telnet_enabled:print(f'Telnet decoy: telnet 127.0.0.1 {telnet_port}',flush=True)
        if mqtt_enabled:print(f'MQTT decoy: 127.0.0.1:{mqtt_port}, topic printer/{instance["id"]}/#',flush=True)
        if args.analyst_enabled:print(f'Analyst dashboard: http://127.0.0.1:{args.dashboard_port} (port {args.dashboard_port})',flush=True)
        if args.model_zip:print('Advisory ML classification enabled; low-confidence and candidate results require review.',flush=True)
        started=time.monotonic()
        while not stopping.wait(0.2):
            if terminal_parent is not None and os.getppid() != terminal_parent:
                stopping.set()
                break
            if children[0].poll() == 0:break  # Explicit framework stop also closes companion services.
            if any(p.poll() is not None for p in children):raise RuntimeError('A local service stopped unexpectedly')
            if args.duration is not None and time.monotonic()-started>=args.duration:break
        return 0
    except (OSError,ValueError,RuntimeError,sqlite3.Error,KeyError,ModuleNotFoundError,subprocess.SubprocessError) as error:
        if stopping.is_set():
            return 0
        if isinstance(error, OSError) and error.errno == errno.EADDRINUSE:
            print(f'Local startup failed: dashboard port {args.dashboard_port} is already in use. Stop the existing run with main.py stop --runtime-dir followed by your selected runtime directory, or change HONEYPRINT_DASHBOARD_PORT in .env.',file=sys.stderr)
        else:
            print(f'Local startup failed: {error}',file=sys.stderr)
        return 1
    finally:
        stop_children(children, timeout=settings['shutdown_timeout_seconds'])
        if ready_directory:ready_directory.cleanup()
        if ssh_ready_directory:ssh_ready_directory.cleanup()
        if telnet_ready_directory:telnet_ready_directory.cleanup()
        if mqtt_ready_directory:mqtt_ready_directory.cleanup()
        if generated:generated.cleanup()
        for sig,handler in previous.items():signal.signal(sig,handler)
        if children and children[0].returncode != 0:
            return 1


if __name__=='__main__':raise SystemExit(main())
