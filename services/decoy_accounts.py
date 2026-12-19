"""Synthetic accounts only for explicitly enabled managed simulators."""
import hmac
from pathlib import Path

# Extra decoy logins: 'name:password' per line, or a bare 'name' whose password is the name.
USERS_FILE = Path(__file__).resolve().parents[1] / 'configs' / 'decoy_users.txt'


def extra_accounts():
    """username -> password from configs/decoy_users.txt; read on each call so edits apply."""
    accounts = {}
    try:
        lines = USERS_FILE.read_text(encoding='utf-8').splitlines()
    except OSError:
        return accounts
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        name, _, secret = (part.strip() for part in line.partition(':'))
        secret = secret or name
        if name and name not in accounts and len(name) <= 32 and len(secret) <= 128:
            accounts[name] = secret
    return accounts


def accepts_extra(name, secret):
    """True when name/secret match an extra decoy account (str or bytes)."""
    if isinstance(name, bytes):
        name = name.decode('utf-8', 'replace')
    if isinstance(secret, bytes):
        secret = secret.decode('utf-8', 'replace')
    expected = extra_accounts().get(name)
    return expected is not None and hmac.compare_digest(expected.encode(), secret.encode())

VISITORS = (
    'guest', 'demo', 'printer', 'operator', 'user', 'test', 'root', 'superuser',
    'Admin', 'administrator', 'Administrator', 'support', 'service',
    'ubuntu', 'pi', 'octoprint', 'klipper', 'maintenance', 'manager',
)


def enabled(platform):
    return platform in ('klipper', 'octoprint') and Path(
        f'/etc/honeyprint-{platform}/visitor-logins'
    ).is_file()


def accepts(name, secret, username, password, visitors=False):
    if hmac.compare_digest(name.encode(), username.encode()) and hmac.compare_digest(
            secret.encode(), password.encode()):
        return True
    if accepts_extra(name, secret):
        return True
    return visitors and (name in VISITORS or name == 'admin') and hmac.compare_digest(
        name.encode(), secret.encode())


CONSOLE_GUIDE = (
    '\r\nPrinter console ready\r\n'
    '  help                  All commands and supported G-code\r\n'
    '  status / job          Printer state and print progress\r\n'
    '  ls                    Available G-code files\r\n'
    '  show NAME.gcode       View a file\r\n'
    '  upload NAME.gcode     Paste G-code, finish with a single . line\r\n'
    '  print NAME.gcode      Start an uploaded file\r\n'
    '  pause / resume        Pause or continue printing\r\n'
    '  cancel                Cancel the current job\r\n'
    '  M105 / M114           Temperature and position\r\n'
    '  exit                  Close this session\r\n'
    '\r\nStart with ls, then print NAME.gcode. Type help for more.\r\n\r\n'
).encode('ascii')
