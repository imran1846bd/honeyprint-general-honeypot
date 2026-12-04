"""Shared configuration and atomic on-volume state for the OctoPrint deployment."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

UTC = timezone.utc
CONFIG = Path('/etc/honeyprint-octoprint/config.json')
MOUNT = Path('/data/honeyprint')
ROOT = MOUNT / 'octoprint'
DIRECTORIES = ('state', 'active', 'segments', 'pcap', 'archives', 'interaction_logs',
               'collector_logs', 'analysis', 'upload_state')
DECOY_PORTS = {'ssh': 22, 'mqtt': 1883, 'telnet': 23}
DECOY_LISTEN_PORTS = {**DECOY_PORTS, 'ssh': 2223, 'telnet': 2323}
ADMIN_PORTS = (8090, 2222)
INTERFACE = r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}'
IDENTIFIER = r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}'


def now():
    return datetime.now(UTC)


def timestamp():
    return now().isoformat(timespec='seconds')


def run(*command, timeout=30, **kwargs):
    return subprocess.run(command, check=True, text=True, timeout=timeout, **kwargs)


def output(*command, timeout=30):
    return run(*command, timeout=timeout, stdout=subprocess.PIPE).stdout.strip()


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path, value, *, mode=0o640):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.write-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            stream.write((json.dumps(value, sort_keys=True, indent=2) + '\n').encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            sync_dir(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def lock(path, *, wait=True):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def require_mount(mount=MOUNT):
    if not os.path.ismount(mount) or mount.is_symlink():
        raise RuntimeError(f'Expected the evidence filesystem mounted at {mount}')
    return mount


def validate(cfg):
    def check(record, fields):
        if not isinstance(record, dict) or record.keys() != set(fields):
            raise ValueError(f'Expected configuration keys {", ".join(fields)}')
    def integer(value, low, high):
        return type(value) is int and low <= value <= high
    def string(value, pattern):
        return isinstance(value, str) and re.fullmatch(pattern, value)
    def ports(values):
        return (isinstance(values, list) and len(values) <= 32
                and all(integer(v, 1, 65535) for v in values)
                and len(set(values)) == len(values))

    check(cfg, ('deployment_id', 'capture', 'storage', 'decoys', 's3'))
    if cfg['deployment_id'] != '' and not string(cfg['deployment_id'], IDENTIFIER):
        raise ValueError('Invalid deployment_id')
    capture = cfg['capture']
    check(capture, ('interface', 'mode', 'snaplen', 'buffer_kib', 'monitored_ports',
                    'excluded_ports', 'excluded_cidrs'))
    if not string(capture['interface'], INTERFACE) or capture['interface'] in ('lo', 'any'):
        raise ValueError('Invalid external capture interface')
    if capture['mode'] not in ('service_ports', 'broad') or not (
            integer(capture['snaplen'], 0, 262144) and integer(capture['buffer_kib'], 256, 65536)):
        raise ValueError('Invalid capture mode, snaplen or buffer')
    monitored, excluded = capture['monitored_ports'], capture['excluded_ports']
    if (not ports(monitored) or not ports(excluded) or 8080 not in monitored
            or 8080 in excluded or set(monitored) & (set(excluded) | set(ADMIN_PORTS))):
        raise ValueError('Capture must include 8080 and exclude dashboard and administrative ports')
    cidrs = capture['excluded_cidrs']
    if not isinstance(cidrs, list) or len(cidrs) > 32:
        raise ValueError('Expected up to 32 infrastructure CIDRs')
    for cidr in cidrs:
        if not isinstance(cidr, str) or ipaddress.ip_network(cidr).prefixlen == 0:
            raise ValueError('Invalid excluded infrastructure CIDR')
    storage = cfg['storage']
    check(storage, ('warning_percent', 'elevated_warning_percent', 'critical_percent', 'retention_days'))
    levels = [storage[key] for key in ('warning_percent', 'elevated_warning_percent', 'critical_percent')]
    if any(not integer(v, 1, 96) for v in levels) or sorted(set(levels)) != levels:
        raise ValueError('Storage thresholds must ascend and leave at least 4% reserve')
    if not integer(storage['retention_days'], 0, 3650) or 0 < storage['retention_days'] < 14:
        raise ValueError('Retention must be disabled (0) or at least 14 days')
    decoys = cfg['decoys']
    check(decoys, DECOY_PORTS)
    if any(type(value) is not bool for value in decoys.values()):
        raise ValueError('Decoy settings must be booleans')
    if any(decoys[name] and port not in monitored for name, port in DECOY_PORTS.items()):
        raise ValueError('Enabled decoy ports must be monitored')
    s3 = cfg['s3']
    check(s3, ('bucket', 'region', 'prefix', 'encryption', 'kms_key_id', 'retry_seconds'))
    if (s3['bucket'] != '' and (not string(s3['bucket'], r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]')
                              or '..' in s3['bucket'] or re.fullmatch(r'[\d.]+', s3['bucket']))):
        raise ValueError('Invalid general purpose S3 bucket name')
    if not string(s3['region'], r'[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+'):
        raise ValueError('Invalid AWS region')
    prefix = s3['prefix']
    if not string(prefix, r'[a-zA-Z0-9_/-]{1,128}') or any(not part for part in prefix.split('/')):
        raise ValueError('Use a nonempty S3 prefix without leading, trailing or repeated slashes')
    if (s3['encryption'] not in ('AES256', 'aws:kms')
            or not isinstance(s3['kms_key_id'], str)
            or (s3['encryption'] == 'aws:kms' and not string(s3['kms_key_id'], r'arn:(?:aws|aws-cn|aws-us-gov):kms:[a-z0-9-]+:[0-9]{12}:key/[A-Za-z0-9-]{1,80}'))
            or (s3['encryption'] == 'AES256' and s3['kms_key_id'])):
        raise ValueError('Invalid S3 encryption settings')
    if not integer(s3['retry_seconds'], 60, 3600) or (storage['retention_days'] and not s3['bucket']):
        raise ValueError('Retention requires S3 and retry_seconds must be 60..3600')
    return cfg


def config(path=CONFIG):
    cfg = json.loads(path.read_text())
    decoys = cfg.get('decoys') if isinstance(cfg, dict) else None
    if isinstance(decoys, dict):
        decoys.setdefault('telnet', False)
        capture = cfg.get('capture')
        ports = capture.get('monitored_ports') if isinstance(capture, dict) else None
        if isinstance(ports, list) and all(type(port) is int for port in ports):
            legacy = {DECOY_LISTEN_PORTS[name]: DECOY_PORTS[name] for name in ('ssh', 'telnet')}
            capture['monitored_ports'] = list(dict.fromkeys(
                legacy.get(port, port) for port in ports
                if decoys.get('ssh') is True or port not in (22, 2223)))
            excluded = capture.get('excluded_ports')
            if decoys.get('ssh') is True and isinstance(excluded, list):
                capture['excluded_ports'] = [port for port in excluded if port != 22]
    return validate(cfg)


def capture_filter(capture):
    excluded = sorted(set(capture['excluded_ports']) | set(ADMIN_PORTS))
    if 22 not in capture['monitored_ports']:
        excluded = sorted({22, *excluded})

    exclusions = [f'port {port}' for port in excluded]
    infrastructure = {'169.254.169.254/32', 'fd00:ec2::254/128', *capture['excluded_cidrs']}
    exclusions.extend(('ip6' if ':' in net else 'ip') + f' net {ipaddress.ip_network(net)}'
                      for net in sorted(infrastructure))
    if capture['mode'] == 'service_ports':
        scope = ' or '.join(f'tcp port {port}' for port in sorted(capture['monitored_ports']))
    else:
        scope = 'ip or ip6'
    return f"({scope}) and not ({' or '.join(exclusions)})"


def external_interface(override):
    if override != 'auto':
        interface = override
    else:
        routes = json.loads(output('ip', '-j', '-4', 'route', 'show', 'default'))
        if not routes:
            routes = json.loads(output('ip', '-j', '-6', 'route', 'show', 'default'))
        choices = sorted((r.get('metric', 0), r['dev']) for r in routes if r.get('dev'))
        if not choices or len({name for metric, name in choices if metric == choices[0][0]}) > 1:
            raise RuntimeError('Could not identify one default interface. Configure capture.interface.')
        interface = choices[0][1]
    if interface in ('lo', 'any') or not re.fullmatch(INTERFACE, interface):
        raise RuntimeError('Invalid external interface')
    link, = json.loads(output('ip', '-j', 'link', 'show', 'dev', interface))
    if 'UP' not in link['flags'] or 'LOOPBACK' in link['flags']:
        raise RuntimeError(f'Capture interface {interface} is down or loopback')
    return interface


def initialize(root, cfg, *, instance_id=None, today=None):
    today = today or now().date()
    path = root / 'deployment.json'
    if existing := read_json(path):
        if cfg['deployment_id'] and cfg['deployment_id'] != existing['deployment_id']:
            raise ValueError('Configured deployment_id differs from the stored identity')
        return existing
    identity = {'platform': 'octoprint', 'deployment_id': cfg['deployment_id'] or uuid.uuid4().hex,
                'start_date': today.isoformat(), 'instance_id': instance_id, 'timezone': 'UTC'}
    atomic_json(path, identity)
    return identity


def week_for(date, start):
    days = (date - start).days
    if days < 0:
        raise ValueError('Date precedes deployment start')
    return days // 7 + 1


def week_dates(week, start):
    first = start + timedelta(days=(week - 1) * 7)
    return [first + timedelta(days=offset) for offset in range(7)]
