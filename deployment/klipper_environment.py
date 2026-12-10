"""Owned, isolated upstream Klipper containers; no host devices or socket mounts."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import time
import uuid
from dataclasses import dataclass
from adapters.base_adapter import AdapterError

IMAGE = 'honeyprint-klipper:1'
PINS = {'klipper': os.environ.get('_HONEYPRINT_KLIPPER_REV', 'e2b99a9159f992169c1ba53029dec020e850cc99'),
        'moonraker': '9e676eba6b02661a4dfa3ec6e7ac3f3504498e6d',
        'simulavr': '32985f745c237bf8dcd2718235d01c8b1fb0491d'}
CONFIG_SCHEMA = '4'


def recipe_sha256():
    folder = Path(__file__).resolve().parent / 'docker/klipper'
    digest = hashlib.sha256()
    for name in ('Dockerfile', 'avr_bridge.py', 'entrypoint.py', 'patch_cancel.py', 'settings.py'):
        digest.update(name.encode() + b'\0' + (folder / name).read_bytes())
    return digest.hexdigest()


def docker(*args, timeout=30):
    try:
        result = subprocess.run(['docker', *args], capture_output=True, text=True,
                                timeout=timeout, check=True)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise AdapterError('Docker operation failed; check the engine and Klipper image') from None


@dataclass
class KlipperEnvironment:
    token: str
    image: str
    name: str
    network: str
    created_network: bool = False
    created_container: bool = False

    @classmethod
    def prepare(cls):
        info = json.loads(docker('image', 'inspect', os.environ.get('_HONEYPRINT_KLIPPER_IMAGE', IMAGE)))[0]
        labels = info['Config'].get('Labels') or {}
        if any(labels.get('org.honeyprint.' + key + '.revision') != value
               for key, value in PINS.items()):
            raise AdapterError('Klipper image source revisions do not match the recipe')
        source_hash = os.environ.get('_HONEYPRINT_KLIPPER_SOURCE_SHA256')
        if source_hash and labels.get('org.honeyprint.klipper.source.sha256') != source_hash:
            raise AdapterError('Klipper image does not match the selected local source snapshot')
        if labels.get('org.honeyprint.klipper.config.schema') != CONFIG_SCHEMA:
            raise AdapterError('Klipper image lacks the current configuration schema')
        if labels.get('org.honeyprint.klipper.recipe.sha256') != recipe_sha256():
            raise AdapterError('Klipper image does not match the current simulator recipe')
        if info['Config']['User'] != '10001:10001':
            raise AdapterError('Klipper image must use the unprivileged runtime account')
        token = uuid.uuid4().hex
        name = 'honeyprint-klipper-' + token
        return cls(token, info['Id'], name, name + '-network')

    def start(self, profile, settings=None):
        from deployment.docker.klipper.settings import resolve_klipper_settings
        native = resolve_klipper_settings(settings)
        try:
            network = 'none'
            containment_label = []
            if os.environ.get('HONEYPRINT_KLIPPER_NO_NETWORK') == '1':
                containment_label = ['--label', 'org.honeyprint.aws.klipper=1']
            else:
                docker('network', 'create', '--internal', '--label',
                       'org.honeyprint.owner=' + self.token, self.network)
                self.created_network = True
                network = self.network
            docker('run', '--detach', '--name', self.name, '--network', network,
                   '--label', 'org.honeyprint.owner=' + self.token, *containment_label,
                   '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
                   '--pids-limit=128', '--memory=1g',
                   f'--cpus={min(4, os.cpu_count() or 1)}',
                   '--log-opt=max-size=10m', '--log-opt=max-file=3',
                   '--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,uid=10001,gid=10001,mode=0700',
                   '--tmpfs=/data:rw,nosuid,nodev,noexec,size=256m,uid=10001,gid=10001,mode=0700',
                   '--env', 'HONEYPRINT_PROFILE_JSON=' + json.dumps(profile),
                   '--env', 'HONEYPRINT_KLIPPER_SETTINGS_JSON=' + json.dumps(native), self.image)
            self.created_container = True
        except AdapterError:
            self.stop()
            raise

    def running(self):
        if not self.created_container:
            return False
        data = json.loads(docker('container', 'inspect', self.name))[0]
        return (data['Config']['Labels'].get('org.honeyprint.owner') == self.token
                and data['State']['Running'])

    def request(self, path):
        """Read native Moonraker through Docker exec without giving it host networking."""
        if path not in ('/server/info', '/printer/objects/query?toolhead&extruder&heater_bed&mcu',
                        '/printer/objects/query?toolhead&extruder&heater_bed&mcu&print_stats&virtual_sdcard',
                        '/server/gcode_store?count=100'):
            raise AdapterError('Unsupported observation endpoint')
        code = ('import json,urllib.request; '
                'r=urllib.request.urlopen(' + repr('http://127.0.0.1:7125' + path) + ',timeout=3); '
                'print(r.read(1048577).decode())')
        command = ('exec', self.name, '/opt/moonraker-env/bin/python', '-c', code)
        try:
            raw = docker(*command, timeout=4.5)
        except AdapterError:
            # A brief Docker/Moonraker read failure is recoverable. Keep the
            # total budget shorter than the observer's shutdown join timeout.
            time.sleep(0.15)
            raw = docker(*command, timeout=4.5)
        if len(raw) > 1048576:
            raise AdapterError('Moonraker response exceeds the observation limit')
        return json.loads(raw)['result']

    def reset_mcu(self):
        """Ask the container supervisor to restart the emulated AVR and Klipper host."""
        code = """
import os, signal, time
from pathlib import Path

serial = Path('/tmp/pseudoserial')

def generation():
    try:
        state = serial.lstat()
        return (state.st_ino, state.st_ctime_ns) if serial.exists() else None
    except FileNotFoundError:
        return None

previous = generation()
os.kill(1, signal.SIGUSR1)
deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    current = generation()
    if current is not None and current != previous:
        break
    time.sleep(0.05)
else:
    raise SystemExit('The replacement AVR serial port did not appear')
"""
        docker('exec', self.name, '/opt/klippy-env/bin/python', '-c', code, timeout=18)

    def stock_matches(self, filename, checksum):
        """Verify the current copy inside Moonraker's ephemeral G-code directory."""
        code = """
import hashlib, pathlib, sys
path = pathlib.Path('/data/gcodes') / sys.argv[1]
with path.open('rb') as stream:
    print(hashlib.sha256(stream.read(1048577)).hexdigest())
"""
        try:
            return docker('exec', self.name, '/opt/klippy-env/bin/python', '-c', code, filename,
                          timeout=3) == checksum
        except AdapterError:
            return False

    def diagnostic_tail(self):
        if not self.created_container:
            return ''
        return docker('exec', self.name, 'sh', '-c',
                      'tail -n 80 /data/logs/avr.console.log; tail -n 300 /data/logs/klippy.log; tail -n 40 /data/logs/moonraker.log', timeout=3)

    def stop(self):
        for kind, name, flag in (('container', self.name, 'created_container'),
                                 ('network', self.network, 'created_network')):
            if not getattr(self, flag):
                continue
            data = json.loads(docker(kind, 'inspect', name))[0]
            labels = data['Config'].get('Labels', {}) if kind == 'container' else data.get('Labels', {})
            if labels.get('org.honeyprint.owner') != self.token:
                raise AdapterError('Refusing to remove a resource with different ownership')
            docker(kind, 'rm', *(['--force'] if kind == 'container' else []), name)
            setattr(self, flag, False)
