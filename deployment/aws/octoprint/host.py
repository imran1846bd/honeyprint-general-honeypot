"""Validate and prepare an EC2 evidence volume, and validate an installed deployment."""
import json
import ipaddress
import grp
import os
from pathlib import Path
import platform
import pwd
import re
import subprocess
import tempfile
from urllib.request import build_opener, ProxyHandler, Request

from deployment.aws.octoprint.common import (CONFIG, DECOY_LISTEN_PORTS, DECOY_PORTS, MOUNT, ROOT, atomic_json, capture_filter, config,
    external_interface, initialize, lock, output, read_json, require_mount, run, validate)


def metadata(path):
    opener = build_opener(ProxyHandler({}))
    endpoint = 'http://169.254.169.254'
    token = opener.open(Request(endpoint + '/latest/api/token', method='PUT',
                        headers={'X-aws-ec2-metadata-token-ttl-seconds': '60'}), timeout=2).read().decode()
    headers = {'X-aws-ec2-metadata-token': token}
    with opener.open(Request(endpoint + '/latest/' + path, headers=headers), timeout=2) as response:
        return response.read(65536)


def instance_metadata():
    return json.loads(metadata('dynamic/instance-identity/document'))


def prepare_https(directory=Path('/etc/honeyprint-octoprint/tls'), *, public_ip=None):
    if directory.is_symlink():
        raise RuntimeError('TLS directory must not be a symlink')
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    group = grp.getgrnam('hp-https').gr_gid
    os.chown(directory, 0, group)
    os.chmod(directory, 0o750)
    cert, key = directory / 'server.crt', directory / 'server.key'
    if cert.is_symlink() or key.is_symlink() or cert.exists() != key.exists():
        raise RuntimeError('Install both TLS files as regular files before running bootstrap')
    if not cert.exists():
        address = ipaddress.IPv4Address(public_ip or metadata('meta-data/public-ipv4').decode().strip())
        with tempfile.TemporaryDirectory(dir=directory, prefix='.new-') as temp:
            pending_cert, pending_key = Path(temp) / 'cert.pem', Path(temp) / 'key.pem'
            run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '365',
                '-subj', f'/CN={address}', '-addext', f'subjectAltName=IP:{address},IP:127.0.0.1',
                '-keyout', str(pending_key), '-out', str(pending_cert), timeout=30,
                stderr=subprocess.DEVNULL)
            for pending, target, mode in ((pending_key, key, 0o640), (pending_cert, cert, 0o644)):
                os.chown(pending, 0, group)
                os.chmod(pending, mode)
                os.link(pending, target)
        print('Created a self-signed HTTPS certificate for the EC2 public IP.')
    for path, mode in ((cert, 0o644), (key, 0o640)):
        if not path.is_file():
            raise RuntimeError('Expected regular HTTPS certificate and key files')
        os.chown(path, 0, group)
        os.chmod(path, mode)
    run('openssl', 'x509', '-in', str(cert), '-checkend', '0', '-noout', stdout=subprocess.DEVNULL)
    if output('openssl', 'x509', '-in', str(cert), '-pubkey', '-noout') != output(
            'openssl', 'pkey', '-in', str(key), '-pubout'):
        raise RuntimeError('HTTPS certificate does not match its private key')


def lsblk(path):
    fields = 'NAME,PATH,TYPE,PKNAME,MOUNTPOINTS,FSTYPE,UUID,MODEL,SERIAL'
    result = json.loads(output('lsblk', '-Jp', '-o', fields, str(path)))
    entry, = result['blockdevices']
    return entry


