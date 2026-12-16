"""Numbered printer menu for interactive SSH and Telnet sessions."""
MENU = (
    '\r\nPrinter menu\r\n'
    '  1  Status       2  File list       3  View file\r\n'
    '  4  Upload file  5  Print file      6  Job progress\r\n'
    '  7  Pause        8  Resume          9  Cancel print\r\n'
    '  10 Temperature  11 Position        12 All commands\r\n'
    '  0  Exit\r\n'
    'Choose a number. back/menu returns here; cancel stops the print.\r\n'
).encode('ascii')


class ConsoleMenu:
    def __init__(self):
        self.pending = None

    def select(self, value):
        value = value.strip()
        if value.lower() in ('menu', 'back'):
            self.pending = None
            return None, MENU
        if value.lower() in ('cancel', 'stop', '9', 'exit', '0'):
            self.pending = None
            return ('exit' if value.lower() in ('exit', '0') else 'cancel'), None
        if self.pending:
            action = self.pending
            self.pending = None
            from services.printer_control import FILENAME
            if not FILENAME.fullmatch(value):
                self.pending = action
                return None, b'Enter a valid NAME.gcode, or type back.\r\n'
            return action + ' ' + value, None
        if value in ('3', '4', '5'):
            self.pending = {'3': 'show', '4': 'upload', '5': 'print'}[value]
            return None, b'Enter filename (NAME.gcode), or type back.\r\n'
        commands = {
            '0': 'exit', '1': 'status', '2': 'files', '6': 'job',
            '7': 'pause', '8': 'resume', '9': 'cancel',
            '10': 'M105', '11': 'M114', '12': 'help',
        }
        if value.isdecimal() and value not in commands:
            return None, b'Unknown option. Type menu for choices.\r\n'
        return commands.get(value, value), None
