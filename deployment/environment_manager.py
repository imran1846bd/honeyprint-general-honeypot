"""Prepare and own an isolated, loopback-only OctoPrint runtime directory.

No package installation is performed. Only the installed pinned interpreter is
used. Existing directories require a matching HoneyPrint ownership marker; an
exclusive lock prevents two framework processes from sharing an instance root.
"""

import fcntl
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
import shutil
import signal
import subprocess

import yaml

from core.profile_loader import load_profile, octoprint_profile
from recipes.octoprint import OCTOPRINT_VERSION
from deployment.source_camera import SourceCamera
from services import decoy_accounts


RETIRED_EXAMPLES = {
    'uploads/honeyprint-progress-layers.gcode': '747f7bf0db53a2e0dd2b068e61806c7c0b3d3a002c65813e5d59b054c637d5ae',
    'uploads/honeyprint-progress-rings.gcode': 'b6da9f6f2c53d7a1a599938512dee7ac2a1250e3a7262f7a7c0709e1f8922335',
    'uploads/honeyprint-progress-square.gcode': '73369aecc8cd37b774994362953450dfcc2cd0560a75c466e63d77b296d28733',
    'uploads/klipper_print_demo.gcode': '7c9fb1c576c69070581003789aa987b33fb9fad47b7a140f0e3c9318958fbc15',
    'printerProfiles/virtual_lab.profile': '7f074a8ce93f640f891bea78f025049e0ed9980708bc026bec259e7d91969674',
}


class EnvironmentError(RuntimeError):
    """Runtime verification, preparation or owned process control failed."""


_BOOTSTRAP = '''
import json, sys
from octoprint.settings import settings
from octoprint.access.groups import FilebasedGroupManager
from octoprint.access.users import FilebasedUserManager
args = json.load(sys.stdin)
s = settings(init=True, basedir=args['root'])
g = FilebasedGroupManager()
u = FilebasedUserManager(g, settings=s)
user = u.find_user(userid=args['username'])
password_set = user is None
if password_set:
    u.add_user(args['username'], args['password'], groups=[g.admin_group], active=True)
    user = u.find_user(userid=args['username'])
elif args['rotate_default'] and u.check_password(args['username'], 'admin'):
    u.change_user_password(args['username'], args['password'])
    password_set = True
from octoprint.access import READONLY_GROUP
for name in args['visitors']:
    visitor = u.find_user(userid=name)
    if visitor is None and args['allow_visitors']:
        group = g.find_group(READONLY_GROUP)
        if group is None:
            raise RuntimeError('Missing read-only group')
        u.add_user(name, name, groups=[group], active=True)
        u.change_user_setting(name, 'honeyprint_visitor', True)
    elif visitor is not None and visitor.get_setting('honeyprint_visitor') is True:
        u.change_user_activation(name, args['allow_visitors'])
# Extra decoy logins (configs/decoy_users.txt): read-only web users, like the visitors.
# Missing ones are added and changed passwords fixed, then users.yaml is written once.
# Decoy passwords protect nothing, so a light PBKDF2 hash (which OctoPrint verifies)
# keeps hundreds of accounts to a second or two even on a small EC2 instance.
# Any problem here is reported and skipped: the decoy users must never block startup.
try:
    from octoprint.access.users import User
    from passlib.hash import pbkdf2_sha256
    fast_hash = pbkdf2_sha256.using(rounds=1000)
    readonly = g.find_group(READONLY_GROUP)
    if readonly is None:
        raise RuntimeError('Missing read-only group')
    for extra_name, extra_password in args.get('extra_users', {}).items():
        if extra_name == args['username'] or not extra_name or extra_name != extra_name.strip():
            continue
        existing = u.find_user(userid=extra_name)
        if existing is not None and existing.check_password(extra_password):
            continue
        u._users[extra_name] = User(extra_name, fast_hash.hash(extra_password), True, [], [readonly],
                                    apikey=existing._apikey if existing is not None else None)
        u._dirty = True
    u._save()
except Exception as exc:
    print(f'Decoy users skipped: {exc!r}', file=sys.stderr)
print(json.dumps({'api_key': user.as_dict().get('apikey') or u.generate_api_key(args['username']),
                  'password_set': password_set}))
'''


