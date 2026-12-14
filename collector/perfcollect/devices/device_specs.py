"""Nominal RAM specifications, separate from measured memory counters."""
import html
import json
import re
import threading
import tempfile
import urllib.request
from pathlib import Path
from platform_paths import COLLECTOR_DIR

CATALOG = COLLECTOR_DIR / 'device_specs.local.json'
_LOCK = threading.Lock()
_ATTEMPTED = set()

def _read():
    try:
        data=json.loads(CATALOG.read_text(encoding='utf-8'))
        return data if isinstance(data,dict) else {}
    except (OSError,ValueError):return {}

def _result(entry):
    if not isinstance(entry,dict):return {}
    capacity=entry.get('ram_gb')
    if type(capacity) is not int or not 0<capacity<=256:return {}
    if not isinstance(entry.get('source'),str) or not entry['source'].startswith('https://'):return {}
    return {'ram_nominal_gb':capacity,'ram_nominal_source':entry['source']}


def history_ram(meta):
    device = meta.get('device_info') or {}
    if meta.get('platform') != 'harmonyos' or device.get('ram_nominal_gb'):
        return {}
    entry = _read().get('report:' + str(meta.get('session_id')))
    if not isinstance(entry, dict) or not device.get('model') or entry.get('model') != device['model']:
        return {}
    capacity = entry.get('ram_gb')
    if type(capacity) is not int or not 1 <= capacity <= 64 or not entry.get('source'):
        return {}
    return {'ram_nominal_gb': capacity, 'ram_nominal_source': entry['source']}

def parse_i4_ram(page):
    text=html.unescape(re.sub(r'<[^>]+>',' ',page))
    section=re.search(r'运行内存\s*(.*?)机身容量',text,re.S)
    if not section:return None
    values={int(x) for x in re.findall(r'(?<![\d.])(\d+)\s*GB\b',section[1],re.I)}
    return next(iter(values)) if len(values)==1 and 0<next(iter(values))<=256 else None

def nominal_ram(platform, model):
    if not isinstance(model,str) or not model or model!=model.strip():return {}
    key=platform+':'+model
    with _LOCK:
        result=_result(_read().get(key))
        if result:return result
        if platform!='ios' or not re.fullmatch(r'(?:iPhone|iPad)\d+,\d+',model) or key in _ATTEMPTED:return {}
        _ATTEMPTED.add(key)
    url='https://www.i4.cn/firmware_device-'+model.replace(',','%2C')+'.html'
    try:
        with urllib.request.urlopen(url,timeout=2) as response:
            if response.geturl()!=url:return {}
            raw=response.read(524289)
        if len(raw)>524288:return {}
        capacity=parse_i4_ram(raw.decode('utf-8'))
        if capacity is None:return {}
        entry={'ram_gb':capacity,'source':url}
        with _LOCK:
            data=_read();data[key]=entry
            try:
                with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=CATALOG.parent,suffix='.local.json',delete=False) as stream:
                    temp=Path(stream.name);stream.write(json.dumps(data,ensure_ascii=False,indent=2))
                try:temp.replace(CATALOG)
                finally:temp.unlink(missing_ok=True)
            except OSError:pass
        return _result(entry)
    except (OSError,ValueError):return {}

# Integer display tiers in the explicit units understood by Android FileUtils.parseSize.
_DDR_UNITS_PER_GB = {
    "G": (1,), "GB": (1,), "GI": (1,), "GIB": (1,),
    "M": (1000,), "MB": (1000, 1024),  # Keep the existing firmware MB convention.
    "MI": (1024,), "MIB": (1024,),
    "K": (1000**2,), "KB": (1000**2,),
    "KI": (1024**2,), "KIB": (1024**2,),
    "B": (1000**3, 1024**3),
}


def android_ddr_ram(raw, *, source="getprop ro.boot.ddr_size"):
    match = re.fullmatch(r"\s*([0-9]{1,12})\s*([A-Za-z]{1,3})\s*", raw or "")
    if not match:
        return {}
    quantity, unit = int(match[1]), match[2].upper()
    tiers = {
        quantity // scale for scale in _DDR_UNITS_PER_GB.get(unit, ())
        if quantity % scale == 0 and 0 < quantity // scale <= 256
    }
    if len(tiers) != 1:
        return {}
    return {"ram_nominal_gb": tiers.pop(), "ram_nominal_source": source}
