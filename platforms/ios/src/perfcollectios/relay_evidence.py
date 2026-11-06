"""Observe pinned userspace relay termination without retaining bytes or changing I/O.

The SDK pumps catch ordinary exceptions. Forwarding wrappers record their types,
byte counts and EOF direction before that catch; no debug logger or packet capture.
"""
import asyncio
from contextvars import ContextVar
from .transport import TransportError


def install_relay_evidence(userspace, tunnels, state):
    plane_cls, tun_cls = userspace.UserspaceDialPlane, userspace.UserspaceTun
    tcp_cls = tunnels.RemotePairingTcpTunnel
    handler, connect, wait_closed = plane_cls._relay_handler, tun_cls.connect_tcp, tcp_cls.wait_closed
    if not all(callable(f) for f in (handler, connect, wait_closed)):
        raise TransportError("unsupported_version", "Reviewed relay evidence hooks unavailable")
    context = ContextVar("owned_relay_evidence", default=None)
    serial = 0

    class Forward:
        def __init__(self, target, link):
            self.target, self.link = target, link

        def __getattr__(self, name):
            return getattr(self.target, name)

        def record(self, kind, **fields):
            state.observe_relay(kind, **self.link, **fields)

        def error(self, operation, exc):
            self.record("io_error", operation=operation, exception_type=type(exc).__name__,
                        errno=getattr(exc, "errno", None))

    class Reader(Forward):
        async def read(self, n):
            try:
                data = await self.target.read(n)
            except Exception as exc:
                self.error("client_read", exc)
                raise
            self.link["client_read_bytes"] += len(data)
            if not data: self.record("client_eof")
            return data

    class Writer(Forward):
        def write(self, data):
            try:
                result = self.target.write(data)
            except Exception as exc:
                self.error("client_write", exc)
                raise
            self.link["client_write_bytes"] += len(data)
            return result

        async def drain(self):
            try: return await self.target.drain()
            except Exception as exc:
                self.error("client_drain", exc)
                raise

        def write_eof(self):
            self.record("local_write_eof")
            return self.target.write_eof()

        def close(self):
            self.record("local_writer_close")
            return self.target.close()

    class Socket(Forward):
        async def send(self, data):
            try: count = await self.target.send(data)
            except Exception as exc:
                self.error("pytcp_send", exc)
                raise
            self.link["pytcp_send_bytes"] += count
            if count != len(data): self.record("short_send", requested=len(data), returned=count)
            return count

        async def recv(self, n):
            try: data = await self.target.recv(n)
            except Exception as exc:
                self.error("pytcp_recv", exc)
                raise
            self.link["pytcp_recv_bytes"] += len(data)
            if not data:
                self.record("pytcp_eof", tcp_state=str(getattr(getattr(self.target, "state", None), "name", "unknown"))[:64])
            return data

        def close(self):
            self.record("local_pytcp_close")
            return self.target.close()

        def shutdown(self, how):
            self.record("local_pytcp_shutdown", how=how)
            return self.target.shutdown(how)

    async def observed_connect(tun, addr, port):
        link = context.get()
        try: sock = await connect(tun, addr, port)
        except Exception as exc:
            if link is not None:
                state.observe_relay("io_error", **link, operation="pytcp_connect",
                                    exception_type=type(exc).__name__, errno=getattr(exc, "errno", None))
            raise
        return Socket(sock, link) if link is not None else sock

    async def observed_handler(plane, port, reader, writer):
        nonlocal serial
        serial += 1
        link = {"relay_id":serial, "port":port, "client_read_bytes":0, "client_write_bytes":0,
                "pytcp_send_bytes":0, "pytcp_recv_bytes":0}
        token = context.set(link)
        state.observe_relay("relay_begin", **link)
        try:
            return await handler(plane, port, Reader(reader, link), Writer(writer, link))
        except asyncio.CancelledError:
            state.observe_relay("relay_cancelled", **link)
            raise
        finally:
            state.observe_relay("relay_end", **link)
            context.reset(token)

    async def observed_wait_closed(tunnel):
        try: result = await wait_closed(tunnel)
        except asyncio.CancelledError:
            state.observe_relay("outer_transport_wait_cancelled")
            raise
        except Exception as exc:
            state.observe_relay("outer_transport_error", exception_type=type(exc).__name__, errno=getattr(exc,"errno",None))
            raise
        state.observe_relay("outer_transport_wait_returned")
        return result

    plane_cls._relay_handler = observed_handler
    tun_cls.connect_tcp = observed_connect
    tcp_cls.wait_closed = observed_wait_closed
