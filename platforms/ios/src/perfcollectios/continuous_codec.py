"""Bounded tagged SDK snapshots for segmented evidence, not DTX wire bytes."""
import base64
from datetime import datetime
import json
import math

RECORD_BYTES=4*1024**2
NODES=200000


def packed(value):
    raw=json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')+b'\n'
    if len(raw)>RECORD_BYTES:raise ValueError('Continuous evidence record byte limit')
    return raw


def encode(value):
    from pymobiledevice3.dtx.ns_types import NSMutableArray,NSDate,NSUUID
    count=0
    def visit(item,depth=0):
        nonlocal count
        count+=1
        if count>NODES or depth>32:raise ValueError('Continuous native node/depth limit')
        kind=type(item)
        if item is None or kind in (bool,int):return item
        if kind is float:
            if not math.isfinite(item):return {'$type':'nonfinite_float','value':str(item)}
            return item
        if kind is str:
            if len(item)>256*1024:raise ValueError('Native string limit')
            return item
        if kind is bytes:return {'$type':'bytes','base64':base64.b64encode(item).decode()}
        if kind in (list,tuple,NSMutableArray):return {'$type':kind.__name__,'items':[visit(v,depth+1) for v in item]}
        if kind is dict:return {'$type':'dict','items':[[visit(k,depth+1),visit(v,depth+1)] for k,v in item.items()]}
        if kind is NSDate:return {'$type':'NSDate','raw_timestamp':visit(item.timestamp,depth+1)}
        if kind is NSUUID:return {'$type':'NSUUID','bytes_hex':item.bytes.hex()}
        if kind is datetime:return {'$type':'datetime','isoformat':item.isoformat(),'timezone_assumed':False}
        raise ValueError('Unsupported continuous native type '+kind.__name__)
    return visit(value)


def validate_native(value):
    """Same type/node/depth bounds without allocating a second tagged tree."""
    from pymobiledevice3.dtx.ns_types import NSMutableArray,NSDate,NSUUID
    count=0
    def visit(item,depth=0):
        nonlocal count
        count+=1
        if count>NODES or depth>32:raise ValueError('Continuous native node/depth limit')
        kind=type(item)
        if item is None or kind in (bool,int,float,bytes):return
        if kind is str:
            if len(item)>256*1024:raise ValueError('Native string limit')
            return
        if kind in (list,tuple,NSMutableArray):
            for child in item:visit(child,depth+1)
        elif kind is dict:
            for key,child in item.items():visit(key,depth+1);visit(child,depth+1)
        elif kind is NSDate:visit(item.timestamp,depth+1)
        elif kind in (NSUUID,datetime):return
        else:raise ValueError('Unsupported continuous native type '+kind.__name__)
    visit(value)


def decode(value):
    count=0
    def visit(item,depth=0):
        nonlocal count
        count+=1
        if count>NODES or depth>32:raise ValueError('Continuous snapshot node/depth limit')
        if type(item) is not dict:return item
        kind=item.get('$type')
        if kind in ('list','tuple','NSMutableArray'):return [visit(v,depth+1) for v in item['items']]
        if kind=='dict':
            result={}
            for key,value in item['items']:
                key=visit(key,depth+1)
                if type(key) not in (str,int,bool) or key in result:raise ValueError('Ambiguous snapshot dictionary')
                result[key]=visit(value,depth+1)
            return result
        if kind=='bytes':return base64.b64decode(item['base64'],validate=True)
        if kind=='nonfinite_float':
            if item['value'] not in ('nan','inf','-inf'):raise ValueError('Unknown nonfinite scalar')
            return float(item['value'])
        if kind in ('NSDate','NSUUID','datetime'):return dict(item)
        raise ValueError('Unknown continuous snapshot tag')
    return visit(value)
