"""Run the pinned SDK relay pump with in-memory streams; never open sockets."""
import ast
import asyncio
from contextlib import suppress
import hashlib
import importlib.metadata
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.dtx_budget import BudgetState
from perfcollectios.relay_evidence import install_relay_evidence
from perfcollectios.sdk_contract import contract

try:
    DIST = importlib.metadata.distribution("pymobiledevice3")
except importlib.metadata.PackageNotFoundError:
    DIST = None


@unittest.skipUnless(DIST is not None and DIST.version == "11.32.0", "Pinned SDK relay source unavailable")
class RelayEvidenceTests(unittest.TestCase):
    def bindings(self, mode):
        path = Path(DIST.locate_file("pymobiledevice3/remote/userspace_tunnel.py"))
        raw = path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         contract("sdk_contract_rsd_11_32_0.json")["modules"]["pymobiledevice3.remote.userspace_tunnel"]["sha256"])
        tree = ast.parse(raw)
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "UserspaceDialPlane")
        method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_relay_handler")
        ns = {"asyncio":asyncio, "suppress":suppress, "_CHUNK":65536, "SHUT_RDWR":2,
              "_fin_unsent":lambda sock:False}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])), str(path), "exec"), ns)

        class Socket:
            state = SimpleNamespace(name="CLOSE_WAIT")
            async def send(self, data): return len(data)-1 if mode == "short_send" else len(data)
            async def recv(self, n):
                if mode == "recv_error": raise ConnectionResetError(54, "synthetic reset")
                if mode in ("client_eof", "client_error", "short_send", "cancel"):
                    await device_done.wait()
                return b""
            def close(self): device_done.set()
            def shutdown(self, how): pass
        class Tun:
            async def connect_tcp(self, addr, port): return Socket()
        class Plane:
            _relay_handler = ns["_relay_handler"]
            def __init__(self):
                self._tun, self._device_addr, self._closed_socks = Tun(), "synthetic-no-address", set()
        class Tcp:
            async def wait_closed(self): await transport_done.wait()
        class Reader:
            sent = False
            async def read(self, n):
                if mode == "client_error": raise OSError(5, "synthetic client read failure")
                if mode == "short_send" and not self.sent:
                    self.sent = True
                    return b"synthetic data never retained"
                if mode in ("device_eof", "recv_error", "cancel"):
                    await client_done.wait()
                return b""
        class Writer:
            def write(self, data): pass
            async def drain(self): pass
            def can_write_eof(self): return True
            def write_eof(self): client_done.set()
            def close(self): client_done.set()
        device_done, client_done, transport_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        return (SimpleNamespace(UserspaceDialPlane=Plane, UserspaceTun=Tun),
                SimpleNamespace(RemotePairingTcpTunnel=Tcp), Reader(), Writer(), transport_done)

    def test_pinned_pump_eof_exceptions_and_short_send_keep_original_behavior(self):
        async def exercise(mode):
            user, tunnel, reader, writer, _ = self.bindings(mode)
            state = BudgetState()
            install_relay_evidence(user, tunnel, state)
            await asyncio.wait_for(user.UserspaceDialPlane()._relay_handler(123, reader, writer), 1)
            events = state.snapshot()["relay"]["events"]
            self.assertEqual(events[0]["kind"], "relay_begin")
            self.assertEqual(events[-1]["kind"], "relay_end")
            expected = {"device_eof":"pytcp_eof", "client_eof":"client_eof", "recv_error":"io_error",
                        "client_error":"io_error", "short_send":"short_send"}[mode]
            self.assertTrue(any(e["kind"] == expected for e in events), events)
            self.assertNotIn("synthetic data never retained", str(events))
            if mode == "recv_error":
                error = next(e for e in events if e["kind"] == "io_error")
                self.assertEqual(error["operation"], "pytcp_recv")
                self.assertEqual(error["errno"], 54)
        for mode in ("device_eof", "client_eof", "recv_error", "client_error", "short_send"):
            with self.subTest(mode=mode): asyncio.run(exercise(mode))

    def test_cancellation_and_outer_transport_end_remain_distinct(self):
        async def exercise():
            user, tunnel, reader, writer, transport_done = self.bindings("cancel")
            state = BudgetState()
            install_relay_evidence(user, tunnel, state)
            task = asyncio.create_task(user.UserspaceDialPlane()._relay_handler(123, reader, writer))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            self.assertIn("relay_cancelled", [e["kind"] for e in state.snapshot()["relay"]["events"]])
            transport_done.set()
            await tunnel.RemotePairingTcpTunnel().wait_closed()
            self.assertEqual(state.snapshot()["relay"]["events"][-1]["kind"], "outer_transport_wait_returned")
            for i in range(40): state.observe_relay("synthetic_terminal", index=i)
            snapshot = state.snapshot()["relay"]
            self.assertEqual(len(snapshot["events"]), 32)
            self.assertGreater(snapshot["events_omitted"], 0)
            self.assertEqual(snapshot["events"][-1]["index"], 39)
        asyncio.run(exercise())
