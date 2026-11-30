"""Simulated receipts for the explicit USB-to-Wi-Fi operation."""
from pathlib import Path
import hashlib
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from perfcollectharmony.hdc import CommandResult, HdcClient
from perfcollectharmony.wireless import prepare_usb_wireless


USB = 'SYNTHETIC-USB'
IP = '192.0.2.25'
TARGET = f'{IP}:65512'
OLD = '192.0.2.24:65512'
LIST = ('list', 'targets', '-v')
BM = ('-t', USB, 'shell', 'bm get -u')
IP_QUERY = ('-t', USB, 'shell', 'ip -o -4 addr show up scope global')
IFCONFIG = ('-t', USB, 'shell', 'ifconfig')
IP_MISSING = '/bin/sh: ip: inaccessible or not found'
MODE = ('-t', USB, 'tmode', 'port', '65512')
CONNECT = ('tconn', TARGET)
TCP_BM = ('-t', TARGET, 'shell', 'bm get -u')
RAW_ID = '0123456789abcdef' * 4
OTHER_ID = 'fedcba9876543210' * 4
EXPECTED = hashlib.sha256(RAW_ID.encode('ascii')).hexdigest()
USB_ROWS = f'{USB} USB Connected\nOTHER USB Connected\n'
WLAN = f'5: wlan0    inet {IP}/24 brd 192.0.2.255 scope global wlan0\\       valid_lft forever'


