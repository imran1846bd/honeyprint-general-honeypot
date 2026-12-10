"""Decide which observations belong in the local interaction store."""

RPC_BACKGROUND = frozenset({
    'server.info', 'printer.info', 'printer.objects.query', 'printer.objects.subscribe',
    'printer.objects.list', 'server.temperature_store', 'server.gcode_store',
    'machine.proc_stats', 'machine.system_info', 'server.webcams.list',
    'server.announcements.list', 'server.history.list', 'server.history.totals',
    'server.job_queue.status', 'server.database.list', 'server.database.get_item',
    'server.database.post_item', 'server.config', 'server.connection.identify',
    'server.files.list', 'server.files.get_directory', 'server.files.metadata',
})
HTTP_BACKGROUND = frozenset({
    'asset', '/config.json', '/favicon.ico', '/websocket', '/sockjs/websocket',
    '/api/stats/collect', '/server/honeyprint/profile', '/api/version',
    '/api/printer', '/api/job', '/api/connection', '/api/settings',
    '/api/state', '/api/status', '/api/files', '/assets/vendor-3f9c1a7e.js',
})
MAIN_BACKGROUND = frozenset({
    'version_check', 'connection_status', 'printer_state', 'job_status',
    'files_list', 'files_list_location', 'settings_read', 'system_commands_list',
})
JOB_INPUT = frozenset({'start', 'select', 'submit', 'pause', 'resume', 'cancel', 'cancelled'})


def is_interaction(event):
    """Keep inbound actions and their evidence, omitting routine runtime and UI refreshes."""
    kind, action = event.get('event_type', ''), event.get('action')
    metadata = event.get('metadata') or {}
    if kind in ('api.request', 'http.request') and metadata.get('command_captured') is True:
        return False
    if kind == 'ui.interaction' and metadata.get('control') == 'gcode-command-field':
        return action not in ('click', 'input', 'change', 'submit')
    if metadata.get('automatic') is True:
        return kind == 'printer.job' and action in ('cancel', 'cancelled')
    if kind == 'printer.job':
        return action in JOB_INPUT
    if kind == 'printer.command':
        return event.get('source') != 'firmware' and metadata.get('source') != 'print_file'
    if kind == 'api.request':
        return (event.get('outcome') == 'rejected' or not metadata.get('same_origin_browser')
                or metadata.get('method') not in RPC_BACKGROUND)
    if kind == 'http.request':
        route = metadata.get('route', metadata.get('path'))
        return (
            action not in ('GET', 'HEAD')
            or metadata.get('status', 0) >= 400
            or route not in HTTP_BACKGROUND
        ) and route != '/api/stats/collect'
    if kind == 'api.interaction':
        return action not in MAIN_BACKGROUND
    return kind.startswith(('ssh.', 'telnet.', 'mqtt.')) or kind in {
        'ui.interaction', 'auth.login', 'auth.logout', 'file.artifact',
        'network.connection',
    }
