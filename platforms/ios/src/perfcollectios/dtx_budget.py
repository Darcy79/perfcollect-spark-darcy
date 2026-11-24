"""Worker-local guards for SDK 11.32.0 DTX framing, queues and transaction work.

These bound wire/queue work, not total Python object RAM or remote device resources.
"""
import asyncio
import time
import weakref
from functools import wraps
from .failure_evidence import exception_evidence
from .transport import TransportError
from .capacity import DEFAULT_CAPACITY
from .stream_limits import MAX_SESSION_WIRE_BYTES,MAX_SESSION_FRAGMENTS

MAX_MESSAGE = 256 * 1024
MAX_HEADER = 256
MAX_FRAGMENTS = 64
MAX_ASSEMBLIES = 4
MAX_ASSEMBLY_BYTES = 512 * 1024
MAX_QUEUE = 8
MAX_QUEUE_WAIT_S = .25
COREPROFILE_DRAIN_TIMEOUT_S = 1.0
COREPROFILE_IDENTIFIER = 'com.apple.instruments.server.services.coreprofilesessiontap'
MAX_CHANNELS = 8
MAX_PENDING_REPLIES = 16
# Continuous Sysmon is a full process snapshot/batch, not an Activity VM
# packet. A separate 4MiB aggregate accommodates one 2MiB Sysmon message,
# one 1MiB Activity message and 1MiB of other interleaved wire work.
# Every fragment and all other sources keep their old message bounds.
CONTINUOUS_SYSMON_MESSAGE_BYTES = 2 * 1024 * 1024
CONTINUOUS_COREPROFILE_MESSAGE_BYTES = 2 * 1024 * 1024
CONTINUOUS_ASSEMBLY_BYTES = 4 * 1024 * 1024
# The SDK retains discovery and schema channels until the provider closes.
# Full selected-target path: ctrl + discovery(info/control) + validator(info)
# + Sysmon schema(info) + four measurement services = nine registered channels.
CONTINUOUS_CHANNEL_ROLES = {
    'ctrl': ('control', 1),
    'com.apple.instruments.server.services.deviceinfo': ('metadata', 3),
    'com.apple.instruments.server.services.processcontrol': ('discovery_process', 1),
    'com.apple.instruments.server.services.sysmontap': ('sysmon', 1),
    'com.apple.instruments.server.services.activitytracetap': ('app_frames', 1),
    'com.apple.instruments.server.services.graphics.opengl': ('graphics', 1),
    'com.apple.xcode.debug-gauge-data-providers.NetworkStatistics': ('network', 1),
}
MAX_TRANSACTION_BYTES = 8 * 1024 * 1024
MAX_TRANSACTION_FRAGMENTS = 512


