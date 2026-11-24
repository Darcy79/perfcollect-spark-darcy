"""Offline checks for one-shot attribution and process-instance counter continuity."""
import asyncio
from collections import Counter
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from perfcollectios import wechat_network as network
from perfcollectios.ios_target_preparation import discovery_identity_key
from test_pcapd_cellular_probe import Connection, framed, packet

HOST = 300
HELPER = 400
OTHER = 500


def config(kind="usb", *, app=network.APP_ID, enabled=True):
    return {"app_id": app, network.FLAG: enabled, "transport": {"kind": kind, "serial": "fixture"},
            "continuous": {"sources": {"network": {"enabled": True}}}}


def client():
    return SimpleNamespace(udid="fixture", paired=True,
                           service=SimpleNamespace(mux_device=SimpleNamespace(connection_type="USB")))


class WechatProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_probe_reports_only_confirmed_interface_headers_and_closes_once(self):
        private = b"198.51.100.33 sensitive payload"
        frames = []
        for interface, pid, epid in ((b"pdp_ip1", HELPER, HOST), (b"en0", HELPER, OTHER),
                                     (b"utun8", HELPER, HOST), (b"en0", HOST, HOST)):
            raw = bytearray(packet(6, pid=pid, epid=epid, payload=private))
            raw[25:41] = interface.ljust(16, b"\0")
            frames.extend(framed(bytes(raw)))
        service = SimpleNamespace(service=Connection(frames), connect=AsyncMock(), close=AsyncMock())
        with patch.object(network.pcapd_sample, "preflight", return_value=lambda _: service), patch.object(
                network, "WINDOW_S", .035):
            status, pairs, probe = await network._scan(client(), asyncio.Event())
        self.assertEqual(status, "observed")
        self.assertEqual(pairs, Counter({(HELPER, HOST): 1, (HELPER, OTHER): 1, (HOST, HOST): 1}))
        self.assertNotIn(private.decode(), repr((pairs, probe)))
        self.assertNotIn("198.51.100.33", repr((pairs, probe)))
        self.assertLessEqual(probe["requested_read_bytes"], network.BYTE_LIMIT)
        service.connect.assert_awaited_once()
        service.close.assert_awaited_once()

    async def test_wireless_other_bundle_or_missing_acceptance_never_open_probe(self):
        for cfg, accepted, status in ((config("network"), True, "metadata_unavailable_for_transport"),
                                      (config("remote_pairing"), True, "metadata_unavailable_for_transport"),
                                      (config("rsd"), True, "metadata_unavailable_for_transport"),
                                      (config(app="app.example"), True, "not_requested"),
                                      (config(), False, "explicit_owned_target_binding_required")):
            with self.subTest(cfg=cfg, status=status), patch.object(network, "_scan", new=AsyncMock()) as scan:
                result = await network.prepare(cfg, HOST, client=client(), stop_event=None, before=[],
                    snapshot=AsyncMock(), instance_key=discovery_identity_key, accepted=accepted, startup_remaining=60)
                self.assertEqual(result["status"], status)
                scan.assert_not_awaited()

    async def test_members_across_bounded_observation_require_stable_instances_and_no_assumed_rollup(self):
        original = [{"pid": HOST, "uniqueID": 900}, {"pid": HELPER, "uniqueID": 999}]
        cases = (
            (original, Counter({(HELPER, HOST): 3}), "host_exclusivity_unproven"),
            (original, Counter({(HELPER, HOST): 3, (HELPER, OTHER): 1}), "other_effective_pid_observed"),
            ([original[0], {"pid": HELPER, "uniqueID": 998}], Counter({(HELPER, HOST): 3}),
             "member_instance_missing_or_changed"),
            ([*original, original[1]], Counter({(HELPER, HOST): 3}), "member_instance_missing_or_changed"),
            ([{"pid": HOST, "uniqueID": 901}, original[1]], Counter({(HELPER, HOST): 3}), "host_instance_unconfirmed"),
        )
        for after, pairs, reason in cases:
            pairs[HOST, OTHER] += 2
            with self.subTest(reason=reason), patch.object(network, "_scan", new=AsyncMock(
                    return_value=("observed", pairs, {}))) as scan:
                snapshot = AsyncMock(return_value=after)
                result = await network.prepare(config(), HOST, client=client(), stop_event=None,
                    before=original, snapshot=snapshot, instance_key=discovery_identity_key, accepted=True,
                    startup_remaining=60)
                self.assertEqual(result["queried_pids"], [HOST])
                self.assertEqual(result["coverage"], "partial")
                self.assertEqual(len(result["observed_members"]), 1)
                member = result["observed_members"][0]
                self.assertEqual(member["pid"], HELPER)
                self.assertEqual(member["effective_pid"], HOST)
                self.assertEqual(member["matching_headers"], 3)
                self.assertFalse(member["included_in_counters"])
                self.assertEqual(member["exclusion_reason"], reason)
                scan.assert_awaited_once()
                snapshot.assert_awaited_once()


class CounterTests(unittest.TestCase):
    def test_earlier_warmup_gap_duplicate_reset_missing_and_new_instance_never_bridge(self):
        tracker = network.MainProcessDeltas()

        def sample(seq, rx, instance=1, warmup=False):
            entry = {"source_seq": seq, "observed_host_perf_ns": seq * 10 + 1}
            return tracker.update({"net.rx.bytes": rx}, instance, entry, warmup=warmup)["net.rx.bytes"]

        self.assertEqual(sample(0, 9999, warmup=True)["status"], "warmup")
        self.assertEqual(sample(1, 100)["status"], "initial")
        self.assertEqual(sample(2, 107)["delta_bytes"], 7)
        self.assertEqual(sample(2, 200)["status"], "duplicate_or_out_of_order")
        self.assertEqual(sample(3, 110)["delta_bytes"], 3)
        self.assertEqual(sample(5, 115)["status"], "discontinuous")
        self.assertEqual(sample(6, 90)["status"], "counter_reset")
        self.assertEqual(sample(7, None)["status"], "missing")
        self.assertEqual(sample(8, 110)["status"], "initial")
        self.assertEqual(sample(9, 150, instance=2)["status"], "instance_changed")
        self.assertEqual(sample(10, 160, instance=2)["delta_bytes"], 10)
        tracker.clear()
        self.assertEqual(sample(11, 170, instance=2)["status"], "initial")
