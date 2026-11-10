"""Finite per-stage workers and bounded timing aggregates for Activity capture."""
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import threading
import time


class StageTimings:
    BINS=(100_000,500_000,1_000_000,5_000_000,10_000_000,25_000_000,50_000_000,100_000_000,250_000_000,1_000_000_000,5_000_000_000)
    def __init__(self):self.lock=threading.Lock();self.stats={};self.slow=[];self.recent_slow=deque(maxlen=16);self.omitted=0
    def observe(self,name,elapsed,*,seq=None,start=None):
        with self.lock:
            if name not in self.stats:
                if len(self.stats)>=48:self.omitted+=1;return
                self.stats[name]={'count':0,'total_ns':0,'max_ns':0,'histogram':[0]*(len(self.BINS)+1)}
            row=self.stats[name];row['count']+=1;row['total_ns']+=elapsed;row['max_ns']=max(row['max_ns'],elapsed)
            index=next((i for i,v in enumerate(self.BINS) if elapsed<=v),len(self.BINS));row['histogram'][index]+=1
            if elapsed>=50_000_000:
                span={'stage':name,'seq':seq,'duration_ns':elapsed,
                    'start_perf_counter_ns':start,'thread':threading.current_thread().name[:64]}
                self.recent_slow.append(span)
                if len(self.slow)<64:self.slow.append(span)
                else:self.omitted+=1
    @contextmanager
    def span(self,name,seq=None):
        start=time.perf_counter_ns()
        try:yield
        finally:self.observe(name,time.perf_counter_ns()-start,seq=seq,start=start)
    def snapshot(self):
        with self.lock:return {'histogram_upper_ns':list(self.BINS),'stages':{k:{**v,'histogram':list(v['histogram'])} for k,v in self.stats.items()},
            'first_slow_spans':list(self.slow),'recent_slow_spans':list(self.recent_slow),'slow_or_stage_records_omitted':self.omitted,'limits':{'stages':48,'slow_spans':64,'recent_slow_spans':16}}


class StageWorker:
    """Exactly one submitted job at a time, no executor work FIFO growth."""
    def __init__(self,name,timings,timeout=5):
        self.name=name;self.timings=timings;self.timeout=timeout;self.future=None
        self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='ios-'+name)
        self.interrupted=False
    async def run(self,fn,*args,seq=None):
        if self.future is not None and not self.future.done():raise RuntimeError(self.name+' previous job unsettled')
        submitted=time.perf_counter_ns()
        def invoke():
            self.timings.observe(self.name+'.job_queue',time.perf_counter_ns()-submitted,seq=seq,start=submitted)
            try:
                with self.timings.span(self.name+'.job',seq):return fn(*args)
            except BaseException as exc:
                if not hasattr(exc,'_probe_observed_perf_ns'):exc._probe_observed_perf_ns=time.perf_counter_ns()
                raise
        self.future=asyncio.get_running_loop().run_in_executor(self.executor,invoke)
        # Retrieve eventual exceptions even after the owning await was cancelled.
        self.future.add_done_callback(lambda f:None if f.cancelled() else f.exception())
        try:return await asyncio.wait_for(asyncio.shield(self.future),self.timeout)
        except TimeoutError:
            self.interrupted=True;raise RuntimeError(self.name+' IO deadline; owned worker must be reaped if unsettled')
        except asyncio.CancelledError:self.interrupted=True;raise
    @property
    def unsettled(self):return self.future is not None and not self.future.done()
    def close(self):self.executor.shutdown(wait=False,cancel_futures=True)