class BudgetState:
    def __init__(self):
        self.capacity = DEFAULT_CAPACITY
        self.error = None
        self.failed = asyncio.Event()
        self.wire_bytes = 0
        self.fragments = 0
        self.diagnostics = []
        self.diagnostics_omitted = 0
        self.relay_diagnostics = []
        self.relay_diagnostics_omitted = 0
        self.dispatch_yields = 0
        self.rejection = None
        self.queue_waits = 0
        self.queue_wait_completions = 0
        self.coreprofile_isolation = False
        self.frame_drain_waits = self.frame_drain_completions = 0
        self.stream_session=False; self.progress_wire_bytes=0; self.progress_fragments=0; self.durable_progress=0
        self.transport_profile = 'legacy'
        self.channel_roles = CONTINUOUS_CHANNEL_ROLES
        self.transport_peaks = {'message_bytes': 0, 'registered_channels': 0, 'pending_replies': 0}
        self.channel_topology = []

    def select_transport_profile(self, profile, *, coreprofile=False):
        if profile != 'continuous_metrics_v1':
            raise ValueError('Unsupported explicit DTX transport profile')
        self.transport_profile = profile
        self.coreprofile_isolation = coreprofile
        self.channel_roles = CONTINUOUS_CHANNEL_ROLES
        if coreprofile:
            self.channel_roles = dict(self.channel_roles)
            del self.channel_roles['com.apple.instruments.server.services.activitytracetap']
            self.channel_roles['com.apple.instruments.server.services.coreprofilesessiontap'] = ('coreprofile', 1)

    def bind_connection(self, connection):
        reader=getattr(connection,'_reader',None)
        if reader is None or not isinstance(getattr(connection,'_channels',None),dict):return False
        reader._perfcollect_budget_connection=(weakref.ref(self),weakref.ref(connection))
        return True

    def stream_connection(self, stream):
        binding=getattr(stream,'_perfcollect_budget_connection',None)
        return binding[1]() if binding is not None and binding[0]() is self else None

    def message_origin(self, connection, fragment):
        wire=getattr(fragment,'channel_code',None);conversation=getattr(fragment,'conversation_index',None)
        code=(-wire if conversation is not None and conversation%2==0 else wire) if type(wire) is int else None
        channel=getattr(connection,'_channels',{}).get(code)
        role=self.channel_roles.get(getattr(channel,'identifier',None),('unreviewed',0))[0]
        retired=(conversation==0 and code in getattr(connection,'_perfcollect_retired_coreprofile',{}))
        if retired:role='coreprofile'
        return {'wire_channel_code':wire,'registered_channel_code':code,'channel_role':role,
            'conversation_index':conversation,'registry_bound':channel is not None,'retired_coreprofile':retired,
            'attribution':'registered wire channel; not the observing source'}

    def message_limit(self, connection, fragment):
        origin=self.message_origin(connection,fragment)
        if (self.transport_profile=='continuous_metrics_v1' and (origin['registry_bound'] or origin['retired_coreprofile']) and
            origin['conversation_index']==0 and
            type(origin['wire_channel_code']) is int and origin['wire_channel_code']<0):
            if origin['channel_role']=='sysmon':return CONTINUOUS_SYSMON_MESSAGE_BYTES
            if origin['channel_role']=='coreprofile':return CONTINUOUS_COREPROFILE_MESSAGE_BYTES
        return self.capacity.message

    def maximum_wire_message(self):
        return max(self.capacity.message,CONTINUOUS_SYSMON_MESSAGE_BYTES) if self.transport_profile=='continuous_metrics_v1' else self.capacity.message

    def transport_limits(self):
        continuous = self.transport_profile == 'continuous_metrics_v1'
        coreprofile = any(role=='coreprofile' for role,_ in self.channel_roles.values())
        return {'profile': self.transport_profile,
                'registered_channels': sum(row[1] for row in self.channel_roles.values()) if continuous else MAX_CHANNELS,
                'pending_replies': MAX_PENDING_REPLIES, 'message_bytes': self.capacity.message,
                'channel_role_limits': {role: limit for role, limit in self.channel_roles.values()} if continuous else None,
                'sysmon_notification_message_bytes':CONTINUOUS_SYSMON_MESSAGE_BYTES if continuous else self.capacity.message,
                'SDK_maximum_message_bytes':self.maximum_wire_message(),
                'fragment_bytes':self.capacity.fragment,'aggregate_assembly_bytes':self.capacity.assembly,
                'active_assembly_limit':MAX_ASSEMBLIES,
                'message_bytes_semantics':'default limit; only reviewed bound source notifications use overrides',
                **({'coreprofile_notification_message_bytes':CONTINUOUS_COREPROFILE_MESSAGE_BYTES} if coreprofile else {})}

    def check_message(self, connection, raw, fragment=None):
        values = {'message_bytes': len(raw), 'registered_channels': len(connection._channels),
                  'pending_replies': len(connection._pending_replies)}
        limits = self.transport_limits()
        limits['message_bytes']=self.message_limit(connection,fragment)
        for key, value in values.items():
            self.transport_peaks[key] = max(self.transport_peaks[key], value)
        # Bound even rejection metadata. Never include decoded payloads or
        # unrecognized remote identifiers in this diagnostic.
        topology = []
        counts = {}
        for index, (code, channel) in enumerate(connection._channels.items()):
            if index == limits['registered_channels'] + 1:
                break
            role, _ = self.channel_roles.get(channel.identifier, ('unreviewed', 0))
            counts[role] = counts.get(role, 0) + 1
            topology.append({'code': code, 'role': role, 'closed': bool(channel._closed)})
        self.channel_topology = topology
        failed = [{'gate': 'dtx_' + key, 'observed': value, 'limit': limits[key]}
                  for key, value in values.items() if value > limits[key]]
        if self.transport_profile == 'continuous_metrics_v1':
            quotas = limits['channel_role_limits']
            failed.extend({'gate': 'dtx_channel_role', 'role': role, 'observed': count,
                           'limit': quotas.get(role, 0)} for role, count in counts.items() if count > quotas.get(role, 0))
        if failed:
            raise self.reject('DTX ' + failed[0]['gate'] + ' budget exceeded',
                              {'gate': failed[0]['gate'], 'failed_checks': failed,
                               'observed': values, 'limits': limits, 'channels': topology,
                               'origin':self.message_origin(connection,fragment)})

    def check_wire_limits(self, session_bytes, session_fragments):
        checks = [('session_wire_bytes', self.wire_bytes, session_bytes),
                  ('session_fragments', self.fragments, session_fragments),
                  ('progress_wire_bytes', self.progress_wire_bytes, MAX_TRANSACTION_BYTES),
                  ('progress_fragments', self.progress_fragments, MAX_TRANSACTION_FRAGMENTS)]
        failed = [{'gate': 'dtx_' + key, 'observed': value, 'limit': limit}
                  for key, value, limit in checks if value > limit]
        if failed:
            raise self.reject('DTX session/progress quota exceeded',
                              {'gate': failed[0]['gate'], 'failed_checks': failed,
                               'profile': self.transport_profile,
                               'counters': {key: {'observed': value, 'limit': limit} for key, value, limit in checks}})

    def enable_stream(self):
        self.stream_session=True

    def mark_durable_progress(self):
        if self.stream_session:
            self.durable_progress+=1; self.progress_wire_bytes=0; self.progress_fragments=0

    def observe(self, kind, **fields):
        # Worker-local, fixed-count metadata only. Never retain message payloads here.
        if len(self.diagnostics) < 16:
            self.diagnostics.append({"kind": kind, "host_monotonic_ns":time.monotonic_ns(), **fields})
        else:
            self.diagnostics_omitted += 1

    def observe_relay(self, kind, **fields):
        if len(self.relay_diagnostics) == 32:
            self.relay_diagnostics.pop(0)
            self.relay_diagnostics_omitted += 1
        self.relay_diagnostics.append({"kind":kind, "host_monotonic_ns":time.monotonic_ns(), **fields})

    def snapshot(self):
        return {"capacity":self.capacity.describe(), "events": list(self.diagnostics), "events_omitted": self.diagnostics_omitted,
                "transport_budget": {"limits": self.transport_limits(), "peaks": dict(self.transport_peaks),
                                     "last_channels": list(self.channel_topology)},
                "wire_bytes": self.wire_bytes, "fragments": self.fragments,
                "stream_budget":{"enabled":self.stream_session,"session_wire_limit":MAX_SESSION_WIRE_BYTES if self.stream_session else MAX_TRANSACTION_BYTES,
                    "session_fragment_limit":MAX_SESSION_FRAGMENTS if self.stream_session else MAX_TRANSACTION_FRAGMENTS,
                    "progress_wire_bytes":self.progress_wire_bytes,"progress_fragments":self.progress_fragments,
                    "progress_wire_limit":MAX_TRANSACTION_BYTES,"progress_fragment_limit":MAX_TRANSACTION_FRAGMENTS,
                    "durable_progress":self.durable_progress},
                "budget_error": self.error.code if self.error else None,
                "budget_rejection":self.rejection, "dispatch_yields":self.dispatch_yields,
                "coreprofile_queue_policy":"isolated_terminal_gap" if self.coreprofile_isolation else "legacy_bounded_wait",
                "frame_channel_backpressure":{"waits":self.frame_drain_waits,"completed":self.frame_drain_completions,
                                              "wait_cap_s":0 if self.coreprofile_isolation else COREPROFILE_DRAIN_TIMEOUT_S},
                "tap_backpressure":{"waits":self.queue_waits,"completed":self.queue_wait_completions,
                                    "wait_cap_s":MAX_QUEUE_WAIT_S},
                "relay":{"events":list(self.relay_diagnostics), "events_omitted":self.relay_diagnostics_omitted}}

    def reject(self, reason, evidence=None):
        if self.error is None:
            self.rejection = evidence
            self.error = TransportError("budget_exceeded", reason, evidence=evidence)
            self.failed.set()
        return self.error

    def charge(self, size):
        self.fragments += 1
        self.wire_bytes += size
        if self.stream_session:
            self.progress_wire_bytes+=size; self.progress_fragments+=1
            self.check_wire_limits(MAX_SESSION_WIRE_BYTES, MAX_SESSION_FRAGMENTS)
        elif self.fragments > MAX_TRANSACTION_FRAGMENTS or self.wire_bytes > MAX_TRANSACTION_BYTES:
            self.check_wire_limits(MAX_TRANSACTION_BYTES, MAX_TRANSACTION_FRAGMENTS)

    async def guard(self, awaitable):
        task = asyncio.ensure_future(awaitable)
        failed = asyncio.create_task(self.failed.wait())
        try:
            await asyncio.wait((task, failed), return_when=asyncio.FIRST_COMPLETED)
            if task.done() and not task.cancelled() and task.exception() is not None:
                operation_error = task.exception()
                if self.failed.is_set() and operation_error is not self.error:
                    closed_transport = any(cls.__name__ in {"QueueShutDown","ConnectionTerminatedError","NotConnectedError"}
                                           for cls in type(operation_error).__mro__)
                    self.observe("operation_error_and_budget", operation_error_type=type(operation_error).__name__,
                                 budget_error=self.error.code,
                                 precedence=("budget_exception_for_closed_transport" if closed_transport else "operation_exception")+
                                            "; arrival_order_unconfirmed")
                    if closed_transport:
                        self.error.evidence={**(self.error.evidence or {}),
                                             "operation_exception_also_observed":exception_evidence(operation_error)}
                        raise self.error
                return task.result()
            if self.failed.is_set():
                raise self.error
            return await task
        finally:
            for pending in (task, failed):
                if not pending.done(): pending.cancel()
            await asyncio.gather(task, failed, return_exceptions=True)


