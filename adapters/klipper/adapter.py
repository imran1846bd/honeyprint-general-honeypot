"""Managed upstream Klipper with real AVR firmware and passive state observations.

The MCU and Moonraker remain on an internal Docker network. The loopback bridge
serves Mainsail, native JSON API and G-code files, and forwards live WebSocket RPC.
"""
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from telemetry.artifact_storage import ArtifactStorage
from core.storage_paths import artifact_root
from deployment.mainsail import installed
from core.print_activity import ACTIVE, JobScheduler
from core.stock_gcode import stock_files
from adapters.klipper.disguise import Disguise
from adapters.klipper.http_bridge import create_bridge
from adapters.base_adapter import AdapterError, PlatformAdapter
from core.profile_loader import load_profile
from deployment.klipper_environment import KlipperEnvironment, PINS
from plugins.manufacturing.pipeline import STAGES, validate_stages
from adapters.klipper.native_transport import request as native_request
from core.gcode_files import safe_label, valid_directory, valid_gcode_name

# A real Klipper printer that hits an MCU shutdown (e.g. "Timer too close" on dense
# G-code) stays online; the operator runs FIRMWARE_RESTART. HoneyPrint does the same
# instead of stopping the honeypot, unless it keeps happening.
RECOVERY_GRACE_SECONDS = 90
OBSERVATION_GRACE_SECONDS = 15
RESTART_RETRY_SECONDS = 10
RECOVERY_ATTEMPTS = 4
MAX_RESUME_CRASHES = 2  # a print that keeps crashing the board is abandoned, not resumed forever
SCHEDULER_PAUSE_SECONDS = 45


def revision_matches(version, revision):
    """Match Git's seven to forty digit abbreviated native commit identity."""
    candidates = re.findall(r'(?:^|g|-)([0-9a-f]{7,40})(?=$|[-+])', version)
    return any(revision.startswith(candidate) for candidate in candidates)


def deliberate_stop(reason):
    """True for a shutdown someone asked for: M112 or an emergency stop from Mainsail/the API.

    Moonraker's /printer/emergency_stop reports "Shutdown due to webhooks request".
    Such a print is never resumed automatically.
    """
    text = str(reason).lower()
    return 'm112' in text or 'emergency' in text or 'webhooks request' in text


def resume_allowed(reason):
    return not deliberate_stop(reason) and any(message in reason.lower() for message in (
        'timer too close', 'move queue overflow', 'scheduled digital out event will exceed max_duration',
    ))


