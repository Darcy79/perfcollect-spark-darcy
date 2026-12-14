"""One connection-time snapshot of the Android device network."""
import re
from subprocess import TimeoutExpired

from platforms.android.connection.adb import AdbError


_DEFAULT_NETWORK = re.compile(r"^[ \t]*Active default network:[ \t]*([0-9]+|none)[ \t]*\r?$", re.M)
_CURRENT_NETWORKS = re.compile(r"^([ \t]*)Current Networks:[ \t]*\r?$", re.M)
_AGENT = re.compile(r"NetworkAgentInfo\{.*?\bnetwork\{([0-9]+)\}")
_TRANSPORTS = re.compile(
    r"\bnc\{\[\s*Transports:\s*([A-Z_]+(?:\s*\|\s*[A-Z_]+)*)(?=\s*\]|\s+[A-Za-z]+[:>])"
)
_CONNECTIVITY_DUMP_LIMIT = 256 * 1024


def _default_transport(output):
    if not isinstance(output, str) or len(output) > _CONNECTIVITY_DUMP_LIMIT:
        return "unknown"
    defaults = _DEFAULT_NETWORK.findall(output)
    section = _CURRENT_NETWORKS.search(output)
    if len(defaults) != 1 or defaults[0] == "none" or section is None:
        return "unknown"
    network_id = defaults[0]
    indent = len(section[1])
    matching = []
    for raw_line in output[section.end():].splitlines():
        if not raw_line.strip():
            continue
        line = raw_line.lstrip(" \t")
        if len(raw_line) - len(line) <= indent:
            break
        agent = _AGENT.match(line)
        if agent and agent[1] == network_id:
            transports = _TRANSPORTS.search(line, agent.end())
            matching.append(transports[1] if transports else None)
    if len(matching) == 1:
        return {"WIFI": "wifi", "CELLULAR": "cellular"}.get(matching[0], "unknown")
    return "unknown"


def snapshot_network_state(adb, transport):
    if transport == "wifi":
        return {"state": "wifi", "source": "adb_transport", "semantics": "wireless_adb_link"}
    if transport != "usb":
        return {"state": "unknown"}
    try:
        output = adb._run(["shell", "dumpsys", "-t", "1", "connectivity"], timeout=2)
    except (AdbError, OSError, TimeoutExpired):
        return {"state": "unknown"}
    state = _default_transport(output)
    return {"state": state, "source": "android_connectivity", "semantics": "active_default_network"}