def queue_evidence(channel, layer, size, message=None):
    task = getattr(channel,"_reader_task",None)
    waiter = getattr(task,"_fut_waiter",None)
    pending = getattr(channel,"_pending_tasks",())
    return {"gate":"dtx_queue", "queue_layer":layer, "limit":MAX_QUEUE, "qsize":size,
            "channel_code":getattr(channel,"code",None),
            "channel_identifier":str(getattr(channel,"identifier","unknown"))[:256],
            "channel_closed":getattr(channel,"_closed",None),
            "pending_handlers":len(pending), "active_handlers":sum(not t.done() for t in pending),
            "dispatcher":{"present":task is not None, "done":task.done() if task else None,
                          "cancelled":task.cancelled() if task else None,
                          "waiting":waiter is not None, "waiter_done":waiter.done() if waiter else None},
            "incoming_identifier":getattr(message,"identifier",None)}


async def bounded_fragment(stream, header_cls, fragment_cls, flags_cls, state, minimum=32):
    raw_header = await stream.readexactly(minimum)
    try:
        header = header_cls.parse(raw_header)
    except Exception as exc:
        state.observe("fragment_header_parse_error", minimum_header_bytes_read=len(raw_header),
                      raw_header_prefix_hex=raw_header[:32].hex(), parser_error_type=type(exc).__name__)
        raise
    observer = getattr(stream, '_perfcollect_fragment_observer', None)
    if observer is not None:
        observer.header(raw_header, header)
    connection=state.stream_connection(stream)
    message_limit=state.message_limit(connection,header)
    evidence = {"gate":"dtx_fragment_header", "minimum_header_bytes_read":len(raw_header),
                "origin":state.message_origin(connection,header),
                "raw_header_prefix_hex":raw_header[:32].hex(),
                "header":{name:getattr(header,name,None) for name in
                          ("magic","header_size","index","count","data_size","identifier",
                           "conversation_index","channel_code","flags")},
                "limits":{"minimum_header_bytes":minimum,"maximum_header_bytes":MAX_HEADER,
                          "maximum_fragments":MAX_FRAGMENTS,"maximum_declared_bytes":message_limit if header.index==0 and header.count>1 else state.capacity.fragment,
                          "minimum_declared_bytes":1},
                "size_semantics":"declared_assembled_message" if header.index==0 and header.count>1 else "fragment_body",
                "header_extension_read":False,"payload_read":False,
                "prior_charged_wire_bytes":state.wire_bytes,"prior_accepted_fragments":state.fragments}
    if not minimum <= header.header_size <= MAX_HEADER or not 1 <= header.count <= MAX_FRAGMENTS or not 0 <= header.index < header.count:
        raise state.reject("DTX header/fragment count exceeds bounds",{**evidence,"failed_check":"header_or_fragment_bounds"})
    declared_limit = message_limit if header.index==0 and header.count>1 else state.capacity.fragment
    if not 1 <= header.data_size <= declared_limit:
        check="zero_declared_size" if header.data_size==0 else "declared_size_above_limit"
        reason=("DTX declared data_size is zero; rejected before payload allocation" if header.data_size==0 else
                f"DTX declared data_size exceeds {declared_limit} byte limit; rejected before payload allocation")
        raise state.reject(reason,{**evidence,"failed_check":check})
    if connection is not None and header.index==0 and header.count>1:
        count=len(connection._fragmenters);buffered=connection._total_buffered
        assembly={"active_messages":count,"buffered_bytes":buffered,
            "incoming_declared_bytes":header.data_size,"message_limit":MAX_ASSEMBLIES,
            "aggregate_byte_limit":state.capacity.assembly}
        if count>=MAX_ASSEMBLIES or buffered+header.data_size>state.capacity.assembly:
            raise state.reject('DTX bounded aggregate reassembly budget exceeded',
                {**evidence,'gate':'dtx_assembly_budget','assembly':assembly,
                 'failed_check':'assembly_count_above_limit' if count>=MAX_ASSEMBLIES else 'assembly_bytes_above_limit'})
    wire_size = header.header_size + (0 if header.index == 0 and header.count > 1 else header.data_size)
    isolated_frame = (state.coreprofile_isolation and evidence['origin']['channel_role'] == 'coreprofile'
                      and header.conversation_index == 0)
    if isolated_frame:
        state.charge(wire_size, progress=False)
    else:
        state.charge(wire_size)
    extension = b''
    if header.header_size > minimum:
        extension = await stream.readexactly(header.header_size - minimum)
    payload = memoryview(b"") if header.index == 0 and header.count > 1 else memoryview(await stream.readexactly(header.data_size))
    observer = getattr(stream, '_perfcollect_fragment_observer', None)
    if observer is not None:
        # Stream-instance observer after bounded read, before SDK reassembly.
        observer.fragment(raw_header, extension, header, payload)
    return fragment_cls(index=header.index, count=header.count, data_size=header.data_size,
                        identifier=header.identifier, conversation_index=header.conversation_index,
                        channel_code=header.channel_code, flags=flags_cls(header.flags), payload=payload)


