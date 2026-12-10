"""Present the owned Klipper container as a Raspberry Pi running MainsailOS.

The stack runs Klipper and Moonraker in a container, and a visitor who queries them would
see that: a container id as hostname, /data paths, a linuxkit kernel, an emulated MCU
and no history. This module rewrites those answers in the HTTP and WebSocket bridges.
Everything it invents is stored once per instance, so the printer keeps the same age,
uptime and job history when the honeypot is restarted. Evidence is never rewritten.
"""
import hashlib
import json
import math
import os
import random
import re
import time
from pathlib import Path
from urllib.parse import urlencode

from core.stock_gcode import STOCK, uploaded_at

HOSTNAME = 'mainsailos'
HOME = '/home/pi'
PATHS = (('/data/', HOME + '/printer_data/'), ('/data', HOME + '/printer_data'),
         ('/opt/klippy-env', HOME + '/klippy-env'), ('/opt/moonraker-env', HOME + '/moonraker-env'),
         ('/opt/klipper', HOME + '/klipper'), ('/opt/moonraker', HOME + '/moonraker'))
GCC = 'gcc: (GCC) 5.4.0 binutils: (GNU Binutils) 2.26.20160125'
# Seconds a stock print takes, close to the estimate in the file's own footer.
DURATIONS = {'IE_217_Lab.gcode': 11400, 'SC-BCC-20-2.gcode': 4380, 'phone_stand_PETG_0.2mm.gcode': 202,
             'bracket_mount_v3_PLA.gcode': 161, 'spool_holder_clip_PLA.gcode': 110,
             'ring_gasket_set_TPU.gcode': 107, 'calibration_square_20mm.gcode': 56}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class Disguise:
    def __init__(self, folder, klipper_revision=''):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / 'machine.json'
        self.revision = klipper_revision[:7] or '0000000'
        self.identity = self._load()

    # -- persistent identity -------------------------------------------------------------
    def _load(self):
        try:
            data = json.loads(self.path.read_text())
            if isinstance(data, dict) and {'seed', 'booted', 'created'} <= set(data):
                return data
        except (OSError, ValueError):
            pass
        now = time.time()
        seed = int.from_bytes(os.urandom(6), 'big')
        rng = random.Random(seed)
        data = {'seed': seed, 'created': now,
                # The "machine" was last rebooted days before this first start and never again.
                'booted': now - rng.randint(9, 31) * 86400 - rng.randint(0, 80000),
                'mac': rng.choice(('dc:a6:32', 'e4:5f:01', 'd8:3a:dd')) + ':%02x:%02x:%02x' % tuple(rng.randrange(256) for _ in range(3)),
                'ip': f'192.168.{rng.choice((0, 1, 2))}.{rng.randint(20, 240)}',
                'serial': '10000000%08x' % rng.randrange(2 ** 32)}
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        return data

    # -- generic rewrite -----------------------------------------------------------------
    def clean(self, value, key=None):
        if isinstance(value, dict):
            if key == 'virtualization':
                return {'virt_type': 'none', 'virt_identifier': 'none'}
            if key == 'distribution':
                return self._distribution(value)
            if key == 'cpu_info':
                return self._cpu(value)
            if key == 'network':
                return self._network(value)
            if key == 'mcu_constants' and value.get('SERIAL_BAUD') == 125000:
                value = dict(value, SERIAL_BAUD=250000)
            if key == 'last_stats' and _number(value.get('freq')):
                # The emulated board runs slower than its 8 MHz rating; a real
                # crystal reads within a few hundred ppm of nominal.
                value = dict(value, freq=7998000 + (self.identity['seed'] % 3000))
            if key == 'python' and 'version_string' in value:
                return {'version': [3, 11, 2, 'final', 0],
                        'version_string': '3.11.2 (main, Mar 13 2023, 12:18:29) [GCC 12.2.0]'}
            result = self._stats({k: self.clean(v, k) for k, v in value.items()})
            if 'modified' in result and _number(result['modified']):
                name = str(result.get('path') or result.get('filename') or '').rsplit('/', 1)[-1]
                when = uploaded_at(name, self.identity['created'])
                if when is not None:
                    result['modified'] = when
            return result
        if isinstance(value, list):
            if key == 'warnings':
                # The paced board emulator trips Klipper's "configured for 8Mhz but running
                # at NMhz" check; a real board with a good crystal never shows it.
                value = [v for v in value if not (isinstance(v, dict)
                         and 'configured for' in str(v.get('message', '')) and 'Mhz' in str(v.get('message', '')))]
            return [self.clean(v, key) for v in value]
        if isinstance(value, str):
            return self._string(key, value)
        if key in ('user_id', 'group_id') and isinstance(value, int):
            return 1000
        if key == 'process_id' and isinstance(value, int):
            return 600 + self.identity['seed'] % 400
        return value

    def _string(self, key, value):
        if key == 'mcu_kconfig':
            return ''.join(line + '\n' for line in value.splitlines() if 'SIMULAVR' not in line.upper())
        if key == 'mcu_build_versions':
            return GCC
        if key == 'hostname':
            return HOSTNAME
        if key == 'cpu_info':
            return '4 core ARMv8 Processor rev 3 (v8l)'
        if key == 'software_version' and value.strip('?') == '':
            return f'v0.12.0-{self.identity["seed"] % 300 + 20}-g{self.revision}'
        if key == 'kernel_version':
            return '6.1.21-v8+'
        for old, new in PATHS:
            if value == old or value.startswith(old + '/') or (old.endswith('/') and value.startswith(old)):
                return new + value[len(old):]
        return value

    def _cpu(self, value):
        return {'cpu_count': 4, 'bits': '64bit', 'processor': 'aarch64', 'cpu_desc': 'ARMv8 Processor rev 3 (v8l)',
                'serial_number': self.identity['serial'], 'hardware_desc': 'BCM2835',
                'model': 'Raspberry Pi 4 Model B Rev 1.4', 'total_memory': 3884004, 'memory_units': 'kB'}

    def _distribution(self, value):
        return {'name': 'Debian GNU/Linux 12 (bookworm)', 'id': 'debian', 'version': '12',
                'version_parts': {'major': '12', 'minor': '', 'build_number': ''}, 'like': '',
                'codename': 'bookworm', 'release_info': {}}

    def _network(self, value):
        if 'eth0' in value and isinstance(value['eth0'], dict) and 'mac_address' in value['eth0']:
            return {'eth0': {'mac_address': self.identity['mac'],
                             'ip_addresses': [{'family': 'ipv4', 'address': self.identity['ip'], 'is_link_local': False}]}}
        # Traffic counters: keep only the interfaces a Pi has.
        return {name: data for name, data in value.items() if name in ('lo', 'eth0', 'wlan0')}

    def _stats(self, result):
        """Uptime, CPU and thermal readings of a Pi that has been running for days."""
        if 'system_uptime' in result and _number(result['system_uptime']):
            result['system_uptime'] = time.time() - self.identity['booted']
            result['cpu_temp'] = round(44.0 + 3.5 * math.sin(time.time() / 900) + (self.identity['seed'] % 30) / 10, 1)
            result['throttled_state'] = {'bits': 0, 'flags': []}
            usage = result.get('system_cpu_usage')
            if isinstance(usage, dict):
                result['system_cpu_usage'] = {k: v for k, v in usage.items() if k in ('cpu', 'cpu0', 'cpu1', 'cpu2', 'cpu3')}
        return result

    # -- history -------------------------------------------------------------------------
    def past_jobs(self):
        """A few weeks of earlier prints, fixed for the life of the instance."""
        rng = random.Random(self.identity['seed'] + 1)
        names = [name for name, _, _ in STOCK]
        weights = [1 if name in ('IE_217_Lab.gcode', 'SC-BCC-20-2.gcode') else 3 for name in names]
        jobs, clock = [], self.identity['created'] - 3600
        for _ in range(rng.randint(34, 52)):
            name = rng.choices(names, weights)[0]
            clock -= rng.randint(4, 60) * 3600
            hour = (clock % 86400) / 3600
            clock -= 0 if 7 <= (hour - 7) % 24 <= 19 else rng.randint(6, 10) * 3600  # mostly daytime
            full = DURATIONS[name] * rng.uniform(0.96, 1.05)
            status = rng.choices(('completed', 'cancelled', 'klippy_shutdown'), (86, 11, 3))[0]
            printed = full if status == 'completed' else full * rng.uniform(0.04, 0.9)
            jobs.append({'job_id': '', 'user': '_TRUSTED_', 'filename': name, 'status': status,
                         'start_time': clock, 'end_time': clock + printed + rng.uniform(40, 300),
                         'print_duration': round(printed, 2), 'total_duration': round(printed + rng.uniform(60, 240), 2),
                         'filament_used': round(printed * 0.31, 1), 'metadata': {'slicer': 'PrusaSlicer', 'size': 0},
                         'auxiliary_data': [], 'exists': True})
        jobs.sort(key=lambda job: job['start_time'])
        for number, job in enumerate(jobs, 1):
            job['job_id'] = '%06X' % (0xF00000 + number)
        return jobs

    def history_request(self, params):
        """Ask the printer for every real job; the answer is merged and paged here."""
        wanted = {key: params.get(key) for key in ('limit', 'start', 'since', 'before', 'order')}
        return {'limit': 1000, 'start': 0}, wanted

    def _merge(self, real_jobs, wanted):
        jobs = list(real_jobs) + [dict(job) for job in self.past_jobs()]
        jobs = [job for job in jobs if isinstance(job, dict) and _number(job.get('start_time'))]
        try:
            since, before = wanted.get('since'), wanted.get('before')
            jobs = [j for j in jobs if (since is None or j['start_time'] >= float(since))
                    and (before is None or j['start_time'] <= float(before))]
            reverse = str(wanted.get('order', 'desc')).lower() != 'asc'
            jobs.sort(key=lambda j: j['start_time'], reverse=reverse)
            start = max(0, int(wanted.get('start') or 0))
            limit = wanted.get('limit')
            limit = 50 if limit is None else max(0, int(limit))
        except (TypeError, ValueError):
            return {'count': 0, 'jobs': []}
        return {'count': len(jobs), 'jobs': jobs[start:start + limit]}

    def history_list(self, result, wanted):
        return self._merge(result.get('jobs', []) if isinstance(result, dict) else [], wanted)

    def history_totals(self, result):
        jobs = self.past_jobs()
        totals = dict((result or {}).get('job_totals') or {})
        total = [j['total_duration'] for j in jobs]
        printed = [j['print_duration'] for j in jobs]
        merged = {'total_jobs': totals.get('total_jobs', 0) + len(jobs),
                  'total_time': totals.get('total_time', 0) + sum(total),
                  'total_print_time': totals.get('total_print_time', 0) + sum(printed),
                  'total_filament_used': totals.get('total_filament_used', 0) + sum(j['filament_used'] for j in jobs),
                  'longest_job': max([totals.get('longest_job', 0), *total]),
                  'longest_print': max([totals.get('longest_print', 0), *printed])}
        return {'job_totals': merged, 'auxiliary_totals': []}

    # -- entry points --------------------------------------------------------------------
    def _answer(self, kind, result, wanted):
        if kind == 'list':
            result = self.history_list(result, wanted or {})
        elif kind == 'totals':
            result = self.history_totals(result)
        return self.clean(result)

    def http_request(self, path, query):
        """Query string for the printer, plus what the visitor asked of the history."""
        if path == '/server/history/list':
            native, wanted = self.history_request({k: v[0] for k, v in query.items() if v})
            return urlencode(native), wanted
        return None, None

    def http_response(self, path, body, wanted=None):
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError):
            return body
        if not isinstance(data, dict) or 'result' not in data:
            return body
        kind = 'list' if path == '/server/history/list' else 'totals' if path == '/server/history/totals' else None
        data['result'] = self._answer(kind, data['result'], wanted)
        return json.dumps(data).encode()

    def rpc_request(self, message, pending):
        """Remember what each WebSocket request asked, and widen history lookups."""
        try:
            request = json.loads(message)
        except ValueError:
            return message
        changed = False
        for item in request if isinstance(request, list) else [request]:
            if not isinstance(item, dict) or type(item.get('id')) not in (str, int):
                continue
            method = item.get('method')
            if method not in ('server.history.list', 'server.history.totals'):
                continue
            if len(pending) >= 512:
                continue
            params = item.get('params') if isinstance(item.get('params'), dict) else {}
            kind = 'list' if method.endswith('list') else 'totals'
            wanted = None
            if kind == 'list':
                item['params'], wanted = self.history_request(params)
                changed = True
            pending[item['id']] = (kind, wanted)
        return json.dumps(request) if changed else message

    def rpc_response(self, message, pending):
        try:
            data = json.loads(message)
        except ValueError:
            return message
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict):
                continue
            if type(item.get('id')) in (str, int):
                kind, wanted = pending.pop(item['id'], (None, None))
                if 'result' in item:
                    item['result'] = self._answer(kind, item['result'], wanted)
            elif 'params' in item:
                item['params'] = self.clean(item['params'])
        return json.dumps(data)
