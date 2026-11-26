"""Synthetic continuous protocol, real SDK allocator/read pump, no transport."""
import asyncio
import copy
import json
from pathlib import Path
from unittest import SkipTest

from perfcollectios import native_activity_decoder as native, activity_frame_probe as probe
from test_app_sync_startup import DynamicDvt
from test_native_activity_decoder import op,push
from test_native_activity_realtime import encode_native,notice


def templates():
    source=Path(__file__).resolve().parents[3].joinpath('docs-local/ios-activity-progress-retest-real-20261030/evidence')
    # 这份证据只在维护者本机存在（docs-local 不入库）；CI 与干净检出应跳过而不是报错。
    if not (source/'payloads.bin').is_file():
        raise SkipTest('local-device-fixture: ios-activity-progress-retest-real-20261030')
    rows=[]
    with native.Decoder(3040,on_row=lambda r:rows.append(copy.deepcopy(r))) as decoder,(source/'payloads.bin').open('rb') as stream:
        for line in (source/'payloads.jsonl').read_bytes().splitlines():
            entry=json.loads(line)
            if entry['kind']!='data':continue
            ref=entry['raw_ref'];stream.seek(ref['offset']);blob=stream.read(ref['length'])
            if not blob.startswith(b'bplist'):decoder.feed(blob,entry['seq'])
            mains=[r for r in rows if r['table']=='os-signpost' and dict(zip(r['columns'],r['values'])).get('name',b'').startswith(b'PresentedFrameStats')]
            if len(mains)>=2:
                times={r['values'][r['columns'].index('time')] for r in mains[:2]}
                frame_rows=[r for r in rows if r['values'][r['columns'].index('time')] in times]
                if len(frame_rows)>=56:
                    metadata=next((r for r in rows if r['table']=='os-signpost' and dict(zip(r['columns'],r['values'])).get('name',b'').startswith(b'CAMetalLayerMetadata')),None)
                    if metadata is not None:return frame_rows[:56],metadata
    raise AssertionError('Missing recorded template rows')


class ContinuousData:
    def __init__(self):
        self.rows,self.metadata=templates();self.main=self.rows[0]['columns']
        self.arg=next(r['columns'] for r in self.rows if r['table']=='os-signpost-arg')
        self.times=sorted({r['values'][r['columns'].index('time')] for r in self.rows},key=lambda b:int.from_bytes(b,'little'))
        self.schema=b''
        for name,columns in [('os-signpost',self.main),('os-signpost-arg',self.arg)]:
            self.schema+=op(0x68)*2+push(name.encode()+b'\0')[0]+b''.join(push(c.encode()+b'\0')[0] for c in columns)+op(0x69,len(columns))+op(1)

    def packet(self,index,*,no_frames=False,padding_noops=60000):
        body=(self.schema if index==0 and not no_frames else b'')
        rows=([self.metadata] if index==0 else [])+self.rows
        if not no_frames:
            for original in rows:
                row=copy.deepcopy(original);columns=row['columns'];values=row['values']
                old=values[columns.index('time')]
                end=old==self.times[-1]
                values[columns.index('time')]=(1000000000000+index*24000000+(23999999 if end else 0)).to_bytes(8,'little')
                body+=b''.join(encode_native(v) for v in values)+op(2,0 if row['table']=='os-signpost' else 1)
        body+=op(5)*padding_noops  # Stateless protocol noop, not a VM reset or new table.
        return [body[i:i+96*1024] for i in range(0,len(body),96*1024)]


class LongDvt(DynamicDvt):
    def __init__(self,data,*,interval=.1,count=180,stop=None,no_frames=False,disconnect_at=None):
        super().__init__(b'');self.data=data;self.interval=interval;self.count=count;self.stop=stop
        self.no_frames=no_frames;self.disconnect_at=disconnect_at

    async def frames_on(self,code):
        self.wire(code,notice({'mach_continuous':1000000000000,'since1970':1793676135.,'numerator':125,'denominator':3}))
        origin=asyncio.get_running_loop().time()
        for i in range(self.count):
            if self.dtx._channels.get(code) is None:return
            await asyncio.sleep(max(0,origin+i*self.interval-asyncio.get_running_loop().time()))
            if self.dtx._channels.get(code) is None:return
            if self.disconnect_at==i:self.dtx._reader.feed_eof();return
            for blob in self.data.packet(i,no_frames=self.no_frames):self.wire(code,blob,data=True)
        if self.stop is not None:
            await asyncio.sleep(.25);self.stop.set()


def configuration(output):
    return {'profile':'long_180s','execute':True,'allow_all_process':True,'review':'offline-long-continuous-20261103',
        'app_id':'com.synthetic.frames','pid':3040,'output':str(output),'transport':{'kind':'usb','serial':'forbidden-offline'},'synthetic':True}


async def binding():return {'pid':3040,'instance_key':'synthetic-instance','source':'offline fixture'}
