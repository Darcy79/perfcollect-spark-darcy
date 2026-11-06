"""Default describe. --execute is a new, single-run permission gate for M1 or reviewed M2."""
import argparse
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]


class FileStopEvent(threading.Event):
    """Probe-owned manual-stop signal; external caller may create output/stop.requested."""
    def __init__(self, path):
        super().__init__()
        self.path=Path(path)

    def is_set(self):
        return super().is_set() or self.path.exists()


def load_json(path, maximum):
    with Path(path).open('rb') as stream:
        raw = stream.read(maximum+1)
    if len(raw) > maximum:
        raise ValueError('Input metadata file too large')
    def reject_constant(value):
        raise ValueError('Nonfinite JSON constant: ' + value)
    return json.loads(raw, parse_constant=reject_constant)


def write_json(path, value):
    from perfcollectios.frame_trace_source import encode_json
    with path.open('xb') as stream:
        stream.write(encode_json(value))
        stream.flush()
        os.fsync(stream.fileno())


async def device_run(args, stop):
    from perfcollectios.frame_trace_source import FrameTraceSource, Limits, bounded, error_record, verify_sdk_contract
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.rsd_route import version_route, validate_rsd
    from perfcollectios.transport import TransportError
    # SDK source verification and DTX guards installed only inside this isolated process.
    contract = verify_sdk_contract()
    sdk = PmdDvtSDK()
    # Explicit standalone wire envelope; production capacities remain untouched.
    sdk.budget.capacity = replace(sdk.budget.capacity, message=8*1024**2+65536,
                                  fragment=128*1024, assembly=16*1024**2)
    from perfcollectios.dtx_budget import configure_dtx_capacity
    configure_dtx_capacity(sdk.dtx_bindings, sdk.budget)
    sdk.budget.enable_stream()
    def charge(size):
        sdk.budget.fragments += 1
        sdk.budget.wire_bytes += size
        if sdk.budget.fragments > 16384 or sdk.budget.wire_bytes > 128*1024**2:
            raise sdk.budget.reject('Standalone trace DTX session quota exceeded')
    sdk.budget.charge = charge
    resources, cleanup, unsettled = [], [], []
    source = None
    result = None
    code = 1
    connection_started = time.monotonic_ns()
    cpu_started = time.process_time_ns()

    async def call(awaitable, stage, timeout=4):
        return await bounded(sdk.budget.guard(awaitable), timeout, stage=stage, unsettled=unsettled)

    try:
        client = await call(sdk.connect(serial=args.device, connection_type='USB', autopair=False, pair_timeout=0), 'usb_connect')
        resources.append(('lockdown_close', client.close, 1.25))
        if client.udid != args.device or getattr(getattr(client.service, 'mux_device', None), 'connection_type', None) != 'USB':
            raise TransportError('device_unavailable', 'Selected USB identity mismatch')
        if client.paired is not True:
            raise TransportError('unauthorized', 'Existing trusted pairing required')
        if await call(client.get_developer_mode_status(), 'developer_mode') is not True:
            raise TransportError('permission_denied', 'Developer Mode must already be enabled')
        provider = client
        route = version_route(client.all_values, 'auto')
        if route['route'] == 'windows_usb_rsd_coredevice':
            owner = sdk.rsd_owner(client)
            resources.append(('owned_rsd_close', owner.aclose, 2))
            provider = await call(owner.aopen(), 'rsd_open', 8)
            validate_rsd(provider, args.device, client.all_values)
        dvt = sdk.dvt(provider)
        dvt._perfcollect_frame_budget=sdk.budget
        resources.append(('dvt_close', dvt.close, 1))
        await call(dvt.connect(), 'dvt_open')
        limits = Limits(duration_s=args.duration)
        source = FrameTraceSource(dvt, args.output/'evidence', app_id=args.app, pid=args.pid, mode=args.mode,
                                  filters=args.filter_rows, review=args.filter_review,
                                  limits=limits, markers=args.marker_rows)
        # Reference file is a separate stream of durable consumer admissions, not frames.
        with (args.output/'consumer-acks.jsonl').open('xb') as stream:
            async def consume(ref):
                from perfcollectios.frame_trace_source import encode_json
                stream.write(encode_json(ref)); stream.flush(); os.fsync(stream.fileno())
                print(json.dumps({'event': 'chunk_persisted', **ref}), flush=True)
                return {'durable': True}
            result = await source.run(consume, stop)
        code = 0 if result['status'] in ('complete', 'cancelled') else 1
    except BaseException as exc:
        result = {'status': 'failed', 'first_error': error_record(exc, 'probe_connection_or_source'),
                  'execution': 'device_capture'}
        code = 1
        write_connection_failure(args, result['first_error'])
    finally:
        for name, close, timeout in reversed(resources):
            item = {'action': name, 'timeout_s': timeout}
            try:
                await bounded(close(), timeout, stage=name, unsettled=unsettled)
                item['status'] = 'local_call_returned'
            except BaseException as exc:
                item.update(status='failed', error=error_record(exc, name))
                code = 1
            cleanup.append(item)
        write_json(args.output/'connection-report.json', {'result': result, 'cleanup': cleanup,
            'remote_cleanup': 'unknown', 'unsettled_tasks': unsettled, 'sdk_contract': contract,
            'wire_budget': sdk.budget.snapshot(), 'host_elapsed_ns': time.monotonic_ns()-connection_started,
            'host_cpu_time_ns': time.process_time_ns()-cpu_started,
            'measurement_scope': 'connection/source/close in child; not phone overhead; excludes SDK import'})
    return code


