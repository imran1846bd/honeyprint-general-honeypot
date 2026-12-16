"""Synthetic accounts only for explicitly enabled managed simulators."""
import hmac
from pathlib import Path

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
    return visitors and (name in VISITORS or name == 'admin') and hmac.compare_digest(
        name.encode(), secret.encode())