class UsbWirelessTests(unittest.TestCase):
    def run_operation(self, expected_steps, **options):
        steps = iter(expected_steps)
        calls = []

        def run(argv, timeout, output_budget):
            args, value = next(steps)
            self.assertEqual(args, argv[1:])
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 5)
            calls.append((args, timeout))
            if isinstance(value, CommandResult):
                return value
            if isinstance(value, Exception):
                raise value
            return CommandResult(argv, 0, value, '')

        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=run):
            client = HdcClient('never-execute-hdc', output_budget_bytes=8192)
            result = prepare_usb_wireless(client, USB, EXPECTED, **options)
        self.assertEqual(len(expected_steps), len(calls))
        self.assertNotIn(RAW_ID, repr(result))
        return result

    def test_reuses_only_current_address_and_checks_its_identity(self):
        current = f'{IP}:49999'
        result = self.run_operation([
            (LIST, USB_ROWS + f'{OLD} TCP Connected\n{current} TCP Connected\n'),
            (BM, 'header\n' + RAW_ID.upper()), (IP_QUERY, WLAN),
            (('-t', current, 'shell', 'bm get -u'), RAW_ID),
        ])
        self.assertEqual(('ready', 'existing_tcp', current, True, False), tuple(result[key] for key in (
            'status', 'source', 'connect_key', 'identity_verified', 'mode_switch_attempted')))

    def test_ignores_old_address_uses_only_explicit_port_and_verifies_post_connect(self):
        target = f'{IP}:61234'
        result = self.run_operation([
            (LIST, USB_ROWS + f'{OLD} TCP Connected\n'), (BM, RAW_ID), (IP_QUERY, WLAN),
            (('-t', USB, 'tmode', 'port', '61234'), 'Set device run mode successful.'),
            (('tconn', target), 'Connect OK'), (LIST, f'{target} TCP Connected\n'),
            (('-t', target, 'shell', 'bm get -u'), RAW_ID),
        ], port=61234)
        self.assertEqual(('ready', 'usb_tmode_tconn', target, True), tuple(result[key] for key in (
            'status', 'source', 'connect_key', 'mode_switch_attempted')))

    def test_missing_ip_uses_one_ifconfig_read_for_up_wlan_in_both_formats(self):
        rows = (USB_ROWS + f'{TARGET} TCP Connected\n')
        other_interfaces = ('lo        Link encap:Local Loopback\n'
                            '          inet addr:127.0.0.1\n          UP LOOPBACK RUNNING\n'
                            'rmnet0    Link encap:UNSPEC\n'
                            '          inet addr:192.0.2.100\n          UP RUNNING\n'
                            'wlan1: flags=4098<BROADCAST,MULTICAST> mtu 1500\n'
                            '          inet 192.0.2.101 netmask 255.255.255.0\n')
        for wlan in (
                f'wlan0     Link encap:Ethernet\n          inet addr:{IP}  Bcast:192.0.2.255  Mask:255.255.255.0\n'
                '          UP BROADCAST RUNNING MULTICAST  MTU:1500\n',
                f'wlan0: flags=4163<UP,BROADCAST,RUNNING,MULTICAST> mtu 1500\n'
                f'          inet {IP} netmask 255.255.255.0 broadcast 192.0.2.255\n'):
            with self.subTest(wlan=wlan):
                result = self.run_operation([(LIST, rows), (BM, RAW_ID), (IP_QUERY, IP_MISSING),
                                             (IFCONFIG, other_interfaces + wlan), (TCP_BM, RAW_ID)])
                self.assertEqual(('ready', 'existing_tcp', TARGET, False), tuple(result[key] for key in (
                    'status', 'source', 'connect_key', 'mode_switch_attempted')))

    def test_ifconfig_ambiguity_or_unusable_receipt_never_switches(self):
        wlan = f'wlan0: flags=4163<UP,BROADCAST,RUNNING,MULTICAST> mtu 1500\n          inet {IP}\n'
        for text in (wlan + '          inet 192.0.2.26\n',
                     wlan + wlan.replace('wlan0', 'wlan1').replace(IP, '192.0.2.26'),
                     wlan.replace('UP,', ''),
                     CommandResult(('fake',), 0, wlan, '', output_limited=True)):
            with self.subTest(text=text):
                result = self.run_operation([(LIST, USB_ROWS), (BM, RAW_ID), (IP_QUERY, IP_MISSING), (IFCONFIG, text)])
                self.assertEqual(('manual_required', 'wlan_ipv4_ifconfig', None, False), tuple(result[key] for key in (
                    'status', 'stage', 'connect_key', 'mode_switch_attempted')))

    def test_ip_not_found_in_stderr_requires_complete_receipt(self):
        stderr = CommandResult(('fake',), 127, '', 'sh: 1: ip: not found')
        result = self.run_operation([(LIST, USB_ROWS), (BM, RAW_ID), (IP_QUERY, stderr), (IFCONFIG, '')])
        self.assertEqual('wlan_ipv4_ifconfig', result['stage'])
        partial = CommandResult(('fake',), 127, '', IP_MISSING, output_complete=False)
        result = self.run_operation([(LIST, USB_ROWS), (BM, RAW_ID), (IP_QUERY, partial)])
        self.assertEqual('wlan_ipv4', result['stage'])
        with patch('perfcollectharmony.wireless.time') as clock:
            clock.monotonic.side_effect = [100] * 7 + [120]
            result = self.run_operation([(LIST, USB_ROWS), (BM, RAW_ID), (IP_QUERY, IP_MISSING)])
        self.assertEqual(('preparation_timeout', 'wlan_ipv4_ifconfig'), (result['reason'], result['stage']))

    def test_invalid_usb_identity_or_unreadable_wlan_does_not_switch(self):
        failed = CommandResult(('fake',), 0, 'partial', 'Permission denied')
        for steps, reason in (
                ([(LIST, f'{USB} TCP Connected')], 'selected_usb_target_unavailable'),
                ([(LIST, USB_ROWS), (BM, OTHER_ID)], 'usb_identity_mismatch'),
                ([(LIST, USB_ROWS), (BM, failed)], 'usb_identity_unavailable'),
                ([(LIST, USB_ROWS), (BM, RAW_ID), (IP_QUERY, failed)], 'wlan_ipv4_unavailable_or_ambiguous'),
                ([(LIST, USB_ROWS), (BM, RAW_ID), (IP_QUERY, WLAN + '\n' + WLAN.replace(IP, '192.0.2.99'))],
                 'wlan_ipv4_unavailable_or_ambiguous')):
            with self.subTest(reason=reason):
                result = self.run_operation(steps)
                self.assertEqual(('manual_required', reason, None, False), tuple(result[key] for key in (
                    'status', 'reason', 'connect_key', 'mode_switch_attempted')))
                self.assertEqual('manual_wireless_debugging_ip_port', result['fallback'])

    def test_refuses_online_conflict_and_rejects_post_connect_mismatch(self):
        preamble = [(BM, RAW_ID), (IP_QUERY, WLAN)]
        conflict = self.run_operation([(LIST, USB_ROWS + f'{TARGET} TCP Connected\n'), *preamble,
                                       (TCP_BM, OTHER_ID)])
        self.assertEqual('tcp_identity_mismatch', conflict['reason'])
        self.assertFalse(conflict['mode_switch_attempted'])
        for value, reason in ((OTHER_ID, 'tcp_identity_mismatch'), ('', 'tcp_identity_unavailable')):
            with self.subTest(reason=reason):
                result = self.run_operation([
                    (LIST, USB_ROWS), *preamble, (MODE, 'Set device run mode successful.'),
                    (CONNECT, 'Connect OK'), (LIST, f'{TARGET} TCP Connected\n'), (TCP_BM, value),
                ])
                self.assertEqual(('manual_required', reason, None, False, True), tuple(result[key] for key in (
                    'status', 'reason', 'connect_key', 'identity_verified', 'mode_switch_attempted')))

    def test_failed_mode_ack_and_budget_or_stop_do_not_launch_later_commands(self):
        result = self.run_operation([(LIST, USB_ROWS), (BM, RAW_ID), (IP_QUERY, WLAN), (MODE, 'unknown response')])
        self.assertEqual('tmode_failed_or_unacknowledged', result['reason'])
        with patch('perfcollectharmony.wireless.time') as clock:
            clock.monotonic.side_effect = [100, 100, 121]
            self.assertEqual('preparation_timeout', self.run_operation([(LIST, USB_ROWS)])['reason'])
        stop = threading.Event()
        stop.set()
        self.assertEqual('cancelled', self.run_operation([], stop_event=stop)['status'])