def write_connection_failure(args, first_error):
    """Keep the fixed v1 shape even when no DVT/source was acquired."""
    from perfcollectios.frame_trace_source import SCHEMA, SOURCE_VERSION, SDK_VERSION
    import hashlib
    output=args.output/'evidence'
    if (output/'manifest.json').exists():
        return  # Preserve original source first error/prefix, never overwrite it.
    output.mkdir(exist_ok=True)
    for name, value in [('trace-codes.json', {'schema':'frame-trace-codes-v1','entries':[],'availability':'not_observed'}),
                        ('time-config.json', {'schema':'frame-trace-time-config-v1','native_config':None,'reason':'connection failed'}),
                        ('process-map.json', {'schema':'frame-trace-process-map-v1','snapshots':[],'covers_entire_capture_window':False})]:
        if not (output/name).exists(): write_json(output/name,value)
    for name in ('trace.bin','chunks.jsonl'):
        if not (output/name).exists():
            with (output/name).open('xb') as stream:
                stream.flush();os.fsync(stream.fileno())
    now=time.monotonic_ns()
    files=[{'file':p.name,'bytes':p.stat().st_size,'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
           for p in sorted(output.iterdir()) if p.is_file()]
    write_json(output/'manifest.json',{'schema':SCHEMA,'source_version':SOURCE_VERSION,'sdk_version':SDK_VERSION,
        'execution':'device_capture','mode':args.mode,'status':'failed','first_error':first_error,
        'termination_reason':first_error['code'],'target':{'app_id':args.app,'pid':args.pid,'process_instance':None,'reason':'connection not established'},
        'sample_callstacks':False,'filters':args.filter_rows,'filter_review':args.filter_review,
        'complete':False,'truncated':False,'event_loss':{'status':'unknown','count':None,'reason':'not observed'},
        'host_start_monotonic_ns':now,'host_end_monotonic_ns':now,'observed_duration_ns':0,
        'host_overhead':{'scope':'No source run; see connection-report/process diagnostics','cpu_time_ns':None,'peak_memory':None},
        'chunks':0,'bytes':0,'consumer_acknowledged_chunks':0,'attribution_usable':False,'files':files})


def run_owned_process(command, output, *, timeout=45):
    """Real process ownership: keep Runner alive for ignored cancellation, then reap."""
    output = Path(output)
    job = None
    started=time.monotonic()
    with (output/'child.stdout.log').open('xb') as stdout, (output/'child.stderr.log').open('xb') as stderr:
        # Windows venv python.exe can redirect to a descendant interpreter.
        # Assign the SUSPENDED launcher to our kill-on-close Job before it can spawn.
        child = subprocess.Popen(command, stdout=stdout, stderr=stderr,
                                 creationflags=(subprocess.CREATE_NO_WINDOW | 0x4) if os.name == 'nt' else 0)
        try:
            if os.name == 'nt':
                job = WindowsJob(child)
            code = child.wait(timeout=timeout)
            report = {'status': 'exited', 'returncode': code, 'pid': child.pid}
        except KeyboardInterrupt:
            # A file signal works with CREATE_NO_WINDOW and the venv redirector.
            with (output/'stop.requested').open('ab') as stream:
                stream.flush();os.fsync(stream.fileno())
            grace=min(10,max(0,timeout-(time.monotonic()-started)))
            try:
                code=child.wait(timeout=grace)
                report={'status':'exited','returncode':code,'pid':child.pid,'manual_stop_requested':True}
            except (subprocess.TimeoutExpired,KeyboardInterrupt):
                if job is not None: job.terminate()
                else: child.kill()
                child.wait(timeout=5)
                code=1
                report={'status':'forced_reap','code':'cancelled','reason':'manual_stop_cleanup_deadline',
                        'pid':child.pid,'returncode':child.returncode,'remote_cleanup':'unknown'}
        except subprocess.TimeoutExpired as exc:
            if job is not None:
                job.terminate()
            else:
                child.kill()
            child.wait(timeout=5)
            code = 1
            report = {'status': 'forced_reap', 'code': 'timeout', 'reason': type(exc).__name__,
                      'pid': child.pid, 'returncode': child.returncode, 'remote_cleanup': 'unknown',
                      'prefix_policy': 'Existing evidence/manifest retained; process status is additional, never overwrites first source error'}
        except BaseException:
            child.kill()
            child.wait(timeout=5)
            raise
        finally:
            if job is not None:
                job.close()
    write_json(output/'process.json', report)
    if report['status']=='forced_reap':
        finalize_reaped_evidence(output,report)
    return code, report


def finalize_reaped_evidence(output, process):
    """Read back the stopped child's prefix; never invent a source ACK or erase its first error."""
    from perfcollectios.frame_trace_source import encode_json
    import hashlib
    directory=Path(output)/'evidence'
    path=directory/'manifest.json'
    if not path.exists(): return
    manifest=load_json(path,512*1024)
    if manifest.get('status')!='in_progress': return
    offset=0;count=0;index_bytes=0
    trace=directory/'trace.bin';ledger=directory/'chunks.jsonl'
    with trace.open('rb') as binary,ledger.open('rb') as stream:
        for _ in range(4096):
            line=stream.readline(4097)
            if not line: break
            if len(line)>4096 or not line.endswith(b'\n'): break
            try:
                ref=json.loads(line)
                if ref['seq']!=count or ref['offset']!=offset or type(ref['length']) is not int \
                        or not 0<=ref['length']<=8*1024**2: break
                block=binary.read(ref['length'])
                if len(block)!=ref['length'] or hashlib.sha256(block).hexdigest()!=ref['sha256']: break
            except (ValueError,KeyError,TypeError): break
            offset+=ref['length'];count+=1;index_bytes+=len(line)
    now=time.monotonic_ns()
    first=manifest.get('first_error') or {'code':process['code'],'stage':'owner_process_reap',
                                         'reason':process['reason']}
    manifest.update(status='cancelled' if process['code']=='cancelled' else 'failed',first_error=first,
        termination_reason=first['code'],complete=False,truncated=False,chunks=count,bytes=offset,
        consumer_acknowledged_chunks=None,consumer_ack_reason='Source process was reaped before final counter settlement; not inferred from persisted references',
        unindexed_trace_tail_bytes=trace.stat().st_size-offset,
        unindexed_chunks_tail_bytes=ledger.stat().st_size-index_bytes,
        host_end_monotonic_ns=now,observed_duration_ns=now-manifest['host_start_monotonic_ns'],
        host_overhead={'elapsed_ns':now-manifest['host_start_monotonic_ns'],'cpu_time_ns':None,'peak_memory':None,
                       'scope':'Owner readback after hard reap; child CPU/peak counters not available'},
        owner_recovery={'status':'readback_validated_prefix','process':process,'source_final_counters':'unknown'},
        remote_cleanup='unknown')
    manifest['files']=[]
    for file in sorted(directory.iterdir()):
        if file.name=='manifest.json' or not file.is_file(): continue
        h=hashlib.sha256()
        with file.open('rb') as stream:
            for block in iter(lambda:stream.read(65536),b''): h.update(block)
        manifest['files'].append({'file':file.name,'bytes':file.stat().st_size,'sha256':h.hexdigest()})
    pending=path.with_suffix('.owner-pending')
    with pending.open('xb') as stream:
        stream.write(encode_json(manifest));stream.flush();os.fsync(stream.fileno())
    os.replace(pending,path)


class WindowsJob:
    """Private probe process-tree owner. Uses documented Job/Toolhelp/thread Win32 APIs."""
    def __init__(self, process):
        import ctypes as c
        from ctypes import wintypes as w
        self.c = c
        k = self.k = c.WinDLL('kernel32', use_last_error=True)

        class IO(c.Structure):
            _fields_ = [(n, c.c_ulonglong) for n in ('ReadOperationCount','WriteOperationCount','OtherOperationCount',
                        'ReadTransferCount','WriteTransferCount','OtherTransferCount')]
        class Basic(c.Structure):
            _fields_ = [('PerProcessUserTimeLimit',c.c_longlong),('PerJobUserTimeLimit',c.c_longlong),
                        ('LimitFlags',w.DWORD),('MinimumWorkingSetSize',c.c_size_t),('MaximumWorkingSetSize',c.c_size_t),
                        ('ActiveProcessLimit',w.DWORD),('Affinity',c.c_size_t),('PriorityClass',w.DWORD),('SchedulingClass',w.DWORD)]
        class Extended(c.Structure):
            _fields_ = [('BasicLimitInformation',Basic),('IoInfo',IO),('ProcessMemoryLimit',c.c_size_t),
                        ('JobMemoryLimit',c.c_size_t),('PeakProcessMemoryUsed',c.c_size_t),('PeakJobMemoryUsed',c.c_size_t)]
        class Thread(c.Structure):
            _fields_ = [('dwSize',w.DWORD),('cntUsage',w.DWORD),('th32ThreadID',w.DWORD),
                        ('th32OwnerProcessID',w.DWORD),('tpBasePri',w.LONG),('tpDeltaPri',w.LONG),('dwFlags',w.DWORD)]
        class Accounting(c.Structure):
            _fields_ = [(n,c.c_longlong) for n in ('TotalUserTime','TotalKernelTime','ThisPeriodTotalUserTime','ThisPeriodTotalKernelTime')] + [
                (n,w.DWORD) for n in ('TotalPageFaultCount','TotalProcesses','ActiveProcesses','TotalTerminatedProcesses')]
        self.Accounting = Accounting
        k.CreateJobObjectW.argtypes=[c.c_void_p,w.LPCWSTR]; k.CreateJobObjectW.restype=w.HANDLE
        k.SetInformationJobObject.argtypes=[w.HANDLE,c.c_int,c.c_void_p,w.DWORD]
        k.AssignProcessToJobObject.argtypes=[w.HANDLE,w.HANDLE]
        k.TerminateJobObject.argtypes=[w.HANDLE,w.UINT]
        k.QueryInformationJobObject.argtypes=[w.HANDLE,c.c_int,c.c_void_p,w.DWORD,c.c_void_p]
        k.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD]; k.OpenProcess.restype=w.HANDLE
        k.IsProcessInJob.argtypes=[w.HANDLE,w.HANDLE,c.POINTER(w.BOOL)]
        k.WaitForSingleObject.argtypes=[w.HANDLE,w.DWORD]; k.WaitForSingleObject.restype=w.DWORD
        k.CloseHandle.argtypes=[w.HANDLE]
        k.CreateToolhelp32Snapshot.argtypes=[w.DWORD,w.DWORD]; k.CreateToolhelp32Snapshot.restype=w.HANDLE
        k.Thread32First.argtypes=[w.HANDLE,c.POINTER(Thread)]; k.Thread32Next.argtypes=[w.HANDLE,c.POINTER(Thread)]
        k.OpenThread.argtypes=[w.DWORD,w.BOOL,w.DWORD]; k.OpenThread.restype=w.HANDLE
        k.ResumeThread.argtypes=[w.HANDLE]; k.ResumeThread.restype=w.DWORD
        self.handle=k.CreateJobObjectW(None,None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        try:
            limits=Extended();limits.BasicLimitInformation.LimitFlags=0x2000  # KILL_ON_JOB_CLOSE
            if not k.SetInformationJobObject(self.handle,9,c.byref(limits),c.sizeof(limits)):
                raise c.WinError(c.get_last_error())
            if not k.AssignProcessToJobObject(self.handle,w.HANDLE(int(process._handle))):
                raise c.WinError(c.get_last_error())
            snapshot=k.CreateToolhelp32Snapshot(4,0)  # TH32CS_SNAPTHREAD
            if snapshot==c.c_void_p(-1).value:
                raise c.WinError(c.get_last_error())
            resumed=0
            try:
                row=Thread();row.dwSize=c.sizeof(row)
                found=k.Thread32First(snapshot,c.byref(row))
                while found:
                    if row.th32OwnerProcessID==process.pid:
                        thread=k.OpenThread(2,False,row.th32ThreadID)  # THREAD_SUSPEND_RESUME
                        if not thread:
                            raise c.WinError(c.get_last_error())
                        try:
                            if k.ResumeThread(thread)==0xffffffff:
                                raise c.WinError(c.get_last_error())
                            resumed+=1
                        finally:
                            k.CloseHandle(thread)
                    found=k.Thread32Next(snapshot,c.byref(row))
                if resumed==0:
                    raise OSError('Suspended child has no resumable thread')
            finally:
                k.CloseHandle(snapshot)
        except BaseException:
            k.TerminateJobObject(self.handle,1)
            self.close()
            raise

    def terminate(self):
        # ActiveProcesses can reach zero before a venv descendant's termination
        # and log-handle release have settled. Pin owned process objects before
        # termination and wait for their signalled state, not only the launcher.
        c,k=self.c,self.k
        from ctypes import wintypes as w
        class IDs(c.Structure):
            _fields_=[('assigned',w.DWORD),('count',w.DWORD),('ids',c.c_size_t*4096)]
        ids=IDs();handles=[];deadline=time.monotonic()+5
        try:
            if not k.QueryInformationJobObject(self.handle,3,c.byref(ids),c.sizeof(ids),None):
                raise c.WinError(c.get_last_error())
            if ids.count>4096:raise RuntimeError('Owned job process budget exceeded')
            for pid in ids.ids[:ids.count]:
                handle=k.OpenProcess(0x100000|0x1000,False,pid)  # SYNCHRONIZE / QUERY_LIMITED_INFORMATION
                if not handle:
                    if c.get_last_error()==87:continue  # Process exited before OpenProcess.
                    raise c.WinError(c.get_last_error())
                inside=w.BOOL()
                if not k.IsProcessInJob(handle,self.handle,c.byref(inside)):
                    error=c.get_last_error();k.CloseHandle(handle);raise c.WinError(error)
                if inside.value:handles.append(handle)
                else:k.CloseHandle(handle)
            if not k.TerminateJobObject(self.handle,1):
                raise self.c.WinError(self.c.get_last_error())
            for handle in handles:
                remaining=max(0,int((deadline-time.monotonic())*1000))
                status=k.WaitForSingleObject(handle,remaining)
                if status==0xffffffff:raise c.WinError(c.get_last_error())
                if status!=0:raise TimeoutError('Owned Windows descendant did not signal exit')
            while True:
                info=self.Accounting()
                if not k.QueryInformationJobObject(self.handle,1,c.byref(info),c.sizeof(info),None):
                    raise c.WinError(c.get_last_error())
                if info.ActiveProcesses==0:return
                if time.monotonic()>=deadline:raise TimeoutError('Owned Windows process tree did not settle')
                time.sleep(.01)
        finally:
            for handle in handles:k.CloseHandle(handle)

    def close(self):
        if self.handle:
            self.k.CloseHandle(self.handle)
            self.handle=None


def main(argv=None):
    sys.path.insert(0, str(ROOT/'src'))
    from perfcollectios.frame_trace_source import describe, validate_filters, Limits
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('describe', 'mapping_only', 'capture'), default='describe')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--device')
    parser.add_argument('--app')
    parser.add_argument('--pid', type=int)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--duration', type=float, default=10)
    parser.add_argument('--filters', type=Path, help='Reviewed JSON array: [{class:int,subclass:int,reason:str}]')
    parser.add_argument('--filter-review', help='Human review reference; never auto-expand filters')
    parser.add_argument('--markers', type=Path, help='Explicit manual scene markers, host monotonic timestamps only')
    parser.add_argument('--mark', help='Manual label at child startup; not device-time alignment')
    parser.add_argument('--_child', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.execute:
        print(json.dumps(describe(), indent=2))
        return 0
    if args.mode == 'describe' or not args.device or not args.app or not args.pid or not args.output:
        parser.error('--execute requires mapping_only/capture, device/app/pid and fresh output')
    try:
        Limits(duration_s=args.duration)
        if args.pid <= 0 or args.pid >= 2**31:
            raise ValueError('PID outside range')
        args.filter_rows = load_json(args.filters, 64*1024) if args.filters else None
        if args.mode == 'capture':
            validate_filters(args.filter_rows)
            if not args.filter_review or len(args.filter_review) > 2048:
                raise ValueError('capture requires bounded filter-review reference')
        elif args.filters or args.filter_review:
            raise ValueError('mapping_only must not request trace filters')
        args.marker_rows = load_json(args.markers, 64*1024) if args.markers else None
        if args.marker_rows is not None:
            if type(args.marker_rows) is not dict or args.marker_rows.get('source') != 'manual' \
                    or type(args.marker_rows.get('markers')) is not list or len(args.marker_rows['markers']) > 64:
                raise ValueError('markers need source=manual, at most64 markers')
            for row in args.marker_rows['markers']:
                if type(row) is not dict or type(row.get('host_monotonic_ns')) is not int \
                        or row['host_monotonic_ns'] < 0 or type(row.get('label')) is not str or len(row['label']) > 1024:
                    raise ValueError('invalid manual marker')
        if args.mark is not None and (not args.mark.strip() or len(args.mark) > 1024 or args.markers):
            raise ValueError('mark must be bounded label; choose mark or markers')
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    args.output = args.output.resolve()
    if args._child:
        if os.name == 'nt':
            import ctypes
            ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        if args.mark:
            args.marker_rows = {'source': 'manual', 'clock_domain': 'host.monotonic',
                               'markers': [{'label': args.mark, 'host_monotonic_ns': time.monotonic_ns()}],
                               'device_time_alignment': 'unknown'}
        stop = FileStopEvent(args.output/'stop.requested')
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        try:
            return asyncio.run(device_run(args, stop))
        except BaseException as exc:
            from perfcollectios.frame_trace_source import error_record
            failure=error_record(exc,'child_initialization_or_runner')
            write_connection_failure(args,failure)
            if not (args.output/'connection-report.json').exists():
                write_json(args.output/'connection-report.json',{'status':'failed','first_error':failure,'remote_cleanup':'unknown'})
            return 1
    args.output.mkdir(exist_ok=False)
    # Source writes fixed v1 files in output/evidence. Parent diagnostics remain outside it.
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '--_child']
    command.extend(sys.argv[1:] if argv is None else argv)
    code, report = run_owned_process(command, args.output)
    if code and not (args.output/'evidence/manifest.json').exists():
        write_connection_failure(args,{'code':report.get('code','worker_failed'),'reason':report.get('reason','Child exited before evidence initialization')})
    print(json.dumps({'output': str(args.output), **report}))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
