"""Bounded endpoint discovery and explicit USB RemotePairing preparation."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import ipaddress
from itertools import islice
import plistlib
import re
import struct

from . import pcapd_sample
from .pmd_api import classify_error, validate_selected_lockdown
from .remote_pairing import validate_endpoint
from .transport import TransportError

SERVICE = "_remotepairing._tcp.local."
PAIR_FILENAME = re.compile(r"remote_([A-Za-z0-9-]{1,128})\.plist")
BONJOUR_WINDOW_S = 4
USB_WINDOW_S = 24
USB_PAIRING_WINDOW_S = 16
PCAP_MAX_BYTES = 16 << 20
PCAP_MAX_PACKETS = 8192
PCAP_MAX_FRAME = 64 << 10
MAX_CANDIDATES = 4
PCAPD_DIRECTION_OFFSET = 12
PCAPD_OUTBOUND = 1  # Observed in the iOS pcapd v2 header.
ENDPOINT_VERIFY_S = 4


def _paired_records(folder, serial=None):
    paths = [folder / f"remote_{serial}.plist"] if serial else islice(folder.glob("remote_*.plist"), 128)
    records = {}
    for path in paths:
        match = PAIR_FILENAME.fullmatch(path.name)
        if match is None:
            continue
        try:
            with path.open("rb") as stream:
                raw = stream.read((64 << 10) + 1)
            if len(raw) > 64 << 10:
                continue
            record = plistlib.loads(raw)
        except (OSError, ValueError, OverflowError, plistlib.InvalidFileException):
            continue
        if not isinstance(record, dict):
            continue
        key = record.get("private_key")
        udid = match[1]
        if (type(key) is bytes and len(key) == 32 and key != bytes(32)
                and record.get("peer_udid", udid) in (None, "", udid)):
            records[udid] = (record.get("peer_alt_irk"), _model(record.get("peer_model")))
    return records


def _pairing_folder():
    from pymobiledevice3.osu.os_utils import get_os_utils
    return get_os_utils().get_home_folder_path()


def _model(value):
    return value if isinstance(value, str) and value.strip() and len(value) <= 128 else None


def _is_instance(value):
    suffix = "." + SERVICE
    return isinstance(value, str) and len(value) > len(suffix) and value.lower().endswith(suffix)


def _address(value, *, routed=False):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if address.is_loopback or address.is_multicast or address.is_unspecified:
        return None
    if address.is_link_local and (routed or address.version == 4 or not address.scope_id):
        return None
    return str(address)


def _endpoint(udid, host, port, srv_host, model, source):
    try:
        srv_host, _ = validate_endpoint(udid, {"host": srv_host, "port": port})
        host, port = validate_endpoint(udid, {"host": host, "port": port})
    except TransportError:
        return None
    return {"udid": udid, "host": host, "port": port, "srv_host": srv_host,
            "model": model, "source": source}


def _bonjour_candidates(answers, records, validate_tag):
    rows = {}
    for answer in islice(answers, 256):
        if not _is_instance(answer.instance) or not answer.host:
            continue
        identifier = answer.properties.get("identifier")
        tag = answer.properties.get("authTag")
        if (type(identifier) is not str or not 0 < len(identifier) <= 255
                or type(tag) is not str or not 0 < len(tag) <= 32 or not tag.isascii()):
            continue
        matches = [(udid, model) for udid, (irk, model) in records.items()
                   if type(irk) is bytes and len(irk) == 16 and validate_tag(irk, identifier, tag)]
        if len(matches) != 1:
            continue
        udid, model = matches[0]
        addresses = [ip for address in islice(answer.addresses, 16)
                     if (ip := _address(address.full_ip)) is not None]
        host = next((ip for ip in addresses if ":" not in ip), addresses[0] if addresses else answer.host)
        row = _endpoint(udid, host, answer.port, answer.host, model, "bonjour")
        if row is not None:
            rows[udid, host, answer.port] = row
    return list(rows.values())


async def discover_bonjour():
    from pymobiledevice3.bonjour import browse_remotepairing
    from pymobiledevice3.remote.siphash import validate_auth_tag

    records = _paired_records(_pairing_folder())
    if not any(type(irk) is bytes and len(irk) == 16 for irk, _ in records.values()):
        return {"endpoints": [], "outcome": "no_matching_pair_records"}
    async with asyncio.timeout(BONJOUR_WINDOW_S + 1):
        answers = await browse_remotepairing(timeout=BONJOUR_WINDOW_S)
    rows = _bonjour_candidates(answers, records, validate_auth_tag)
    return {"endpoints": rows, "outcome": "matched" if rows else "not_observed"}


def _mdns_response(frame):
    ether_type = frame[12:14]
    if ether_type == b"\x08\x00" and len(frame) >= 34 and frame[14] >> 4 == 4 and frame[23] == 17:
        ip_header = (frame[14] & 15) * 4
        total, fragments = struct.unpack_from("!H2xH", frame, 16)
        if ip_header < 20 or fragments & 0x3FFF or 14 + total > len(frame):
            return None
        source = frame[26:30]
        udp = frame[14 + ip_header:14 + total]
    elif ether_type == b"\x86\xdd" and len(frame) >= 54 and frame[14] >> 4 == 6 and frame[20] == 17:
        size = int.from_bytes(frame[18:20], "big")
        if 54 + size > len(frame):
            return None
        source = frame[22:38]
        udp = frame[54:54 + size]
    else:
        return None
    if len(udp) < 20:
        return None
    source_port, _, size = struct.unpack_from("!HHH", udp)
    if source_port != 5353 or not 20 <= size <= len(udp):
        return None
    dns = udp[8:size]
    flags, *counts = struct.unpack_from("!5H", dns, 2)
    if flags & 0xFA0F != 0x8000 or sum(counts) > 64:
        return None
    return _address(source, routed=True), dns


async def _read_packet(connection, remaining):
    if remaining < 4:
        return None, 0
    prefix = await connection.recvall(4)
    if not prefix:
        return None, 0
    if len(prefix) != 4:
        raise EOFError("Short pcapd frame length")
    size = int.from_bytes(prefix, "big")
    if not 0 < size <= min(PCAP_MAX_FRAME, remaining - 4):
        raise TransportError("budget_exceeded", "USB SRV observation pcapd frame exceeds read bound")
    body = await connection.recvall(size)
    if len(body) != size:
        raise EOFError("Short pcapd frame")
    return plistlib.loads(body), size + 4


def _usb_en_frame(raw):
    try:
        pcapd_sample.packet_fields(raw)
    except ValueError:
        return None
    if not re.fullmatch(rb"en[0-9]*", raw[25:41].partition(b"\x00")[0]):
        return None
    frame = raw[int.from_bytes(raw[:4], "big"):]
    if not any(raw[17:21]) and frame[12:14] not in (b"\x08\x00", b"\x86\xdd") and frame:
        # With frame_pre_length == 0, pcapd may supply only the IP packet.
        version = frame[0] >> 4
        if version in (4, 6):
            return bytes(12) + (b"\x08\x00" if version == 4 else b"\x86\xdd") + frame
    return frame


def _outbound_ipv4(raw, frame):
    if (raw[PCAPD_DIRECTION_OFFSET] != PCAPD_OUTBOUND or frame[12:14] != b"\x08\x00"
            or len(frame) < 34 or frame[14] >> 4 != 4):
        return None
    header_len = (frame[14] & 15) * 4
    total = int.from_bytes(frame[16:18], "big")
    if not 20 <= header_len <= total <= len(frame) - 14:
        return None
    source = ipaddress.IPv4Address(frame[26:30])
    if source.is_reserved or source.packed[0] == 0:
        return None
    return _address(source, routed=True)


def _usb_srv_records(frame, serial, parse_dns):
    try:
        observation = _mdns_response(frame)
        if observation is None:
            return
        source, dns = observation
        records = parse_dns(dns)
    except (ValueError, UnicodeError, struct.error):
        return
    for record in records:
        if (record.get("type") == 33 and record.get("class") == 1 and record.get("ttl", 0) > 0
                and _is_instance(record.get("name"))):
            try:
                target, port = validate_endpoint(serial, {"host": record.get("target"), "port": record.get("port")})
            except TransportError:
                continue
            advertised = [ip for address_record in records
                          if address_record.get("type") in (1, 28) and address_record.get("class") == 1
                          and address_record.get("ttl", 0) > 0
                          and str(address_record.get("name", "")).lower() == target.lower()
                          and (ip := _address(address_record.get("address"), routed=True)) is not None]
            hosts = sorted(dict.fromkeys([ip for ip in [source, *advertised] if ip]), key=lambda ip: ":" in ip)
            yield port, target, hosts


async def _close(action):
    from .dvt_api import bounded_cleanup
    try:
        await bounded_cleanup(action, 2)
    except Exception as exc:
        raise TransportError("cleanup_failed", "Endpoint discovery resource close failed") from exc


async def _verify_observed_endpoint(row, service_type):
    service = service_type(row["udid"], row["host"], row["port"])
    try:
        async with asyncio.timeout(ENDPOINT_VERIFY_S):
            _ = service.pair_record
            await service.connect(autopair=False)
        handshake = service.handshake_info
        peer = handshake.get("peerDeviceInfo") if isinstance(handshake, dict) else None
        return (service.client_cip is not None and isinstance(peer, dict)
                and peer.get("identifier") == row["udid"])
    except Exception as exc:
        if classify_error(exc) not in ("timeout", "device_unavailable", "unauthorized", "service_unavailable"):
            raise
        return False
    finally:
        await _close(service.close)


async def _observe_connection(connection, serial, model, parse_dns, verify, candidate_port=None):
    attempted = set()
    advertised = {}
    outbound_srv = {}
    local_ips = set()
    remaining = PCAP_MAX_BYTES
    deadline = asyncio.get_running_loop().time() + USB_WINDOW_S
    # Leave time to authenticate the caller's port if no SRV arrives.
    capture_deadline = deadline - min(ENDPOINT_VERIFY_S, USB_WINDOW_S / 4) if candidate_port else deadline

    async def try_rows(rows, limit):
        for row in rows:
            address = row["host"], row["port"]
            if address in attempted:
                continue
            if len(attempted) >= limit:
                break
            attempted.add(address)
            if await verify(row):
                return {"endpoints": [row], "outcome": "matched"}
        return None

    try:
        async with asyncio.timeout_at(capture_deadline):
            for _ in range(PCAP_MAX_PACKETS):
                if asyncio.get_running_loop().time() >= capture_deadline:
                    break
                try:
                    raw, used = await _read_packet(connection, remaining)
                except plistlib.InvalidFileException as exc:
                    raise TransportError("protocol_error", "Invalid pcapd plist frame") from exc
                if not used:
                    break
                remaining -= used
                frame = _usb_en_frame(raw)
                if frame is None:
                    continue
                outbound = _outbound_ipv4(raw, frame)
                if outbound is not None and len(local_ips) < 2:
                    local_ips.add(outbound)
                for port, target, hosts in _usb_srv_records(frame, serial, parse_dns):
                    if raw[PCAPD_DIRECTION_OFFSET] == PCAPD_OUTBOUND and len(outbound_srv) < MAX_CANDIDATES:
                        outbound_srv.setdefault(port, target)
                    for host in hosts:
                        if len(advertised) < MAX_CANDIDATES:
                            advertised.setdefault((host, port), {
                                "udid": serial, "host": host, "port": port, "srv_host": target,
                                "model": model, "source": "usb_observed_srv"})
                preferred = _local_candidates(local_ips, outbound_srv, advertised, serial, model)
                if not preferred and not advertised:
                    continue
                matched = await try_rows(preferred, MAX_CANDIDATES)
                if matched:
                    return matched
                limit = MAX_CANDIDATES if preferred else MAX_CANDIDATES - 1
                matched = await try_rows(advertised.values(), limit)
                if matched:
                    return matched
    except TimeoutError:
        pass

    candidates = _local_candidates(local_ips, outbound_srv, advertised, serial, model, candidate_port)
    try:
        async with asyncio.timeout_at(deadline):
            if asyncio.get_running_loop().time() < deadline:
                matched = await try_rows(candidates or advertised.values(), MAX_CANDIDATES)
                if matched:
                    return matched
    except TimeoutError:
        pass
    result = {"endpoints": [], "outcome": "identity_unconfirmed"
              if advertised or outbound_srv or candidates else "not_observed"}
    if candidates:
        result["unverified_candidates"] = candidates
    return result


def _local_candidates(local_ips, outbound_srv, advertised, serial, model, candidate_port=None):
    if len(local_ips) != 1:
        return []
    host = next(iter(local_ips))
    ports = dict(outbound_srv)
    for row in advertised.values():
        if row["host"] == host and len(ports) < MAX_CANDIDATES:
            ports.setdefault(row["port"], row["srv_host"])
    if not ports and candidate_port is not None:
        ports[candidate_port] = None
    return [{"udid": serial, "host": host, "port": port, "srv_host": target, "model": model,
             "source": "usb_outbound_ipv4_srv" if target else "usb_outbound_ipv4_candidate_port"}
            for port, target in ports.items()]


@asynccontextmanager
async def _owned_connection(close):
    try:
        yield
    except BaseException as exc:
        try:
            await _close(close)
        except TransportError as cleanup:
            exc.add_note(str(cleanup))
            if isinstance(exc, asyncio.CancelledError):
                exc.cleanup_evidence = {"local_cleanup": "failed"}
        raise
    else:
        await _close(close)


async def _prepare_pair_record(tunnels, client, folder, serial, product_version):
    from pymobiledevice3.exceptions import ConnectionFailedError, RemotePairingCompletedError

    record_path = folder / f"remote_{serial}.plist"
    try:
        record_path.lstat()
    except FileNotFoundError:
        pass
    else:
        return _paired_records(folder, serial)

    deadline = asyncio.get_running_loop().time() + USB_PAIRING_WINDOW_S
    try:
        async with asyncio.timeout_at(deadline):
            service = await tunnels.RemotePairingLockdownService.create(client)
    except Exception as exc:
        code = "service_unavailable" if type(exc) is ConnectionFailedError else classify_error(exc)
        raise TransportError(code, "无法通过 USB 打开设备的无线配对服务（RemotePairingLockdownService）。",
            evidence={"phase": "usb_remote_pairing_service_open", "product_version": product_version,
                      "sdk_error_type": type(exc).__name__, "sdk_error_message": str(exc)[:512],
                      "phase_timeout_s": USB_PAIRING_WINDOW_S}) from exc
    try:
        async with _owned_connection(service.close):
            # Another caller may have finished while the service was opening.
            try:
                record_path.lstat()
            except FileNotFoundError:
                try:
                    async with asyncio.timeout_at(deadline):
                        await service.connect(autopair=True)
                except RemotePairingCompletedError:
                    # The SDK persists the record and closes the first session on success.
                    pass
    except TimeoutError as exc:
        raise TransportError("timeout", "USB RemotePairing preparation deadline elapsed",
                             evidence={"phase": "usb_remote_pairing",
                                       "phase_timeout_s": USB_PAIRING_WINDOW_S}) from exc

    records = _paired_records(folder, serial)
    if serial not in records:
        raise TransportError("unauthorized", "USB RemotePairing produced no usable record for the selected device")
    return records


async def observe_selected_usb(sdk, serial, *, candidate_port=None):
    return await _observe_selected_usb(sdk, serial, prepare_pairing=False, candidate_port=candidate_port)


async def prepare_selected_usb(sdk, serial, *, candidate_port=None):
    return await _observe_selected_usb(sdk, serial, prepare_pairing=True, candidate_port=candidate_port)


async def _observe_selected_usb(sdk, serial, *, prepare_pairing, candidate_port):
    from pymobiledevice3.bonjour import parse_mdns_message
    from .remote_pairing import _existing_service_type
    from .rsd_route import load_rsd_bindings

    if not isinstance(serial, str) or re.fullmatch(r"[A-Za-z0-9-]{1,128}", serial) is None:
        raise TransportError("protocol_error", "USB SRV observation requires an explicitly selected UDID")
    folder = _pairing_folder()
    records = _paired_records(folder, serial)
    async with AsyncExitStack() as resources:
        async with asyncio.timeout(8):
            client = await sdk.connect(serial=serial, connection_type="USB", autopair=False, pair_timeout=0)
        await resources.enter_async_context(_owned_connection(client.close))
        validate_selected_lockdown(client, serial, "USB")
        mux = client.service.mux_device
        if getattr(mux, "serial", None) != serial:
            raise TransportError("device_unavailable", "Observed USB mux serial differs from selected UDID")
        product_version = client.all_values.get("ProductVersion")
        if not isinstance(product_version, str) or re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?", product_version) is None:
            product_version = None
        if product_version is not None and product_version.startswith("15."):
            raise TransportError("unsupported_version",
                f"当前无线配对流程暂不支持 iOS/iPadOS {product_version}。",
                evidence={"phase": "usb_remote_pairing_support", "product_version": product_version})
        if serial not in records and not prepare_pairing:
            return {"endpoints": [], "outcome": "no_matching_pair_records"}
        factory = pcapd_sample.preflight()
        _, tunnels, _, _, _ = load_rsd_bindings()
        service_type = _existing_service_type(tunnels)
        if serial not in records:
            records = await _prepare_pair_record(tunnels, client, folder, serial, product_version)
            if serial not in records:
                return {"endpoints": [], "outcome": "no_matching_pair_records"}
        model = _model(client.all_values.get("ProductType")) or records[serial][1]
        pcap = factory(client)
        resources.push_async_callback(_close, pcap.close)
        async with asyncio.timeout(3):
            await pcap.connect()
        return await _observe_connection(pcap.service, serial, model, parse_mdns_message,
                                         lambda row: _verify_observed_endpoint(row, service_type),
                                         candidate_port=candidate_port)
