"""Borrow one already-running local tunneld USB NCM route on Windows."""
import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess

from .transport import TransportError

HOST, PORT = "127.0.0.1", 49151  # Pinned SDK tunneld default, never a proxy.
LIST_LIMIT = 256 * 1024
TIMEOUT_S = 2.5
TUNNEL_NETWORK = ipaddress.IPv6Network("fc00::/7")
USB_PNP = re.compile(r"USB\\VID_05AC&PID_[0-9A-F]{4}(?:&[^\\]+)?\\[^\\]+", re.I)
PREPARE_HINT = ("请在本机管理员终端使用锁定的 iOS Python 启动 "
                "pymobiledevice3 remote tunneld --host 127.0.0.1 --port 49151 "
                "--protocol quic --usb --no-wifi --no-usbmux --no-mobdev2。")


async def _list_local_tunnels():
    # SDK get_tunneld_device_by_udid connects before filtering transport. The
    # read-only root endpoint exposes the raw task key needed for verification.
    import h11
    try:
        async with asyncio.timeout(TIMEOUT_S):
            reader, writer = await asyncio.open_connection(HOST, PORT)
            try:
                http = h11.Connection(h11.CLIENT, max_incomplete_event_size=8192)
                writer.write(http.send(h11.Request(method="GET", target="/", headers=[
                    ("Host", f"{HOST}:{PORT}"), ("Connection", "close"),
                    ("Accept-Encoding", "identity"), ("x-tunneld-hops-remaining", "0")])) +
                    http.send(h11.EndOfMessage()))
                await writer.drain()
                body = bytearray()
                while True:
                    event = http.next_event()
                    if event is h11.NEED_DATA:
                        chunk = await reader.read(8192)
                        if not chunk:
                            raise ValueError("Incomplete tunneld list")
                        http.receive_data(chunk)
                    elif isinstance(event, h11.Response) and event.status_code == 200:
                        continue
                    elif isinstance(event, h11.Data) and len(body) + len(event.data) <= LIST_LIMIT:
                        body.extend(event.data)
                    elif isinstance(event, h11.EndOfMessage):
                        return json.loads(body, object_pairs_hook=_unique_fields)
                    else:
                        raise ValueError("Invalid tunneld response or byte limit")
            finally:
                writer.close()
    except TimeoutError as exc:
        raise TransportError("timeout", "本机 tunneld 的 USB 隧道查询超时。" + PREPARE_HINT,
                             evidence={"phase": "tunneld_list"}) from exc
    except OSError as exc:
        raise TransportError("service_unavailable", "无法连接本机 tunneld。" + PREPARE_HINT,
                             evidence={"phase": "tunneld_list"}) from exc
    except (ValueError, h11.ProtocolError, RecursionError) as exc:
        raise TransportError("protocol_error", "Invalid local tunneld listing",
                             evidence={"phase": "tunneld_list"}) from exc


def _unique_fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate tunneld JSON field")
    return value


def _candidate(row):
    if not isinstance(row, dict) or "origin" not in row or row["origin"] is not None:
        return None
    interface = row.get("interface")
    address, port = row.get("tunnel-address"), row.get("tunnel-port")
    if not isinstance(interface, str) or len(interface) > 160 or not isinstance(address, str) or len(address) > 64:
        return None
    try:
        if "%" in address or ipaddress.IPv6Address(address) not in TUNNEL_NETWORK:
            return None
    except ValueError:
        return None
    index = usb_scope_index(interface)
    if index is None or type(port) is not int or not 0 < port <= 65535:
        return None
    return index, (str(ipaddress.IPv6Address(address)), port)


def usb_scope_index(interface):
    try:
        link, scope = interface.rsplit("%", 1)
        if ipaddress.IPv6Address(link).is_link_local:
            index = int(scope) if re.fullmatch(r"[0-9]{1,10}", scope) else socket.if_nametoindex(scope)
            if 0 < index < 2**32:
                return index
    except (ValueError, OSError):
        pass
    return None


def _windows_usb_interfaces(indices):
    # Query only the indices named by this device's listing. No driver/device
    # changes and no commands to tunneld beyond the read-only listing.
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    where = " OR ".join(f"InterfaceIndex={index}" for index in sorted(indices))
    command = ("$ErrorActionPreference='Stop'; "
               f"Get-CimInstance Win32_NetworkAdapter -Filter '{where}' -Property InterfaceIndex,PNPDeviceID "
               "| ForEach-Object { [Console]::WriteLine(('{0}|{1}' -f $_.InterfaceIndex,$_.PNPDeviceID)) }")
    result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT_S, check=True,
        creationflags=subprocess.CREATE_NO_WINDOW)
    verified = set()
    for line in result.stdout.decode("ascii", errors="replace").splitlines():
        index, separator, identifier = line.partition("|")
        if separator and index.isascii() and index.isdecimal() and USB_PNP.fullmatch(identifier):
            verified.add(int(index))
    return verified & indices


class BorrowedUsbTunneldRsd:
    """The worker owns only its RSD client, with no daemon lifecycle operations."""

    def __init__(self, serial, rsd_factory):
        self.serial, self.rsd_factory = serial, rsd_factory
        self.rsd = None
        self.usb_interface_index = None

    async def aopen(self):
        listing = await _list_local_tunnels()
        rows = listing.get(self.serial, []) if isinstance(listing, dict) else None
        if not isinstance(rows, list) or len(rows) > 16:
            raise TransportError("protocol_error", "Invalid tunneld entries for selected UDID")
        candidates = {candidate for row in rows if (candidate := _candidate(row)) is not None}
        if candidates:
            try:
                usb = await asyncio.to_thread(_windows_usb_interfaces, {index for index, _ in candidates})
            except (OSError, KeyError, subprocess.SubprocessError) as exc:
                raise TransportError("service_unavailable", "无法验证 tunneld 隧道对应的 Windows USB 网卡。",
                                     evidence={"phase": "tunneld_usb_interface"}) from exc
            candidates = {(index, endpoint) for index, endpoint in candidates if index in usb}
        if len(candidates) != 1:
            raise TransportError("service_unavailable", "未找到这台设备唯一可验证的本机 USB 隧道。" + PREPARE_HINT,
                                 evidence={"phase": "tunneld_usb_selection", "verified_candidates": len(candidates)})
        self.usb_interface_index, endpoint = candidates.pop()
        self.rsd = self.rsd_factory(endpoint)
        await self.rsd.connect()
        return self.rsd

    async def aclose(self):
        rsd, self.rsd = self.rsd, None
        if rsd is not None:
            await rsd.close()
