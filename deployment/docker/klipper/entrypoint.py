"""Supervise the real Klipper host, simulated AVR MCU and Moonraker in Docker."""
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
try:
    from deployment.docker.klipper.settings import resolve_klipper_settings
except ModuleNotFoundError:  # The Docker image copies this module to /settings.py.
    from settings import resolve_klipper_settings


# Reserve scheduling headroom for the host, API and inference on small VMs.
PACE='0.3'
# At 250000 baud the emulated 8 MHz AVR has ~320 cycles per received byte; while
# step interrupts run, its UART overruns, bytes are lost and retransmitted late
# ("Timer too close"). 125000 divides 8 MHz exactly (UBRR=3) and doubles that margin.
# The firmware is built with the same CONFIG_SERIAL_BAUD (see Dockerfile).
BAUD='125000'
# Mainsail warns when these standard macros are missing (it uses them for its
# pause / resume / cancel buttons). Same shape as the stock mainsail.cfg macros.
MACROS='''[gcode_macro PAUSE]
description: Pause the actual running print
rename_existing: PAUSE_BASE
gcode:
    PAUSE_BASE

[gcode_macro RESUME]
description: Resume the actual running print
rename_existing: RESUME_BASE
gcode:
    RESUME_BASE

[gcode_macro CANCEL_PRINT]
description: Cancel the actual running print
rename_existing: CANCEL_PRINT_BASE
gcode:
    TURN_OFF_HEATERS
    CANCEL_PRINT_BASE
'''


def printer_config(profile, settings=None):
    native = resolve_klipper_settings(settings)
    motion = native['motion']
    extruder = native['extruder']
    volume = profile['volume']
    for key in ('width','depth','height'):
        if type(volume[key]) not in (int,float) or not 0 < volume[key] <= 10000:
            raise ValueError('Invalid printer volume')
    if type(profile['heated_bed']) is not bool or type(profile['nozzle_diameter']) not in (int,float) or not 0 < profile['nozzle_diameter'] <= 10:
        raise ValueError('Invalid printer profile')
    sections=[]
    for axis,step,direction,endstop,dimension in (
        ('x','PA5','PA4','PB0','width'),('y','PA3','PA2','PB1','depth'),
        ('z','PC7','PC6','PB2','height')):
        stepper = native['steppers'][axis]
        sections.append(f'''[stepper_{axis}]
step_pin: {step}
dir_pin: {direction}
enable_pin: PA1
microsteps: {stepper['microsteps']}
rotation_distance: {stepper['rotation_distance']}
endstop_pin: ^{endstop}
position_endstop: 0
position_min: 0
position_max: {volume[dimension]}
''')
    sections.append(f'''[extruder]
step_pin: PC3
dir_pin: PC2
enable_pin: PA1
microsteps: {extruder['microsteps']}
rotation_distance: {extruder['rotation_distance']}
nozzle_diameter: {profile['nozzle_diameter']}
filament_diameter: {extruder['filament_diameter']}
heater_pin: PB4
sensor_type: EPCOS 100K B57560G104F
sensor_pin: PA7
control: watermark
max_delta: 0.25
min_temp: 0
min_extrude_temp: {extruder['min_extrude_temp']}
max_temp: {extruder['max_temp']}
''')
    if profile['heated_bed']:
        sections.append(f'''[heater_bed]
heater_pin: PB3
sensor_type: EPCOS 100K B57560G104F
sensor_pin: PA0
control: watermark
max_delta: 0.25
min_temp: 0
max_temp: {native['heated_bed']['max_temp']}
''')
    sections.append(f'''[mcu]
serial: /tmp/pseudoserial
[printer]
kinematics: cartesian
max_velocity: {motion['max_velocity']}
max_accel: {motion['max_accel']}
max_z_velocity: {motion['max_z_velocity']}
max_z_accel: {motion['max_z_accel']}
[virtual_sdcard]
path: /data/gcodes
[display_status]
[pause_resume]
[force_move]
enable_force_move: True
[homing_override]
gcode:
    SET_KINEMATIC_POSITION X=0 Y=0 Z=0
''')
    sections.append(MACROS)
    return '\n'.join(sections)


def main():
    root=Path('/data');root.mkdir(exist_ok=True)
    for name in ('logs','config','gcodes','thermal_targets'): (root/name).mkdir(exist_ok=True)
    profile=json.loads(os.environ['HONEYPRINT_PROFILE_JSON'])
    settings=json.loads(os.environ.get('HONEYPRINT_KLIPPER_SETTINGS_JSON', '{}'))
    (root/'config/printer.cfg').write_text(printer_config(profile, settings))
    (root/'config/moonraker.conf').write_text('''[server]
host: 0.0.0.0
port: 7125
klippy_uds_address: /tmp/klippy.sock
[machine]
provider: none
[authorization]
trusted_clients:
    127.0.0.0/8
    172.16.0.0/12
    192.168.0.0/16
cors_domains:
    http://127.0.0.1:*
[file_manager]
enable_object_processing: False
''')
    stopping=threading.Event()
    # A pseudoterminal has no physical reset line. Restart the AVR and its
    # serial client together, keeping Moonraker and its live database running.
    reset=threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,lambda *_:stopping.set())
    signal.signal(signal.SIGUSR1,lambda *_:reset.set())
    children=[];logs=[]

    def terminate(child):
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    try:
        # Pace the MCU below real time to leave CPU headroom for the host and API.
        # Klipper measures the resulting clock frequency for its command timing.
        commands=[('/opt/klippy-env/bin/python','/bridge.py','-s','8000000','-b',BAUD,'-r',PACE,'/opt/klipper/out/klipper.elf'),
                  ('/opt/klippy-env/bin/python','/opt/klipper/klippy/klippy.py',str(root/'config/printer.cfg'),'-a','/tmp/klippy.sock','-l',str(root/'logs/klippy.log')),
                  ('/opt/moonraker-env/bin/moonraker','-d',str(root),'-c',str(root/'config/moonraker.conf'),'-l',str(root/'logs/moonraker.log'))]
        def wait_for_serial():
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not stopping.is_set():
                if children[0].poll() is not None:
                    raise RuntimeError('AVR simulator exited before its serial port was ready')
                if Path('/tmp/pseudoserial').exists():
                    return
                time.sleep(0.05)
            raise RuntimeError('AVR serial port did not become ready')

        for name,command in zip(('avr','host','api'),commands):
            if name == 'host':
                wait_for_serial()
            log=(root/'logs'/f'{name}.console.log').open('ab');logs.append(log)
            children.append(subprocess.Popen(command,stdout=log,stderr=subprocess.STDOUT))
        while not stopping.wait(.2):
            if reset.is_set():
                reset.clear()
                terminate(children[1])
                terminate(children[0])
                Path('/tmp/pseudoserial').unlink(missing_ok=True)
                children[0]=subprocess.Popen(commands[0],stdout=logs[0],stderr=subprocess.STDOUT)
                wait_for_serial()
                children[1]=subprocess.Popen(commands[1],stdout=logs[1],stderr=subprocess.STDOUT)
                continue
            if any(child.poll() is not None for child in children):
                raise RuntimeError('A Klipper stack component stopped')
        return 0
    finally:
        for child in reversed(children):
            if child.poll() is None:child.terminate()
        for child in reversed(children):
            terminate(child)
        for log in logs:log.close()


if __name__=='__main__':raise SystemExit(main())
