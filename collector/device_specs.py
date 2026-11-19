"""Nominal RAM specifications, separate from measured memory counters."""
import html
import json
import re
import threading
import tempfile
import urllib.request
from pathlib import Path

CATALOG = Path(__file__).with_name('device_specs.local.json')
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

def android_ddr_ram(raw):
    match=re.fullmatch(r'\s*(\d+)\s*(GB|G|MB)\s*',raw or '',re.I)
    if not match:return {}
    n=int(match[1]);unit=match[2].upper()
    if unit=='MB':
        if n%1024:return {}
        n//=1024
    if not 0<n<=256:return {}
    return {'ram_nominal_gb':n,'ram_nominal_source':'getprop ro.boot.ddr_size'}