def device_info(device):
    device = Path(device).resolve(strict=True)
    if not str(device).startswith('/dev/') or not device.is_block_device():
        raise RuntimeError('Select a block device under /dev')
    entry = lsblk(device)
    if entry['type'] not in ('disk', 'part') or entry.get('children'):
        raise RuntimeError('Select one unpartitioned EBS disk or a single EBS partition')
    disk = lsblk(entry['pkname']) if entry.get('pkname') else entry
    while disk.get('pkname'):
        disk = lsblk(disk['pkname'])
    root_source = output('findmnt', '-nro', 'SOURCE', '/').split('[', 1)[0]
    root_disks = output('lsblk', '-snpo', 'PATH', root_source).splitlines()
    if any(Path(path.strip()).resolve() == Path(disk['path']).resolve() for path in root_disks):
        raise RuntimeError('The evidence device is on a root filesystem disk')
    if 'Amazon Elastic Block Store' not in (disk.get('model') or '') or not re.fullmatch(
            r'vol-?[0-9a-f]+', (disk.get('serial') or '').strip()):
        raise RuntimeError('The evidence disk must be an EBS volume with a Nitro EBS serial')
    return device, entry, disk


def mounted_volume():
    require_mount()
    source = output('findmnt', '-nro', 'SOURCE', '--mountpoint', str(MOUNT))
    device, entry, disk = device_info(source)
    options = set(output('findmnt', '-nro', 'OPTIONS', '--mountpoint', str(MOUNT)).split(','))
    if entry['fstype'] != 'ext4' or not entry['uuid'] or not {'rw', 'nosuid', 'nodev', 'noexec'} <= options:
        raise RuntimeError('Expected an ext4 EBS volume mounted rw,nosuid,nodev,noexec')
    return device, entry, disk