def _shape_budget(value, limits=DEFAULT_CAPACITY):
    # Avoid building an unbounded JSON string just to test a decoded notification's size.
    nodes, size = 0, 0
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > limits.nodes or depth > 32:
            raise TransportError("budget_exceeded", "DTX decoded object node/depth budget exceeded")
        if isinstance(item, (str, bytes)):
            size += len(item) * (4 if isinstance(item, str) else 1)
        elif isinstance(item, dict):
            if len(item) > limits.nodes: raise TransportError("budget_exceeded", "DTX object map exceeds budget")
            stack.extend((v, depth + 1) for pair in item.items() for v in pair)
        elif isinstance(item, (list, tuple)):
            if len(item) > limits.nodes: raise TransportError("budget_exceeded", "DTX object list exceeds budget")
            stack.extend((v, depth + 1) for v in item)
        elif item is None or type(item) in (int, float, bool):
            size += 16
        else:
            raise TransportError("protocol_error", "Unreviewed decoded DTX notification type")
        if size > limits.decoded:
            raise TransportError("budget_exceeded", "DTX decoded notification exceeds byte estimate")


def configure_dtx_capacity(bindings, state):
    bindings.reader.MAX_BUFFERED_COUNT = MAX_ASSEMBLIES
    bindings.reader.MAX_BUFFERED_SIZE = state.capacity.assembly
    bindings.fragmenter.MAX_MESSAGE_SIZE = state.maximum_wire_message()
    bindings.structs.MAX_MESSAGE_SIZE = state.maximum_wire_message()