class OctoPrintEnvironment:
    def __init__(self, root: Path, python: Path, instance_id: str):
        self.root = Path(root).absolute()
        self.python = Path(python).absolute()
        self.instance_id = instance_id
        self.process = None
        self.camera = None
        self._lock_file = None
        self._log_file = None

    def verify_runtime(self):
        try:
            result = subprocess.run(
                [str(self.python), '-c', "import importlib.metadata; from packaging.version import Version; print(Version(importlib.metadata.version('OctoPrint')) == Version(" + repr(OCTOPRINT_VERSION) + "))"],
                check=True, capture_output=True, text=True, timeout=15,
            )
            if result.stdout.strip() != 'True':
                raise EnvironmentError('Installed OctoPrint version does not match the recipe')
        except (OSError, subprocess.SubprocessError):
            raise EnvironmentError('Pinned OctoPrint interpreter is unavailable') from None

    def _private_json(self, path, data):
        with open(path, 'w', encoding='utf-8') as stream:
            os.chmod(path, 0o600)
            json.dump(data, stream)

    def retire_examples(self, profile_id):
        """Move unchanged built-in examples out of OctoPrint's file and profile folders."""
        for relative, digest in RETIRED_EXAMPLES.items():
            current = self.root / relative
            if (current.stem == profile_id or current.is_symlink() or not current.is_file()
                    or current.stat().st_size > 16_384
                    or hashlib.sha256(current.read_bytes()).hexdigest() != digest):
                continue
            archive = self.root / 'retired-examples' / relative
            archive.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not archive.exists():
                current.rename(archive)
            elif archive.is_file() and hashlib.sha256(archive.read_bytes()).hexdigest() == digest:
                current.unlink()

    def prepare(self, config, *, audit_port: int, audit_token: str, common_settings=None) -> dict:
        from core.runtime_settings import resolve_settings
        common=resolve_settings(common_settings)
        self.verify_runtime()
        profile = load_profile(config['printer_profile'])
        marker = {'instance_id': self.instance_id, 'platform': 'octoprint'}
        fresh = False
        try:
            if self.root.is_symlink():
                raise EnvironmentError('Instance directory must not be a symlink')
            if self.root.exists():
                if json.loads((self.root / 'ownership.json').read_text()) != marker:
                    raise EnvironmentError('Existing instance directory is not owned by this framework')
            else:
                self.root.mkdir(parents=True, mode=0o700)
                fresh = True
                self._private_json(self.root / 'ownership.json', marker)
            if self._lock_file is None:
                self._lock_file = open(self.root / 'instance.lock', 'a')
                try:
                    fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    self._lock_file.close()
                    self._lock_file = None
                    raise EnvironmentError('Instance directory is already in use') from None
            credentials_path = self.root / 'credentials.json'
            ec2_account = os.environ.get('_HONEYPRINT_OCTOPRINT_RANDOM_BOOTSTRAP') == '1'
            private_demo = ec2_account and Path('/etc/honeyprint-octoprint/private-demo-admin').is_file()
            rotate_default = ec2_account and not private_demo
            password = secrets.token_urlsafe(24) if rotate_default else 'admin'
            credentials = {'username': 'admin'}
            flags = config.get('instrumentation', {})
            settings = {
                # seenWizards: a printer in use has dismissed the setup wizards long ago.
                'server': {'firstRun': False, 'onlineCheck': {'enabled': False},
                           'pluginBlocklist': {'enabled': False}, 'commands': {},
                           'seenWizards': {'file_check': 1, 'corewizard': 4, 'achievements': 1}},
                'plugins': {
                    # honeypot_audit: a research collector bundled in the pinned source; HoneyPrint
                    # records through job_history, and the name must not reach the plugin list.
                    '_disabled': ['discovery', 'softwareupdate', 'honeypot_audit'],
                    'tracking': {'enabled': False},
                    'virtual_printer': {'enabled': True, 'hasBed': profile['heated_bed'],
                                        'numExtruders': 1, 'simulated_errors': []},
                    'job_history': {'port': audit_port, 'token': audit_token,
                                        'instance_id': self.instance_id,
                                        'http': flags.get('http', True),
                                        'gcode': flags.get('gcode', True),
                                        'state': flags.get('state', True)},
                    'discovery': {'publicHost': '127.0.0.1', 'upnp': {'enabled': False}},
                },
                'serial': {'port': 'VIRTUAL', 'autoconnect': False,
                           'blacklistedPorts': ['/dev/*', 'COM*']},
                'printerProfiles': {'default': profile['id']},
            }
            from deployment.octoprint_settings import resolve_octoprint_settings
            specific = resolve_octoprint_settings(config.get('octoprint_settings', {}))
            settings['plugins']['virtual_printer'].update(specific['virtual_printer'])
            # The default boot banner says "Marlin: Virtual Marlin!"; send what a Marlin 2.1 board prints.
            settings['plugins']['virtual_printer']['resetLines'] = [
                'start', 'Marlin 2.1.2', 'echo: Last Updated: 2023-03-21 | Author: (Creality, Ender-3 V2)',
                'echo:Compiled: Mar 21 2023', 'echo: Free Memory: 23143  PlannerBufferBytes: 1792',
                'echo:SD card ok']
            # The virtual printer must stay enabled, but a normal install shows no settings tab for it.
            settings['appearance']={**specific['appearance'], 'name':profile['name'],
                                    'components': {'disabled': {'settings': ['plugin_virtual_printer']}}}
            # Keep an explicit non-default common limit authoritative for callers.
            native_upload_limit = specific.get('uploads', {}).get('maxSize', common['upload_max_bytes'])
            if common['upload_max_bytes'] != 1048576:
                native_upload_limit = common['upload_max_bytes']
            settings['server'].update(maxSize=common['request_max_bytes'],
                                      uploads={'maxSize': native_upload_limit})
            settings['temperature']={'profiles':[{'name':'PLA','extruder':common['preheat_hotend_c'],
                'bed':common['preheat_bed_c'] if profile['heated_bed'] else 0}]}
            source_dir = os.environ.get('_HONEYPRINT_OCTOPRINT_SOURCE_DIR')
            camera_port = os.environ.get('_HONEYPRINT_OCTOPRINT_CAMERA_PORT')
            camera_source=common['camera_source']
            if common['camera_enabled']:
                if camera_source.startswith(('http://','https://')):
                    settings['plugins']['classicwebcam']={'stream':camera_source,'snapshot':None,'_config_version':1}
                elif source_dir and (Path(source_dir) / 'tools/simulated_webcam.py').is_file():
                    self.camera = SourceCamera(
                        self.root, self.python, source_dir,
                        video=None if camera_source == 'auto' else camera_source,
                        port=int(camera_port) if camera_port else None,
                    )
                    webcam = dict(self.camera.settings(), _config_version=1)
                    if camera_port:
                        webcam['stream'] = '/webcam/stream'
                    settings['plugins']['classicwebcam'] = webcam
                    if ffmpeg := shutil.which('ffmpeg'):
                        settings['webcam'] = {'ffmpeg': ffmpeg}
                elif camera_source!='auto' or camera_port:
                    raise ValueError('Video camera source requires the selected OctoPrint source camera helper')
            else:
                settings['plugins']['_disabled'].append('classicwebcam')
            for folder in ('plugins', 'printerProfiles', 'uploads'):
                (self.root / folder).mkdir(exist_ok=True)
            self.retire_examples(profile['id'])
            # The File Check plugin's last full check: weeks ago, not "unknown".
            check_info = self.root / 'data' / 'file_check' / 'last_check_info.json'
            if not check_info.exists():
                check_info.parent.mkdir(parents=True, exist_ok=True)
                check_info.write_text(json.dumps({'version': 1, 'timestamp': int(time.time()) - 23 * 86400}))
            # Offer the same printable G-code files as Klipper. Only missing files are added;
            # nothing already in uploads (including files visitors sent) is overwritten.
            from core.stock_gcode import LONG_JOB_MIN_HEIGHT, marlin_stock, stock_files, uploaded_at
            volume = profile['volume']
            long_jobs = min(volume['width'], volume['depth']) >= 210 and volume['height'] >= LONG_JOB_MIN_HEIGHT
            for example in stock_files(octoprint=long_jobs):
                target = self.root / 'uploads' / example.name
                if example.is_file() and not target.exists():
                    target.write_bytes(marlin_stock(example))
                    when = uploaded_at(example.name, time.time())
                    os.utime(target, (when, when))
            config_path = self.root / 'config.yaml'
            config_path.write_text(yaml.safe_dump(settings), encoding='utf-8')
            os.chmod(config_path, 0o600)
            (self.root / 'printerProfiles' / (profile['id'] + '.profile')).write_text(
                yaml.safe_dump(octoprint_profile(profile)), encoding='utf-8',
            )
            # Earlier releases installed the monitor under a name that identified the honeypot.
            for legacy in ('plugins/honeyprint_audit.py', 'plugins/static/js/ui_capture.js'):
                (self.root / legacy).unlink(missing_ok=True)
            source = Path(__file__).resolve().parents[1] / 'adapters/octoprint/audit_plugin.py'
            shutil.copyfile(source, self.root / 'plugins/job_history.py')
            assets = self.root / 'plugins/static/js'
            assets.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source.with_name('controls.js'), assets / 'controls.js')
            shutil.copyfile(source.parents[2] / 'telemetry/ui_capture.js', assets / 'history.js')
            result = subprocess.run([str(self.python), '-c', _BOOTSTRAP],
                                    input=json.dumps({'root': str(self.root), 'username': credentials['username'],
                                                      'visitors': decoy_accounts.VISITORS if ec2_account else [],
                                                      'allow_visitors': ec2_account and decoy_accounts.enabled('octoprint'),
                                                      'password': password, 'rotate_default': rotate_default,
                                                      'extra_users': decoy_accounts.extra_accounts()}),
                                    text=True, capture_output=True, check=True, timeout=600)
            account = json.loads(result.stdout.strip().splitlines()[-1])
            credentials['api_key'] = account['api_key']
            if account['password_set'] or not ec2_account:
                credentials['password'] = password
            elif credentials_path.is_file():
                previous = json.loads(credentials_path.read_text(encoding='utf-8')).get('password')
                if isinstance(previous, str) and previous != 'admin':
                    credentials['password'] = previous
            self._private_json(credentials_path, credentials)
            return credentials
        except Exception:
            self.cleanup()
            if fresh:
                shutil.rmtree(self.root)
            raise EnvironmentError('Owned OctoPrint environment preparation failed') from None

    def launch(self, port: int):
        if self._lock_file is None or self.process is not None:
            raise EnvironmentError('Environment must be prepared before launch')
        self._log_file = open(self.root / 'server-console.log', 'ab')
        os.chmod(self.root / 'server-console.log', 0o600)
        try:
            if self.camera is not None:
                self.camera.start()
            self.process = subprocess.Popen(
                [str(self.python), '-m', 'octoprint', '--basedir', str(self.root),
                 'serve', '--host', '127.0.0.1', '--port', str(port)],
                stdin=subprocess.DEVNULL, stdout=self._log_file, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception:
            self.cleanup()
            raise EnvironmentError('Owned OctoPrint launch failed') from None
        return self.process

    def cleanup(self):
        """Terminate only the process group launched and retained by this object."""
        if self.process is not None and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
            except ProcessLookupError:
                self.process.wait(timeout=5)
        self.process = None
        if self.camera is not None:
            self.camera.stop()
            self.camera = None
        if self._log_file:
            self._log_file.close()
            self._log_file = None
        if self._lock_file:
            self._lock_file.close()
            self._lock_file = None
