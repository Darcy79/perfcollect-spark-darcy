"""RSD control-frame/reassembly and userspace relay bounds, worker-local only."""
from .transport import TransportError
from .dtx_budget import MAX_MESSAGE


def install_rsd_close(rsd_class):
    async def close(rsd):
        errors = []
        try:
            if rsd.lockdown is not None:
                try: await rsd.lockdown.close()
                except BaseException as exc: errors.append(type(exc).__name__)
        finally:
            try: await rsd.service.close()
            except BaseException as exc: errors.append(type(exc).__name__)
        if errors:
            raise TransportError("cleanup_failed", "Owned RSD component close failed: " + ",".join(errors))
    rsd_class.close = close


def install_rsd_budget(userspace, remote, tunnels, state):
    # Uses the exact reviewed RemoteXPC/HTTP2 parser, checking length before body read.
    async def receive_frame(connection):
        header = await connection._recvall(remote.FRAME_HEADER_SIZE)
        frame, size = remote.Frame.parse_frame_header(memoryview(header))
        if size > MAX_MESSAGE or frame.stream_id not in (0, 1, 3):
            raise state.reject("RSD HTTP2 frame/stream exceeds control-only bounds before payload read")
        state.charge(len(header) + size)
        frame.parse_body(memoryview(await connection._recvall(size)))
        return frame
    remote.RemoteXPCConnection._receive_frame = receive_frame
    original_next = remote.RemoteXPCConnection._receive_next_data_frame
    async def next_data(connection):
        if len(connection._buffered_data_frames) > 8:
            raise state.reject("RSD buffered frames exceed 8")
        frame = await original_next(connection)
        if len(connection._previous_frame_data) + len(frame.data) > MAX_MESSAGE:
            raise state.reject("RSD XPC reassembly exceeds 256KiB")
        return frame
    remote.RemoteXPCConnection._receive_next_data_frame = next_data
    original_handle = userspace.UserspaceDialPlane._handle
    active = 0
    async def handle(plane, reader, writer):
        nonlocal active
        if active >= 16:
            writer.close()
            raise state.reject("Userspace relay connection count exceeds 16")
        active += 1
        try: return await original_handle(plane, reader, writer)
        finally: active -= 1
    userspace.UserspaceDialPlane._handle = handle
    handshake = tunnels.RemotePairingTcpTunnel.request_tunnel_establish
    async def bounded_handshake(tunnel):
        reply = await handshake(tunnel)
        try:
            mtu = reply["clientParameters"]["mtu"]
            port = reply["serverRSDPort"]
            if type(mtu) is not int or not 1280 <= mtu <= 65535 or type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("mtu/port")
        except (KeyError, TypeError, ValueError) as exc:
            raise TransportError("protocol_error", "CoreDeviceProxy handshake MTU/port out of bounds") from exc
        return reply
    tunnels.RemotePairingTcpTunnel.request_tunnel_establish = bounded_handshake