class KlipperAdapter(PlatformAdapter):
    platform_id = 'klipper'

    def __init__(self, *, runtime_dir=None, artifact_settings=None):
        from core.runtime_settings import resolve_settings
        self.settings = resolve_settings(artifact_settings)
        self.runtime_dir = Path(runtime_dir or ".honeyprint")
        self.artifacts = None
        self.frontend = None
        self.environment = None
        self.profile = None
        self.stopped = threading.Event()
        self.observer = None
        self.observer_error = False
        self.was_ready = False
        self.server = None
        self.server_thread = None
        self.sink = None
        self.recovering_since = None
        self.recovery_attempts = 0
        self.next_recovery_at = 0.
        self.resume = None
        self.last_resume = None
        self.last_resume_at = 0.
        self.last_native_state = None
        self.observation_interrupted_at = None
        self.activity = None
        self.resume_crashes = 0
        self.stock_checksums = {}
        self.stock_starting = None

    def capabilities(self):
        return {'deployment': ['managed'], 'simulators': ['avr_sim'],
                'services': ['web_port'], 'stages': list(STAGES), 'frontends': ['mainsail'], 'apis': ['moonraker'],
                'recipes': {'managed': 'klipper_managed'}}

    def validate(self, cfg, context):
        if cfg['deployment'] != 'managed' or cfg['simulation'] != 'avr_sim':
            raise AdapterError('Klipper supports managed AVR simulation only')
        from deployment.docker.klipper.settings import resolve_klipper_settings
        resolve_klipper_settings(cfg.get('klipper_settings', {}))
        load_profile(cfg['printer_profile'])
        validate_stages(cfg.get('stages', ()))

    def prepare(self, plan):
        if self.environment is not None:
            raise AdapterError('Klipper adapter is already prepared')
        self.profile = load_profile(plan['config']['printer_profile'])
        self.frontend = installed() if plan["config"].get("frontend") == "mainsail" else None
        self.artifacts = ArtifactStorage(artifact_root(self.runtime_dir,self.settings) / plan["config"]["id"],
            max_bytes=(None if self.settings['artifact_max_total_bytes']==104857600 else self.settings['artifact_max_total_bytes']),
            max_artifacts=self.settings["artifact_max_files"],
            max_file_bytes=(None if self.settings['artifact_max_file_bytes']==1048576 else self.settings['artifact_max_file_bytes']))
        self.environment = KlipperEnvironment.prepare()
        self.stopped.clear()
        self.observer_error = False
        self.was_ready = False
        self.last_native_state = None
        self.observation_interrupted_at = None
        self.recovering_since = self.resume = self.last_resume = None
        self.recovery_attempts = self.resume_crashes = 0
        self.next_recovery_at = 0.
        self.stock_checksums.clear()

    def launch_or_attach(self, plan):
        if self.environment is None:
            raise AdapterError('Klipper adapter has not been prepared')
        self.environment.start(self.profile, plan['config'].get('klipper_settings'))
        try:
            # The SSH/Telnet/MQTT consoles drive the printer through this bridge. They send this
            # secret so their own requests are not recorded a second time as web visits.
            import secrets
            control_token = secrets.token_hex(32)
            token_file = self.runtime_dir / plan["config"]["id"] / 'control_token'
            token_file.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, 'w') as handle:
                handle.write(control_token)
            self.server = create_bridge(self.environment, plan["config"]["services"]["web_port"], self._bridge_event, artifacts=self.artifacts, frontend=self.frontend, common_settings=self.settings, printer_profile=self.profile, control_token=control_token,
                                        host=os.environ.get('HONEYPRINT_KLIPPER_WEB_HOST', '127.0.0.1'),
                                        disguise=Disguise(token_file.parent, PINS['klipper']),
                                        visitor_active=self._visitor_active, stock_print=self._owns_stock_print)
        except Exception:
            self.environment.stop()
            raise AdapterError("Klipper API bridge could not bind") from None
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if self.health(self.environment)["ready"]:
                if self.frontend:
                    # Use native paced progress, including for files with slicer offsets.
                    from adapters.klipper.native_transport import request
                    body = json.dumps({
                        'namespace': 'mainsail',
                        'key': 'general.calcPrintProgress',
                        'value': 'file-absolute',
                    }).encode()
                    status, _, _ = request(self.environment, 'POST', '/server/database/item', body)
                    if status != 200:
                        raise AdapterError('Mainsail print progress defaults could not be initialized')
                    # The owned simulator starts at a known in-bounds position.
                    # Mark its axes homed so Mainsail enables both jog directions.
                    volume = self.profile['volume']
                    position = (volume['width'] / 2, volume['depth'] / 2, min(15., volume['height'] / 2))
                    x, y, z = position
                    script = f'SET_KINEMATIC_POSITION X={x} Y={y} Z={z} SET_HOMED=XYZ'
                    body = json.dumps({'script': script}).encode()
                    status, _, _ = request(self.environment, 'POST', '/printer/gcode/script', body)
                    if status != 200:
                        raise AdapterError('Klipper simulator jog position could not be initialized')
                # Restore named uploads after the ephemeral container restarts.
                # Bundled examples are available on a fresh installation too.
                from adapters.klipper.native_transport import upload_file
                defaults = stock_files()
                retained_root = self.artifacts.root / 'uploaded'
                retained = sorted(path for path in retained_root.rglob('*')
                                  if path.is_file() and not path.is_symlink() and valid_gcode_name(path.name))
                names = {str(path.relative_to(retained_root)) for path in retained}
                for source in defaults:
                    if source.name in names:
                        continue
                    status, _, _ = upload_file(self.environment, source.name, source)
                    if status != 201:
                        raise AdapterError('Bundled G-code could not be installed')
                    self.stock_checksums[source.name] = hashlib.sha256(source.read_bytes()).hexdigest()
                for source in retained:
                    directory = source.parent.relative_to(retained_root).as_posix()
                    directory = '' if directory == '.' else directory
                    if not valid_directory(directory):
                        continue
                    try:
                        status, _, _ = upload_file(self.environment, source.name, source, directory=directory)
                        if status == 201:
                            continue
                    except (AdapterError, OSError):
                        pass
                    print(f'Retained Klipper G-code could not be restored: {safe_label(source.name)}',
                          file=sys.stderr, flush=True)
                return self.environment
            time.sleep(0.5)
        self.stop(self.environment)
        raise AdapterError("Klipper did not reach verified MCU readiness")

    def _unhealthy(self, reason):
        if self.was_ready:
            print(f'Klipper runtime became unavailable: {reason}', file=sys.stderr, flush=True)
            self.was_ready = False
            try:
                tail = self.environment.diagnostic_tail()
                if tail:
                    destination = self.runtime_dir / 'klipper-failure.log'
                    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                                     dir=self.runtime_dir, delete=False) as buffer:
                        pending = Path(buffer.name)
                        try:
                            buffer.write(f'{reason}\n\n{tail[-65536:]}\n')
                            buffer.close()
                            os.replace(pending, destination)
                        finally:
                            pending.unlink(missing_ok=True)
                    print(f'Native Klipper logs: {destination}', file=sys.stderr, flush=True)
            except (AdapterError, OSError):
                pass
        return {'ready': False, 'reason': reason}

    def health(self, instance):
        if instance is not self.environment:
            raise AdapterError('Unknown Klipper handle')
        if self.observer_error:
            return self._unhealthy(self.observer_error)
        if self.server and self.server.audit_failed:
            return self._unhealthy('API audit events could not be queued')
        try:
            if not instance.running():
                return self._unhealthy('owned simulator container stopped')
            server = instance.request('/server/info')
            state = server['klippy_state']
            if self.was_ready and state in ('shutdown', 'error') and server['klippy_connected']:
                return self._recover(instance, state)
            if state != 'ready' or not server['klippy_connected']:
                return self._observation_issue('Moonraker lost its ready Klipper connection', state)
            if server['failed_components'] or server['warnings']:
                return self._unhealthy('Moonraker reported a component failure or warning')
            sample = self.last_native_state
            if sample and self.recovering_since is None and time.monotonic() - sample[0] < 2:
                state = sample[1]
            else:
                state = instance.request('/printer/objects/query?toolhead&extruder&heater_bed&mcu')['status']
            mcu = state['mcu']
            temperature = state['extruder']['temperature']
            if not (revision_matches(mcu['mcu_version'], PINS['klipper'])
                    and mcu['mcu_constants']['MCU'] == 'atmega644p'
                    and mcu['last_stats'].get('bytes_read', 0) > 0
                    and math.isfinite(temperature) and 0 < temperature < 350):
                # Right after a board reset the counters and thermistor readings are still settling.
                return self._observation_issue('simulated MCU telemetry failed validation')
            if self.recovering_since is not None:
                # Recovered only once Klipper is ready and its MCU readings are valid again.
                self.recovering_since = None
                self.recovery_attempts = 0
                if not self.resume:
                    self.resume_crashes = 0
                self._record_state('recovered', {'klippy_state': 'ready'})
                if self.resume:
                    self._resume_print(instance, self.resume)
                    self.resume = None
        except (AdapterError, KeyError, ValueError, TypeError):
            return self._observation_issue('native MCU observation unavailable')
        if self.observation_interrupted_at is not None:
            self.observation_interrupted_at = None
            self._record_state('observation_restored', {'klippy_state': 'ready'})
        self.was_ready = True
        return {'ready': True, 'mcu': 'atmega644p', 'mcu_version': mcu['mcu_version'],
                'temperature': temperature, 'simulation': True, 'virtual_homing': True}

    def _bridge_event(self, event):
        """Evidence from the web bridge; a visitor's command also holds the job scheduler back."""
        method = event.get('metadata', {}).get('method', '')
        if (event.get('outcome') != 'rejected' and isinstance(method, str)
                and method.startswith(('printer.print.', 'printer.gcode.script', 'printer.restart',
                                       'printer.firmware_restart', 'printer.emergency_stop',
                                       'server.files.delete', 'server.files.move', 'server.files.copy'))):
            self._visitor_active()
        return self.sink(event) if self.sink else None

    def _owns_stock_print(self, filename):
        return bool(filename and (filename == self.stock_starting
                                  or (self.activity and self.activity.owns(filename))))

    def _visitor_active(self):
        if self.activity is not None:
            self.activity.visitor_active()

    def _observation_issue(self, reason, state='unavailable'):
        now = time.monotonic()
        if not self.was_ready:
            return self._unhealthy(reason)
        if self.recovering_since is not None:
            return self._recover(self.environment, state)
        if self.observation_interrupted_at is None:
            self.observation_interrupted_at = now
            self._record_state('observation_interrupted', {'reason': reason})
        if now - self.observation_interrupted_at >= OBSERVATION_GRACE_SECONDS:
            return self._recover(self.environment, state)
        return {'ready': True, 'degraded': True, 'reason': reason}

    def _record_state(self, action, metadata):
        if self.sink:
            try:
                self.sink({'source': 'klipper', 'event_type': 'printer.state', 'action': action,
                           'outcome': 'observed', 'simulation': True, 'metadata': metadata})
            except Exception:
                pass

    def _recover(self, instance, state):
        """Record an MCU shutdown and restart the firmware, as a printer operator would."""
        now = time.monotonic()
        if self.recovering_since is not None:
            if now < self.next_recovery_at:
                return {'ready': True, 'recovering': True, 'klippy_state': state}
            if self.recovery_attempts >= RECOVERY_ATTEMPTS or now - self.recovering_since >= RECOVERY_GRACE_SECONDS:
                return self._unhealthy('Klipper could not recover the simulated MCU')
        else:
            self.recovering_since = now
            reason = ''
            try:
                _, _, body = native_request(instance, 'GET', '/printer/info', timeout=4)
                reason = json.loads(body)['result'].get('state_message', '')
            except (AdapterError, ValueError, KeyError, TypeError):
                pass
            reason = ' '.join(str(reason).split())
            self._record_state('shutdown', {'klippy_state': state, 'reason': safe_label(reason, 240)})
            self.last_native_state = None
            self.resume = self._print_to_resume(instance, reason)
            if self.resume and self.activity and self.activity.owns(self.resume['filename']):
                self.resume = None
            if deliberate_stop(reason):
                self.last_resume = None
            elif (self.resume is None and self.last_resume and resume_allowed(reason) and now - self.last_resume_at < 180
                  and self._job_state(instance) in ('standby', 'printing', 'paused', 'error')):
                self.resume_crashes += 1
                self.resume = self.last_resume if self.resume_crashes < MAX_RESUME_CRASHES else None
                if self.resume is None:
                    self.last_resume = None
            self.shutdown_reason = safe_label(reason, 240)
            if self.activity is not None:
                self.activity.hold(SCHEDULER_PAUSE_SECONDS)
        self.recovery_attempts += 1
        try:
            instance.reset_mcu()
        except AdapterError as error:
            self._record_state('firmware_restart_failed', {'reason': str(error),
                                                           'attempt': self.recovery_attempts})
        else:
            self._record_state('firmware_restart', {'reason': 'automatic recovery',
                                                    'shutdown_reason': self.shutdown_reason,
                                                    'attempt': self.recovery_attempts})
        self.next_recovery_at = time.monotonic() + RESTART_RETRY_SECONDS
        return {'ready': True, 'recovering': True, 'klippy_state': state}

    def _print_to_resume(self, instance, reason):
        """Save a print the emulated board interrupted, so it can continue after recovery.

        Only crashes of the emulated MCU are resumed ("Timer too close", "Move queue
        overflow", ...). An M112 emergency stop is a real action and is never resumed.
        """
        if not resume_allowed(reason):
            return None
        try:
            _, _, body = native_request(instance, 'GET',
                '/printer/objects/query?print_stats&virtual_sdcard&gcode_move&extruder&heater_bed', timeout=4)
            status = json.loads(body)['result']['status']
            job, card, move = status['print_stats'], status['virtual_sdcard'], status['gcode_move']
            progress, position = card.get('progress') or 0, card.get('file_position') or 0
            # A crash right at the start (position 0) restarts the file from the beginning.
            # Klipper reports an interrupted print as "paused" at the moment of the MCU shutdown.
            if (job.get('state') not in (*ACTIVE, 'error') or not job.get('filename')
                    or progress >= 1 or not 0 <= position < card.get('file_size', 0)):
                return None
            folder, _, name = job['filename'].rpartition('/')
            if (not valid_directory(folder) or not valid_gcode_name(name)
                    or any(character in job['filename'] for character in ';#*')):
                return None
            x, y, z, e = move['gcode_position']
            bounds = self.profile['volume']
            if not (0 <= x <= bounds['width'] and 0 <= y <= bounds['depth'] and 0 <= z <= bounds['height']):
                return None
            return {'filename': job['filename'], 'file_position': int(position), 'x': x, 'y': y, 'z': z, 'e': e,
                    'absolute': bool(move.get('absolute_coordinates', True)),
                    'absolute_extrude': bool(move.get('absolute_extrude', True)),
                    'hotend': status['extruder'].get('target') or 0,
                    'bed': status.get('heater_bed', {}).get('target') or 0}
        except Exception:
            return None

    def _job_state(self, instance):
        try:
            _, _, body = native_request(instance, 'GET', '/printer/objects/query?print_stats', timeout=4)
            return json.loads(body)['result']['status']['print_stats'].get('state')
        except Exception:
            return None

    def _resume_print(self, instance, saved):
        """Reheat, return to the saved position and continue the same file from where it stopped."""
        self.last_resume, self.last_resume_at = saved, time.monotonic()
        lines = []
        if saved['bed']: lines += [f"M140 S{saved['bed']:.0f}", f"M190 S{saved['bed']:.0f}"]
        if saved['hotend']: lines += [f"M104 S{saved['hotend']:.0f}", f"M109 S{saved['hotend']:.0f}"]
        lines += ['G28', 'G90', f"G1 Z{min(saved['z'] + 2, self.profile['volume']['height']):.3f} F600", f"G1 X{saved['x']:.3f} Y{saved['y']:.3f} F3000",
                  f"G1 Z{saved['z']:.3f} F600", f"G92 E{saved['e'] if saved['absolute_extrude'] else 0:.5f}",
                  'G90' if saved['absolute'] else 'G91', 'M82' if saved['absolute_extrude'] else 'M83',
                  f"M23 {saved['filename']}", f"M26 S{saved['file_position']}", 'M24']
        try:
            status, _, _ = native_request(instance, 'POST', '/printer/gcode/script',
                                          json.dumps({'script': '\n'.join(lines)}).encode())
            outcome = 'observed' if 200 <= status < 300 else 'rejected'
        except Exception:
            outcome = 'rejected'
        if self.sink:
            try:
                self.sink({'source': 'klipper', 'event_type': 'printer.job', 'action': 'resumed', 'outcome': outcome,
                           'simulation': True, 'metadata': {'filename': saved['filename'].rsplit('/', 1)[-1][:120],
                                                            'file_position': saved['file_position'],
                                                            'reason': 'automatic resume after MCU recovery'}})
            except Exception:
                pass

    def observe(self, instance, sink):
        if instance is not self.environment or self.observer is not None:
            raise AdapterError('Invalid Klipper observation setup')
        self.sink = sink
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

        def poll():
            previous = None
            previous_job = None
            last_job_sample = float('-inf')
            failing_since = None
            while not self.stopped.is_set():
                try:
                    state = instance.request('/printer/objects/query?toolhead&extruder&heater_bed&mcu&print_stats&virtual_sdcard')['status']
                    self.last_native_state = (time.monotonic(), state)
                    metadata = {'position': state['toolhead']['position'],
                                'temperature': state['extruder']['temperature'],
                                'target': state['extruder']['target'],
                                'mcu_bytes_read': state['mcu']['last_stats'].get('bytes_read', 0)}
                    job = state['print_stats']
                    name = job.get('filename')
                    progress = state.get('virtual_sdcard', {}).get('progress')
                    job_state = job['state']
                    job_metadata = {'filename': name.rsplit('/', 1)[-1][:120] if isinstance(name, str) else None,
                                    'state': job_state,
                                    'progress': round(progress * 100, 2) if type(progress) in (int, float)
                                    and math.isfinite(progress) else None,
                                    'position': state['toolhead']['position'],
                                    'temperature': state['extruder']['temperature'],
                                    'bed_temperature': state.get('heater_bed', {}).get('temperature')}
                    if job_state == 'error' and job.get('message'):
                        # Klipper's own reason, e.g. "Move exceeds maximum extrusion".
                        job_metadata['reason'] = safe_label(str(job['message']), 200)
                    active = job_state in ACTIVE
                    scheduled = active and self._owns_stock_print(job_metadata['filename'])
                    was_active = previous_job is not None and previous_job['state'] in ACTIVE
                    same_job = previous_job is not None and job_metadata['filename'] == previous_job['filename']
                    automatic = scheduled or (was_active and same_job and previous_job.get('automatic'))
                    if automatic:
                        job_metadata['automatic'] = True
                    if not automatic and metadata != previous:
                        accepted = sink({'source': 'klipper', 'event_type': 'printer.state',
                                         'action': 'poll', 'outcome': 'observed',
                                         'simulation': True, 'metadata': metadata})
                        if accepted is False:
                            self.observer_error = 'printer state events could not be queued'
                            return
                    previous = metadata
                    now = time.monotonic()
                    transition = previous_job is None or job_state != previous_job['state'] or not same_job
                    capture_job = not automatic or job_state == 'cancelled' or (job_state == 'paused' and transition)
                    if capture_job and (active or was_active) and (transition or active and now - last_job_sample >= 5):
                        accepted = sink({'source': 'klipper', 'event_type': 'printer.job',
                                         'action': 'progress' if active else job_state,
                                         'outcome': 'observed', 'simulation': True,
                                         'metadata': job_metadata})
                        if accepted is False:
                            self.observer_error = 'print job events could not be queued'
                            return
                        last_job_sample = now
                    previous_job = job_metadata
                    failing_since = None
                except Exception:
                    # Klipper is briefly unavailable during a firmware restart; keep polling.
                    failing_since = failing_since or time.monotonic()
                    if time.monotonic() - failing_since > RECOVERY_GRACE_SECONDS:
                        self.observer_error = 'printer state polling failed'
                        return
                self.stopped.wait(1)
        self.observer = threading.Thread(target=poll, daemon=True, name='klipper-observer')
        self.observer.start()
        volume = self.profile['volume']
        if (self.settings['activity_enabled'] and self.profile['heated_bed']
                and min(volume['width'], volume['depth']) >= 210 and volume['height'] >= 12):
            def activity_state():
                if not self.was_ready or self.recovering_since is not None or self.resume is not None:
                    return False, False, None
                status, _, body = native_request(instance, 'GET',
                    '/printer/objects/query?print_stats&webhooks', timeout=3)
                if status != 200:
                    return False, False, None
                result = json.loads(body)['result']['status']
                job = result['print_stats']
                return (result['webhooks']['state'] == 'ready', job['state'] in ACTIVE, job['filename'],
                        job['state'] == 'paused')

            def start_stock(filename):
                checksum = self.stock_checksums.get(filename)
                if not checksum or not instance.stock_matches(filename, checksum):
                    return False
                self.stock_starting = filename
                accepted = False
                try:
                    status, _, _ = native_request(instance, 'POST', '/printer/print/start',
                        json.dumps({'filename': filename}).encode(), timeout=4)
                    accepted = 200 <= status < 300
                    return accepted
                finally:
                    if not accepted:
                        self.stock_starting = None

            def stock_started(_filename):
                self.stock_starting = None

            def resume_stock(filename):
                status, _, _ = native_request(instance, 'POST', '/printer/print/resume', b'', timeout=4)
                return 200 <= status < 300

            self.activity = JobScheduler(self.stopped, activity_state, start_stock, stock_started, name='klipper',
                                         resume_print=resume_stock, rest_after_job=False)
            self.activity.start()

    def stop(self, instance, *, owned_only=True):
        if not owned_only or instance is not self.environment:
            raise AdapterError('Klipper cleanup requires its owned handle')
        self.stopped.set()
        if self.activity is not None:
            self.activity.join()
            if self.activity.thread.is_alive():
                raise AdapterError('Klipper print scheduler did not stop')
            self.activity = None
        if self.server is not None:
            if self.server_thread is not None:
                self.server.shutdown()
                self.server_thread.join(10)
            self.server.server_close()
            self.server = self.server_thread = None
        if self.observer:
            self.observer.join(10)
            if self.observer.is_alive():
                raise AdapterError('Klipper observer did not stop')
            self.observer = None
        instance.stop()
        self.environment = None
        self.sink = None

    def cleanup_prepared(self, plan):
        if self.environment is not None:
            self.stop(self.environment)
