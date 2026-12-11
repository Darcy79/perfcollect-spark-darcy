"""Conservative running-app discovery from device-provided text evidence."""

from __future__ import annotations

import re
from .hdc import HdcError
from .sampling import PACKAGE_RE

_ABILITY_START = 'AbilityRecord ID #'
_ABILITY_BUNDLE = re.compile(r'bundle name \[([^\]]+)\]')
_ABILITY_STATE = re.compile(r'(app )?state #([^\s]+)(?:\s+.*)?')
_KNOWN_ABILITY_STATES = {'FOREGROUND', 'BACKGROUND', 'INITIAL', 'INACTIVE', 'ACTIVATING', 'TERMINATING'}


def _ability_records(abilities):
    bundles, states, app_states = [], [], []
    has_header = False
    for line in map(str.strip, abilities.splitlines()):
        if line.startswith(_ABILITY_START):
            yield has_header, bundles, states, app_states
            bundles, states, app_states = [], [], []
            has_header = True
        if match := _ABILITY_BUNDLE.fullmatch(line):
            bundles.append(match[1])
        if match := _ABILITY_STATE.fullmatch(line):
            (app_states if match[1] else states).append(match[2])
    yield has_header, bundles, states, app_states


def target_ability_is_background(abilities, package):
    """Confirm a package only from consistent, explicit AbilityRecord states."""
    found = False
    for has_header, bundles, states, app_states in _ability_records(abilities):
        if package not in bundles:
            continue
        if (not has_header or bundles != [package] or states != ['BACKGROUND']
                or any(state != 'BACKGROUND' for state in app_states)):
            return False
        found = True
    return found


def _evidence(result):
    return {'stdout': result.stdout, 'stderr': result.stderr,
            'returncode': result.returncode, 'timed_out': result.timed_out}


def parse_running_apps(processes: str, abilities: str) -> list[dict]:
    """Only exact dotted process names; child names are not capture targets.

    Ability state, rather than app state, identifies a foreground page. Missing
    or unfamiliar ability records leave foreground unknown, never assumed.
    """
    packages = {}
    for line in processes.splitlines():
        fields = line.split()
        if len(fields) != 8 or not fields[1].isdecimal() or int(fields[1]) <= 0:
            continue
        package = fields[-1]
        if PACKAGE_RE.fullmatch(package):
            packages.setdefault(package, set()).add(int(fields[1]))
    states = {}
    for _, bundles, observed, _ in _ability_records(abilities):
        if bundles:
            state = next((state for state in reversed(observed) if state in _KNOWN_ABILITY_STATES), None)
            if state is not None:
                states.setdefault(bundles[-1], set()).add(state)
    apps = [{'package': package, 'pids': sorted(pids),
             'foreground': ('FOREGROUND' in states[package]) if package in states else None,
             'source': 'ps -ef + aa dump -l'} for package, pids in packages.items()]
    return sorted(apps, key=lambda app: (app['foreground'] is not True, app['package']))


def discover_devices(client):
    result, targets = client.list_targets()
    if not result.ok:
        raise HdcError('设备枚举失败：' + (result.combined_output[:200] or str(result.returncode)))
    return {'devices': [{'connect_key': target.connect_key, 'transport': target.transport,
                         'state': target.state, 'usable': target.usable,
                         'auto_selectable': target.auto_selectable} for target in targets],
            'evidence': {'hdc list targets -v': _evidence(result)}}


def discover_apps(client, connect_key=None):
    target = client.select_target(connect_key)
    processes, abilities = client.app_snapshot(target.connect_key)
    # Return complete raw responses alongside the parsed projection, including
    # failures. A failed process query never fabricates an empty successful list.
    evidence = {'ps -ef': _evidence(processes), 'aa dump -l': _evidence(abilities)}
    warnings = []
    if not processes.ok:
        return {'connect_key': target.connect_key, 'apps': [], 'status': 'failed',
                'warnings': ['进程列表读取失败；可手动输入包名'], 'evidence': evidence}
    if not abilities.ok:
        warnings.append('前台状态读取失败；运行中应用列表仍可选择')
    apps = parse_running_apps(processes.stdout, abilities.stdout if abilities.ok else '')
    if not apps:
        warnings.append('未识别到点分隔的应用进程；可手动输入包名')
    elif not any(app['foreground'] is not None for app in apps):
        warnings.append('前台状态无法识别；不会自动选择应用')
    return {'connect_key': target.connect_key, 'apps': apps, 'status': 'complete',
            'warnings': warnings, 'evidence': evidence}