def install_dtx_budget(bindings, state):
    """Private hooks are pinned and checked before any device I/O; child process only."""
    required = (bindings.fragment.DTXFragment.read, bindings.channel.DTXChannel._enqueue_message,
                bindings.channel.DTXChannel._shutdown, bindings.tap.TapService.__init__,
                bindings.connection.DTXConnection._process_message,
                bindings.connection.DTXConnection._normalize_reader_exception)
    if not all(callable(hook) for hook in required):
        raise TransportError("unsupported_version", "Reviewed DTX hooks unavailable")
    configure_dtx_capacity(bindings,state)

    normalize = bindings.connection.DTXConnection._normalize_reader_exception
    def observed_reader_exception(exc):
        # The pinned reader catches errors and closes queues instead of propagating them.
        state.observe("reader_exception", error=exception_evidence(exc))
        return normalize(exc)
    bindings.connection.DTXConnection._normalize_reader_exception = staticmethod(observed_reader_exception)

    shutdown = bindings.channel.DTXChannel._shutdown
    def observed_shutdown(channel, reason=""):
        if not getattr(channel, "_closed", False):
            state.observe("channel_shutdown", reason=str(reason)[:512],
                          channel_code=getattr(channel, "code", None),
                          identifier=str(getattr(channel, "identifier", ""))[:256])
        return shutdown(channel, reason)
    bindings.channel.DTXChannel._shutdown = observed_shutdown

    async def read(stream):
        return await bounded_fragment(stream, bindings.structs.DtxFragmentHeader, bindings.fragment.DTXFragment,
                                      bindings.structs.DTXTransportFlags, state, bindings.structs.FRAGMENT_HEADER_MIN_SIZE)
    bindings.fragment.DTXFragment.read = staticmethod(read)
    from pymobiledevice3.dtx.fragment import DTXTransportFlags
    from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
    enqueue = bindings.channel.DTXChannel._enqueue_message
    def bounded_enqueue(channel, message):
        ingress = getattr(channel, '_perfcollect_coreprofile_ingress', None)
        if state.coreprofile_isolation and channel.identifier == COREPROFILE_IDENTIFIER and ingress is not None:
            data = (message.conversation_index == 0 and message.type == DTXMessageType.DATA and
                    DTXTransportFlags.EXPECTS_REPLY not in message.transport_flags)
            accepted = ingress.offer(message, channel._queue.qsize(), MAX_QUEUE, data=data)
            if accepted is None:
                raise state.reject('CoreProfile control reserve exceeded',
                                   queue_evidence(channel,'coreprofile_control',channel._queue.qsize(),message))
            if accepted:
                return enqueue(channel, message)
            return None
        if channel._queue.qsize() >= MAX_QUEUE:
            raise state.reject("DTX channel queue exceeds 8 messages; no silent drop",
                               queue_evidence(channel,"dtx_channel",channel._queue.qsize(),message))
        if sum(not t.done() for t in getattr(channel,"_pending_tasks",())) >= MAX_QUEUE:
            raise state.reject("DTX channel in-flight handlers exceed 8; no unbounded dispatch",
                               queue_evidence(channel,"channel_handlers",channel._queue.qsize(),message))
        return enqueue(channel, message)
    bindings.channel.DTXChannel._enqueue_message = bounded_enqueue

    class BoundedQueue(bindings.queue_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._put_lock = asyncio.Lock()

        async def put(self, item):
            try:
                _shape_budget(item,state.capacity)
            except TransportError as exc:
                if state.error is None:
                    state.error = exc; state.failed.set()
                raise
            # Serialize writers so a newly arriving callback cannot overtake a
            # blocked writer when the consumer frees multiple slots at once.
            # The deadline covers both the FIFO lock and the queue slot; the
            # existing active-handler bound also limits waiting writers.
            waiting = self.full() or self._put_lock.locked() or bool(self._put_lock._waiters)
            if waiting:
                state.queue_waits += 1
            try:
                async with asyncio.timeout(MAX_QUEUE_WAIT_S):
                    async with self._put_lock:
                        await super().put(item)
            except TimeoutError:
                evidence=queue_evidence(getattr(self,"owner_channel",None),"tap_messages",self.qsize())
                evidence["wait_cap_s"]=MAX_QUEUE_WAIT_S
                raise state.reject("Sysmontap queue writer exceeded bounded backpressure deadline; no silent drop",evidence)
            if waiting:
                state.queue_wait_completions += 1
    tap_init = bindings.tap.TapService.__init__
    def init(service, context):
        tap_init(service, context)
        service.messages = BoundedQueue(maxsize=MAX_QUEUE)
        service.messages.owner_channel = getattr(service,"_channel",None)
    bindings.tap.TapService.__init__ = init
    bindings.bounded_queue_cls=BoundedQueue

    process_message = bindings.connection.DTXConnection._process_message
    async def bounded_message(connection, raw, fragment):
        state.check_message(connection, raw, fragment)
        retired = getattr(connection, '_perfcollect_retired_coreprofile', {})
        ingress = retired.get(-fragment.channel_code) if fragment.conversation_index == 0 else None
        if ingress is not None and DTXTransportFlags.EXPECTS_REPLY not in fragment.flags:
            message = DTXMessage.parse(fragment, raw)
            if message.type == DTXMessageType.DATA:
                ingress.discard_after_cancel(message)
                return None
        return await process_message(connection, raw, fragment)
    @wraps(bounded_message)
    async def fair_message(connection, raw, fragment):
        result = await bounded_message(connection, raw, fragment)
        # Buffered readexactly + put_nowait need not suspend at all. Give channel
        # dispatchers, tap consumers, cancellation and budget waiters a turn after
        # each complete message; never wait for an arbitrarily slow consumer.
        state.dispatch_yields += 1
        await asyncio.sleep(0)
        # The standalone diagnostic still requires its legacy lossless prefix.
        # Formal CoreProfile owns its independent FIFO and never enters this wait.
        if not state.coreprofile_isolation and fragment.conversation_index == 0:
            channel = connection._channels.get(-fragment.channel_code)
            if (channel is not None and channel.identifier == COREPROFILE_IDENTIFIER
                    and channel._queue.qsize() >= MAX_QUEUE):
                state.frame_drain_waits += 1
                try:
                    async with asyncio.timeout(COREPROFILE_DRAIN_TIMEOUT_S):
                        while not channel._closed and channel._queue.qsize() > MAX_QUEUE // 2:
                            await asyncio.sleep(.005)
                except TimeoutError:
                    detail = queue_evidence(channel, "dtx_channel", channel._queue.qsize(), fragment)
                    detail["wait_cap_s"] = COREPROFILE_DRAIN_TIMEOUT_S
                    raise state.reject("CoreProfile channel failed to drain within bounded deadline", detail)
                state.frame_drain_completions += 1
        return result
    # Owner-local fences can discard a message before enqueue but still apply this admission check.
    fair_message._perfcollect_check_message = state.check_message
    bindings.connection.DTXConnection._process_message = fair_message
