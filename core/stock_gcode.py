"""The G-code files every printer interface lists, so each one looks like a used machine.

Names, ages and slicer headers match files a lab would really keep. The first two come from
real slicer output; the rest are short prints that the job scheduler can run safely.
"""
import hashlib
from pathlib import Path

FOLDER = Path(__file__).resolve().parents[1] / 'gcode'

# (file name, days since the file was uploaded, can run unattended)
STOCK = (
    ('IE_217_Lab.gcode', 58, False),
    ('SC-BCC-20-2.gcode', 41, False),
    ('phone_stand_PETG_0.2mm.gcode', 27, True),
    ('bracket_mount_v3_PLA.gcode', 19, True),
    ('spool_holder_clip_PLA.gcode', 12, True),
    ('ring_gasket_set_TPU.gcode', 6, True),
    ('calibration_square_20mm.gcode', 3, True),
)

OCTOPRINT_STOCK = (
    ('parts_tray_120x70_PLA.gcode', 17, True),
    ('fastener_tray_155x75_PLA.gcode', 8, True),
)
LONG_JOB_MIN_HEIGHT = 55  # mm, including the end-of-job lift


def stock_files(*, octoprint=False):
    """Existing stock files in listing order."""
    entries = STOCK + OCTOPRINT_STOCK if octoprint else STOCK
    return [FOLDER / name for name, _, _ in entries if (FOLDER / name).is_file()]


def marlin_stock(path):
    """Keep portable slicer comments and omit Klipper's layer macros."""
    return b''.join(line for line in path.read_bytes().splitlines(keepends=True)
                    if not line.startswith(b'SET_PRINT_STATS_INFO '))


def printable(*, octoprint=False):
    """Names the scheduler may start on its own."""
    entries = STOCK + OCTOPRINT_STOCK if octoprint else STOCK
    return [name for name, _, safe in entries if safe and (FOLDER / name).is_file()]


def uploaded_at(name, now):
    """A believable upload time for a stock file; None for a file a visitor added."""
    for stock, days, _ in STOCK + OCTOPRINT_STOCK:
        if stock == name:
            jitter = int(hashlib.sha256(name.encode()).hexdigest()[:6], 16) % 80000
            return now - days * 86400 - jitter
    return None
