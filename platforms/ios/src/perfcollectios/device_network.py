"""Read device Wi-Fi link state from a scoped Diagnostics IORegistry query."""
import asyncio
import time

SOURCE = 'pymobiledevice3.DiagnosticsService.get_wifi.IORegistry.IOLinkStatus'
ASSOCIATION_SOURCE = 'pymobiledevice3.DiagnosticsService.get_wifi.IORegistry.IO80211RSNDone+IO80211SSID+IO80211Channel'
LINK_VALID = 0x1   # IONetworkMedium.kIONetworkLinkValid / IFM_AVALID
LINK_ACTIVE = 0x2  # IONetworkMedium.kIONetworkLinkActive / IFM_ACTIVE


def association_indicators(reply):
    if type(reply) is not dict:
        return {'snapshot_available': False}
    rsn = reply.get('IO80211RSNDone')
    ssid = reply.get('IO80211SSID')
    bssid = reply.get('IO80211BSSID')
    channel = reply.get('IO80211Channel')
    role = reply.get('IO80211InterfaceRole')
    valid_bssid = (type(bssid) is bytes and len(bssid) == 6 and not bssid[0] & 1 and
                   bssid not in (bytes(6), b'\x02\0\0\0\0\0'))
    return {'snapshot_available': True, 'rsn_done': rsn if type(rsn) is bool else None,
            'ssid_present': type(ssid) is str and bool(ssid.strip('\0')),
            'bssid_valid_shape': valid_bssid,
            'channel_reported': type(channel) is int and 0 < channel <= 255,
            'interface_role': role if type(role) is str and 0 < len(role) <= 32
            and all(c.isascii() and (c.isalnum() or c in '_- ') for c in role) else None}


def unknown_network(reason='network_link_not_queried'):
    return {'value': None, 'source': SOURCE, 'scope': 'device', 'availability': 'unknown',
            'reason': reason, 'semantics': 'wifi_link_state_only', 'observed_at': None}


def wifi_link_state(reply, stamp):
    result = unknown_network('wifi_link_status_not_returned_or_invalid')
    observed_at = {'value': stamp, 'unit': 'ns', 'clock_domain': 'host.perf_counter'}
    association = None
    if type(reply) is dict and any(k in reply for k in ('IO80211RSNDone', 'IO80211SSID', 'IO80211BSSID',
                                                      'IO80211Channel', 'IO80211InterfaceRole')):
        observed = association_indicators(reply)
        signals = (observed['rsn_done'], observed['ssid_present'], observed['channel_reported'])
        if observed['interface_role'] == 'Infrastructure':
            if signals == (True, True, True):
                association = 'wifi_associated'
            elif signals == (False, False, False) and not observed['bssid_valid_shape']:
                association = 'wifi_not_associated'
        result['wifi_association_indicators'] = {
            **observed, 'source': 'pymobiledevice3.DiagnosticsService.get_wifi.IORegistry',
            'observed_at': observed_at, 'semantics': 'driver_properties_only',
            'association_status': association,
            'summary': 'infrastructure_rsn_completion_reported' if (
                association == 'wifi_associated') else 'infrastructure_rsn_inactive_reported' if (
                association == 'wifi_not_associated') else 'association_unknown'}
    flags = reply.get('IOLinkStatus') if type(reply) is dict else None
    if type(flags) is int and 0 <= flags <= 0xffffffff:
        result.update(native_flags=flags, observed_at=observed_at)
        if flags & LINK_VALID:
            result.update(value='wifi_link_active' if flags & LINK_ACTIVE else 'wifi_link_inactive',
                          availability='supported', reason=None)
            return result
        result['reason'] = 'wifi_link_status_not_valid'
    if association is not None:
        result.update(value=association, source=ASSOCIATION_SOURCE, availability='supported', reason=None,
                      semantics='wifi_association_only', observed_at=observed_at)
    return result


async def prepare_network(client, factory):
    """One SDK Wi-Fi lookup (at most two scoped reads); independent close budget."""
    result = unknown_network()
    service = None
    try:
        async with asyncio.timeout(1.5):
            service = factory(client)
            if not callable(getattr(service, 'get_wifi', None)):
                service = None  # The SDK service is lazy; no connection has been opened.
                return unknown_network('wifi_link_query_unavailable')
            await service.connect()
            reply = await service.get_wifi()
            result = wifi_link_state(reply, time.perf_counter_ns())
    except TimeoutError:
        result['reason'] = 'wifi_link_query_timeout'
    except Exception:
        result['reason'] = 'wifi_link_query_unavailable'
    finally:
        if service is not None:
            try:
                async with asyncio.timeout(1):
                    await service.close()
            except Exception:
                result['cleanup'] = 'unconfirmed'
    return result
