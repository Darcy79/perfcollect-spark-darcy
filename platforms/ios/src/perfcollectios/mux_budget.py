"""Worker-local guard for the reviewed SDK's usbmux length-prefixed packet reader."""
import struct
from .transport import TransportError

MAX_MUX_PACKET_BYTES = 1024 * 1024


async def read_packet(sock, receive_exactly, limit=MAX_MUX_PACKET_BYTES):
    header = await receive_exactly(sock, 4)
    if not isinstance(header, bytes) or len(header) != 4:
        raise TransportError("protocol_error", "Incomplete usbmux length header")
    size = struct.unpack("<I", header)[0]
    if size < 4:
        raise TransportError("protocol_error", "usbmux declared length is smaller than header")
    if size > limit:
        raise TransportError("budget_exceeded", "usbmux declared packet exceeds 1MiB before payload read/allocation")
    payload = await receive_exactly(sock, size - 4)
    if not isinstance(payload, bytes) or len(payload) != size - 4:
        raise TransportError("protocol_error", "Incomplete usbmux payload")
    return header + payload


def install_mux_budget(mux_class):
    receive = getattr(mux_class, "_recv_exactly", None)
    original = getattr(mux_class, "_recv_packet", None)
    if not callable(receive) or not callable(original):
        raise TransportError("unsupported_version", "Reviewed usbmux receive hook is unavailable")
    async def guarded(sock):
        return await read_packet(sock, receive)
    mux_class._recv_packet = staticmethod(guarded)

