"""Off-device verification of the local tunneld listing and USB ownership."""
import asyncio
import json
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from perfcollectios import tunneld_usb as route
from perfcollectios.transport import TransportError


def entry(interface="fe80::1%12", address="fd00::1", port=1234, origin=None):
    return {"interface": interface, "tunnel-address": address, "tunnel-port": port, "origin": origin}


class BorrowedUsbTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_selected_local_apple_usb_ncm_is_dialed(self):
        rsd = SimpleNamespace(connect=AsyncMock(), close=AsyncMock())
        factory = Mock(return_value=rsd)
        owner = route.BorrowedUsbTunneldRsd("wanted", factory)
        listing = {"wanted": [entry(), entry(), entry("fe80::1%13", "fd00::2"),
                             entry("usbmux-wanted-USB"), entry(origin="http://other"),
                             entry(address="::1"), entry(port=True)],
                   "other": [entry(address="fd00::3")]}
        with (patch.object(route, "_list_local_tunnels", new=AsyncMock(return_value=listing)),
              patch.object(route, "_windows_usb_interfaces", return_value={12}) as prove):
            self.assertIs(await owner.aopen(), rsd)
        prove.assert_called_once_with({12, 13})
        factory.assert_called_once_with(("fd00::1", 1234))
        self.assertEqual(owner.usb_interface_index, 12)
        await owner.aclose()
        await owner.aclose()
        rsd.close.assert_awaited_once()

    async def test_no_match_or_ambiguous_match_never_connects(self):
        for rows in ([], [entry("fe80::1%13")], [entry(), entry(address="fd00::2")]):
            with self.subTest(rows=rows):
                factory = Mock()
                with (patch.object(route, "_list_local_tunnels", new=AsyncMock(return_value={"wanted": rows})),
                      patch.object(route, "_windows_usb_interfaces", return_value={12})):
                    with self.assertRaises(TransportError) as failure:
                        await route.BorrowedUsbTunneldRsd("wanted", factory).aopen()
                self.assertEqual(failure.exception.evidence["phase"], "tunneld_usb_selection")
                factory.assert_not_called()

    async def test_cancelled_rsd_handshake_leaves_only_client_for_owner_cleanup(self):
        entered = asyncio.Event()
        async def connect():
            entered.set()
            await asyncio.Future()
        rsd = SimpleNamespace(connect=connect, close=AsyncMock())
        owner = route.BorrowedUsbTunneldRsd("wanted", Mock(return_value=rsd))
        with (patch.object(route, "_list_local_tunnels", new=AsyncMock(return_value={"wanted": [entry()]})),
              patch.object(route, "_windows_usb_interfaces", return_value={12})):
            task = asyncio.create_task(owner.aopen())
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await owner.aclose()
        rsd.close.assert_awaited_once()

    async def test_listing_uses_only_loopback_get_and_rejects_redirect_and_duplicate_json(self):
        body = json.dumps({"wanted": [entry()]}).encode()
        for status, payload in (("200 OK", body), ("302 Found", body), ("200 OK", b'{"dup": [], "dup": []}')):
            with self.subTest(status=status, payload=payload):
                reader = asyncio.StreamReader()
                reader.feed_data(f"HTTP/1.1 {status}\r\nContent-Length: {len(payload)}\r\n\r\n".encode()+payload)
                reader.feed_eof()
                writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock())
                with patch.object(asyncio, "open_connection", new=AsyncMock(return_value=(reader, writer))) as dial:
                    if status == "200 OK" and payload == body:
                        self.assertEqual(await route._list_local_tunnels(), {"wanted": [entry()]})
                    else:
                        with self.assertRaises(TransportError) as failure:
                            await route._list_local_tunnels()
                        self.assertEqual(failure.exception.code, "protocol_error")
                dial.assert_awaited_once_with("127.0.0.1", 49151)
                request = writer.write.call_args.args[0]
                self.assertTrue(request.startswith(b"GET / HTTP/1.1"))
                self.assertIn(b"x-tunneld-hops-remaining: 0", request)
                writer.close.assert_called_once()

    async def test_listing_deadline_closes_half_open_http_client(self):
        reader = asyncio.StreamReader()
        writer = SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock())
        with (patch.object(route, "TIMEOUT_S", .02),
              patch.object(asyncio, "open_connection", new=AsyncMock(return_value=(reader, writer)))):
            with self.assertRaises(TransportError) as failure:
                await route._list_local_tunnels()
        self.assertEqual(failure.exception.code, "timeout")
        writer.close.assert_called_once()


class UsbInterfaceProofTests(unittest.TestCase):
    def test_windows_uses_only_usb_apple_pnp_identifier_at_the_requested_index(self):
        data = (b"12|USB\\VID_05AC&PID_12A8&MI_03\\instance\r\n"
                b"13|PCI\\VEN_05AC&DEV_1234\\instance\r\n"
                b"14|USB\\VID_0BDA&PID_8153\\instance\r\n"
                b"16|USB\\VID_05AC&PID_12A8\\different-adapter\r\n")
        with (patch.dict(route.os.environ, {"SystemRoot": r"C:\Windows"}),
              patch.object(subprocess, "CREATE_NO_WINDOW", 0, create=True),
              patch.object(subprocess, "run", return_value=SimpleNamespace(stdout=data)) as run):
            self.assertEqual(route._windows_usb_interfaces({12, 13, 14}), {12})
        args, kwargs = run.call_args
        self.assertIn("InterfaceIndex=12 OR InterfaceIndex=13 OR InterfaceIndex=14", args[0][-1])
        self.assertEqual(kwargs["timeout"], route.TIMEOUT_S)
