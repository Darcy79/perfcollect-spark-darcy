"""Reported mappings and explicit assurance gaps, not accuracy certification."""
from copy import deepcopy

_CATALOG = {
    'fps': {'fields': ['fps', 'fpsJitters', 'refreshrate'],
        'reported_scope': 'fps/frame intervals unknown; refreshrate display',
        'mapped_units': ['fps', 'ns', 'Hz'], 'ownership_proven': False,
        'offline_check': 'raw/golden mapping, missing values, timestamp and jitter parsing',
        'device_check': 'identify actual layer/window and compare target-only vs competing rendering; no package-only ownership claim'},
    'cpu': {'fields': ['ProcCpuUsage', 'ProcUCpuUsage', 'ProcSCpuUsage', 'TotalcpuUsage'],
        'reported_scope': 'Proc* process; Total*/per-core device; percentage denominator unverified',
        'mapped_units': ['%'], 'ownership_proven': False,
        'offline_check': 'PID/package/start-token continuity; preserve per-core and process distinction',
        'device_check': 'version-matched denominator or bounded known-load comparison, then document core normalization'},
    'pss': {'fields': ['pss', 'nativeHeapPss', 'arktsHeapPss', 'memTotal', 'memAvailable'],
        'reported_scope': 'pss/heaps process; memTotal/memAvailable device',
        'mapped_units': ['kB'], 'ownership_proven': False,
        'offline_check': 'field/unit mapping, NA vs zero, process identity; do not equate subheaps with additive totals',
        'device_check': 'same-PID bounded memory reference and source/version/unit check; avoid unbounded full hidumper --mem'},
    'network': {'fields': ['networkUp', 'networkDown'],
        'reported_scope': 'unknown; package selection does not prove UID/PID/interface ownership',
        'mapped_units': ['unknown'], 'ownership_proven': False,
        'offline_check': 'preserve raw values, direction, source and timestamps; no byte/s conversion',
        'device_check': 'isolated target traffic plus background-traffic counterexample and matched raw counter units/window'},
    'temperature': {'fields': ['soc_thermal', 'shell_front', 'shell_frame', 'system_h', 'npu_thermal'],
        'reported_scope': 'device sensors; not application temperature',
        'mapped_units': ['C'], 'ownership_proven': False,
        'offline_check': 'sensor names and raw/unit mapping; constant values remain observable, not certified',
        'device_check': 'safe bounded change/reference check for named sensors and scale; no stress/thermal changes without authorization'},
    'gpu': {'fields': ['gpu', 'gpuload', 'gpuLoad', 'gpuFrequency', 'gpuPss'],
        'reported_scope': 'gpu metric device; unrecognized firmware fields unknown; gpuPss process memory, not GPU load',
        'mapped_units': ['gpu/raw firmware fields unknown; gpuPss kB'], 'ownership_proven': False,
        'offline_check': 'keep gpuPss separate from utilization; preserve spelling/version; default command has no -g',
        'device_check': 'verify supported field/permission/unit and whole-device vs per-context attribution; do not infer app GPU usage'},
}


def metric_assurance_catalog():
    return {'version': 'harmony-metric-assurance-v1', 'groups': deepcopy(_CATALOG),
        'permission_boundary': 'existing ordinary HDC shell evidence only; no root, signing or vendor components',
        'implementation_version_match': 'unverified', 'android_numeric_equivalence': False,
        'rule': 'Reported scope/unit is the current mapping, not independently proved ownership or accuracy.'}