def storage(device, *, format_blank=False):
    device, entry, disk = device_info(device)
    if any(point not in (None, str(MOUNT)) for point in (entry['mountpoints'] or [])):
        raise RuntimeError('Device is mounted elsewhere')
    if MOUNT.is_symlink():
        raise RuntimeError('Evidence mount must not be a symlink')
    if os.path.ismount(MOUNT):
        actual, _, _ = mounted_volume()
        if actual != device:
            raise RuntimeError('Evidence mount is already backed by a different device')
    elif MOUNT.exists() and any(MOUNT.iterdir()):
        raise RuntimeError('Evidence mount directory is nonempty; move the root-disk files first')
    if entry['fstype'] != 'ext4':
        if entry['fstype'] or output('wipefs', '--noheadings', str(device)):
            raise RuntimeError('Existing filesystem or partition signatures detected; preserve the disk')
        if not format_blank:
            raise RuntimeError('Blank EBS device found. Rerun with --format-blank to authorize ext4 formatting.')
        print(f"Formatting verified blank {device}, EBS serial {disk['serial']}", flush=True)
        run('mkfs.ext4', '-m', '1', str(device), timeout=180)
        run('udevadm', 'settle')
    volume_uuid = output('blkid', '-s', 'UUID', '-o', 'value', str(device))
    if not re.fullmatch(r'[0-9a-f-]{36}', volume_uuid):
        raise RuntimeError('Could not verify the ext4 UUID')
    record = f'UUID={volume_uuid} {MOUNT} ext4 defaults,nosuid,nodev,noexec,nofail 0 2'
    fstab = Path('/etc/fstab')
    with lock(Path('/run/lock/honeyprint-fstab.lock')):
        old = fstab.read_text()
        matches = [line.split() for line in old.splitlines()
                   if not line.lstrip().startswith('#') and len(line.split()) >= 2
                   and line.split()[1] == str(MOUNT)]
        if matches and (len(matches) > 1 or matches[0][0] != f'UUID={volume_uuid}'
                        or matches[0][2] != 'ext4' or not {'nosuid', 'nodev', 'noexec'} <= set(matches[0][3].split(','))):
            raise RuntimeError('Conflicting evidence fstab entry; review it before proceeding')
        if not matches:
            fd, temporary = tempfile.mkstemp(dir='/etc', prefix='.honeyprint-fstab-')
            try:
                with os.fdopen(fd, 'w') as stream:
                    os.fchmod(stream.fileno(), fstab.stat().st_mode & 0o777)
                    stream.write(old.rstrip('\n') + '\n' + record + '\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, fstab)
            finally:
                Path(temporary).unlink(missing_ok=True)
    MOUNT.mkdir(mode=0o750, parents=True, exist_ok=True)
    run('systemctl', 'daemon-reload')
    if not os.path.ismount(MOUNT):
        run('mount', str(MOUNT))
    mounted_volume()
    print(f'Evidence filesystem mounted at {MOUNT}')


def preflight():
    if platform.system() != 'Linux' or platform.machine() != 'x86_64':
        raise RuntimeError('Use Ubuntu Server 24.04 LTS x86-64 on EC2')
    distro = platform.freedesktop_os_release()
    if (distro.get('ID'), distro.get('VERSION_ID')) != ('ubuntu', '24.04'):
        raise RuntimeError('Use Ubuntu Server 24.04 LTS x86-64 on EC2')
    if os.cpu_count() < 2 or os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE') < 3500 * 1024 * 1024:
        raise RuntimeError('Use at least 2 vCPUs and 4 GiB advertised RAM')
    if not Path('/sys/fs/cgroup/cgroup.controllers').is_file():
        raise RuntimeError('Ubuntu cgroup v2 is required')
    device, _, disk = mounted_volume()
    info = instance_metadata()
    if not re.fullmatch(r'i-[0-9a-f]+', info.get('instanceId', '')):
        raise RuntimeError('No EC2 identity from IMDSv2')
    # A tokenless request receiving data is evidence that IMDSv1 is still enabled.
    from urllib.error import HTTPError
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open('http://169.254.169.254/latest/meta-data/instance-id', timeout=2):
            raise RuntimeError('Require IMDSv2 before deploying')
    except HTTPError as error:
        if error.code != 401:
            raise
    print(f"Preflight passed on {info['instanceId']} with evidence volume {disk['serial']} ({device})")
    return info


def read_config_args(args):
    path = args.file or CONFIG
    if args.file is None and not path.exists():
        path = Path(__file__).with_name('config.example.json')
    cfg = config(path)
    for port in (80, 443):
        if port not in cfg['capture']['monitored_ports']:
            cfg['capture']['monitored_ports'].append(port)
    if args.enable_decoys:
        for service, port in DECOY_PORTS.items():
            cfg['decoys'][service] = True
            if port not in cfg['capture']['monitored_ports']:
                cfg['capture']['monitored_ports'].append(port)
        cfg['capture']['excluded_ports'] = [port for port in cfg['capture']['excluded_ports'] if port != 22]
    if args.no_s3:
        cfg['s3']['bucket'] = ''
    if args.s3_bucket:
        cfg['s3']['bucket'] = args.s3_bucket
    if args.region:
        cfg['s3']['region'] = args.region
    validate(cfg)
    previous = read_json(CONFIG)
    if previous and read_json(ROOT / 'deployment.json'):
        for key in ('bucket', 'region', 'prefix', 'encryption', 'kms_key_id'):
            old, new = previous['s3'][key], cfg['s3'][key]
            # A local-only deployment can later enable its first bucket. Once
            # configured, preserve the destination and evidence namespace.
            if old != new and previous['s3']['bucket']:
                raise ValueError('Existing S3 destination changed; preserve original destination on reruns')
    return cfg


def save_config(args):
    cfg = read_config_args(args)
    interface = external_interface(cfg['capture']['interface'])
    output('tcpdump', '-i', interface, '-d', capture_filter(cfg['capture']))
    identity = initialize(ROOT, cfg, instance_id=instance_metadata()['instanceId'])
    if not cfg['deployment_id']:
        cfg['deployment_id'] = identity['deployment_id']
    atomic_json(CONFIG, cfg, mode=0o644)
    print(f"Deployment {identity['deployment_id']} captures on {interface}")


def require_ssh_port_handoff(cfg):
    if cfg['decoys']['ssh'] and (
        not output('ss', '-ltnH', '( sport = :2222 )')
        or output('ss', '-ltnH', '( sport = :22 )')
    ):
        raise RuntimeError('Move and verify EC2 admin SSH on TCP 2222 before enabling the TCP 22 decoy')


def firewall():
    cfg = config()
    require_ssh_port_handoff(cfg)
    interface = external_interface(cfg['capture']['interface'])
    uid = pwd.getpwnam('hp-octoprint').pw_uid
    proxy_uid = pwd.getpwnam('hp-https').pw_uid
    enabled = {name for name, on in cfg['decoys'].items() if on}
    if 'telnet' in enabled and output('ss', '-ltnH', '( sport = :23 )'):
        raise RuntimeError('TCP 23 already serves another process')
    allowed = [80, 443, 8080, *(DECOY_PORTS[name] for name in sorted(enabled))]
    forbidden = sorted(({8081, 8082, 8090, 7125, 8883, *DECOY_PORTS.values()} - set(allowed))
                       | {DECOY_LISTEN_PORTS[name] for name in ('ssh', 'telnet')})
    ports = lambda values: '{ ' + ', '.join(map(str, values)) + ' }'
    redirects = [(DECOY_PORTS[name], DECOY_LISTEN_PORTS[name])
                 for name in ('ssh', 'telnet') if name in enabled]
    forward = '\n'.join(f'        iifname "{interface}" ip protocol tcp tcp dport {port} counter redirect to :{backend}'
                        for port, backend in redirects)
    loopback = '\n'.join(f'        ip daddr 127.0.0.1 tcp dport {port} counter redirect to :{backend}'
                         for port, backend in redirects)
    redirected = '\n'.join(f'        iifname "{interface}" ip protocol tcp tcp dport {backend} '
                           f'ct original proto-dst {port} counter accept' for port, backend in redirects)
    policy = f"""
delete table inet honeyprint_octoprint
table inet honeyprint_octoprint {{
    chain redirect_ingress {{
        type nat hook prerouting priority -100; policy accept;
{forward}
    }}
    chain redirect_loopback {{
        type nat hook output priority -100; policy accept;
{loopback}
    }}
    chain input {{
        type filter hook input priority -10; policy accept;
{redirected}
        iifname != "lo" tcp dport {ports(forbidden)} counter drop
        iifname != "lo" iifname != "{interface}" tcp dport {ports(allowed)} counter drop
    }}
    chain output {{
        type filter hook output priority -10; policy accept;
        meta skuid {uid} ct state established,related accept
        meta skuid {uid} oifname "lo" tcp dport 8081 accept
        meta skuid {uid} oifname "lo" ip daddr 127.0.0.1 tcp dport 8082 accept
        meta skuid {uid} oifname "lo" meta l4proto udp accept
        meta skuid {uid} counter reject
        meta skuid {proxy_uid} ct state established,related accept
        meta skuid {proxy_uid} oifname "lo" ip daddr 127.0.0.1 tcp dport {{ 8081, 8082 }} accept
        meta skuid {proxy_uid} counter reject
    }}
}}
"""
    run('nft', 'add', 'table', 'inet', 'honeyprint_octoprint')
    run('nft', '-c', '-f', '-', input=policy)
    run('nft', '-f', '-', input=policy)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='action', required=True)
    prepare = sub.add_parser('storage')
    prepare.add_argument('device')
    prepare.add_argument('--format-blank', action='store_true')
    sub.add_parser('preflight')
    for action in ('check-config', 'configure'):
        setup = sub.add_parser(action)
        setup.add_argument('--file', type=Path)
        bucket = setup.add_mutually_exclusive_group()
        bucket.add_argument('--s3-bucket')
        bucket.add_argument('--no-s3', action='store_true')
        setup.add_argument('--region')
        setup.add_argument('--enable-decoys', action='store_true')
    sub.add_parser('firewall')
    sub.add_parser('prepare-https')
    sub.add_parser('mount')
    args = parser.parse_args()
    if os.geteuid():
        parser.error('Run as root')
    try:
        if args.action == 'storage':
            storage(args.device, format_blank=args.format_blank)
        elif args.action == 'preflight':
            preflight()
        elif args.action == 'check-config':
            cfg = read_config_args(args)
            require_ssh_port_handoff(cfg)
            print('s3' if cfg['s3']['bucket'] else 'local')
        elif args.action == 'configure':
            require_mount()
            save_config(args)
        elif args.action == 'prepare-https':
            prepare_https()
        elif args.action == 'firewall':
            require_mount()
            firewall()
        else:
            mounted_volume()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'HoneyPrint: {error}\n')


if __name__ == '__main__':
    main()
