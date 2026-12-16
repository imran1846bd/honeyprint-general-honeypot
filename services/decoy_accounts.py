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
