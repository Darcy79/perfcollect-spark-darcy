import asyncio
import datetime
import inspect
import importlib.util
import json
from pathlib import Path
import sys
import threading
import time
import unittest
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.temperature_source import TemperatureSource, _default_factory
from perfcollectios.transport import TransportError


def evidence_receiver(records):
    def receive(record):
        records.append(record)
        return {"durable": True, "reference": {"response_seq": record["response_seq"]}}
    return receive


def durable_emit(observations):
    def emit(observation):
        observations.append(observation)
        return {"durable": True}
    return emit


class FakeLockdown:
    def __init__(self):
        self.close_calls = 0

    async def close(self):
        self.close_calls += 1


class FakeDiagnostics:
    def __init__(self, responses, *, enter_error=None, exit_error=None,
                 read_error=None, hang_read=False, hang_exit=False):
        self.responses = responses
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.read_error = read_error
        self.hang_read = hang_read
        self.hang_exit = hang_exit
        self.enter_calls = 0
        self.exit_calls = 0
        self.get_calls = 0

    async def __aenter__(self):
        self.enter_calls += 1
        if self.enter_error is not None:
            raise self.enter_error
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exit_calls += 1
        if self.hang_exit:
            await asyncio.Event().wait()
        if self.exit_error is not None:
            raise self.exit_error

    async def get_battery(self):
        index = self.get_calls
        self.get_calls += 1
        if self.read_error is not None:
            raise self.read_error
        if self.hang_read and index >= len(self.responses):
            await asyncio.Event().wait()
        if index < len(self.responses):
            return self.responses[index]
        return None

    async def shutdown(self):
        raise AssertionError("read-only source must not call shutdown")

    async def restart(self):
        raise AssertionError("read-only source must not call restart")

    async def sleep(self):
        raise AssertionError("read-only source must not call sleep")


def make_source(lockdown, service, evidence, **overrides):
    options = {
        "factory": lambda parent: service,
        "provenance": "synthetic",
        "source_version": "synthetic-temperature-v1",
        "interval_s": .001,
        "max_points": 1,
    }
    options.update(overrides)
    return TemperatureSource(lockdown, evidence_receiver(evidence), **options)


class TemperatureSourceTests(unittest.TestCase):
    def test_probe_default_does_not_import_sdk_connect_or_create_output(self):
        import builtins
        spec = importlib.util.spec_from_file_location('temperature_probe', ROOT / 'tools/probe_temperature_source.py')
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        original = builtins.__import__

        def forbid_sdk(name, *args, **kwargs):
            if name.startswith('pymobiledevice3'):
                raise AssertionError('default probe imported SDK')
            return original(name, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'must-not-exist'
            with patch('builtins.__import__', side_effect=forbid_sdk), patch.object(probe.subprocess, 'Popen') as popen:
                self.assertEqual(probe.main(['--output', str(output)]), 0)
                popen.assert_not_called()
            self.assertFalse(output.exists())

    def test_probe_injected_single_read_fsync_evidence_and_parent_close(self):
        spec = importlib.util.spec_from_file_location('temperature_probe', ROOT / 'tools/probe_temperature_source.py')
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        parent = FakeLockdown()
        parent.paired = True
        service = FakeDiagnostics([{'AdapterTemperature': 40, 'AdapterTemperatureUnit': 'c'}])

        async def connect(**kwargs):
            self.assertEqual(kwargs, {'serial': 'OFFLINE', 'connection_type': 'USB', 'autopair': False})
            return parent

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self.assertEqual(asyncio.run(probe.capture(output, 'OFFLINE', connect=connect,
                                                    factory=lambda _: service)), 0)
            report = json.loads((output / 'report.json').read_text(encoding='utf-8'))
            observation = json.loads((output / 'observations.jsonl').read_text(encoding='utf-8'))
            self.assertEqual(report['summary']['points'], 1)
            self.assertEqual(observation['availability'], 'unknown_sensor')
            self.assertEqual(observation['metrics'], {})
            ref = observation['raw_evidence_ref']
            self.assertEqual((output / ref['file']).stat().st_size, ref['length'])
            self.assertEqual((service.get_calls, service.exit_calls, parent.close_calls), (1, 1, 1))

    def test_adapter_generic_nested_and_substring_fields_are_unknown_sensors(self):
        responses = [
            {"AdapterTemperature": 40, "AdapterTemperatureUnit": "c"},
            {"Temperature": 40, "TemperatureUnit": "c"},
            {"IOPMPowerSource": {"Temperature": 40, "TemperatureUnit": "c"}},
            {"NotBatteryTemperature": 40, "NotBatteryTemperatureUnit": "c"},
            {"Temperature": 40, "TemperatureUnit": "c", "Sensor": "Battery"},
        ]

        async def exercise():
            evidence, observations = [], []
            service = FakeDiagnostics(responses)
            source = make_source(FakeLockdown(), service, evidence, max_points=len(responses))
            async with source:
                summary = await source.run(durable_emit(observations), threading.Event())
            return summary, evidence, observations

        summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual(summary['displayable_points'], 0)
        self.assertEqual(len(evidence), len(responses))
        for observation in observations:
            self.assertEqual(observation['metrics'], {})
            self.assertEqual(observation['availability'], 'unknown_sensor')
            diagnostic = observation['diagnostics'][0]
            self.assertEqual(diagnostic['sensor_kind'], 'unknown_sensor')
            self.assertIsNone(diagnostic['sensor_evidence_path'])
            self.assertIsNone(diagnostic['display_value_c'])
            self.assertEqual(diagnostic['native_value'], 40)
            self.assertEqual(diagnostic['native_unit'], 'c')

    def test_expired_acquisition_allows_independent_normal_close(self):
        class SlowClose(FakeDiagnostics):
            async def __aexit__(self, *args):
                await asyncio.sleep(.005)
                await super().__aexit__(*args)

        async def exercise():
            service = SlowClose([{}])
            source = make_source(FakeLockdown(), service, [], max_points=2,
                                 interval_s=.1, max_duration_s=.025, stop_timeout_s=.1)
            with self.assertRaises(TransportError) as ctx:
                async with source:
                    await source.run(lambda _: {'durable': True}, threading.Event())
            self.assertEqual(ctx.exception.code, 'timeout')
            self.assertNotIn('temperature_cleanup', ctx.exception.evidence)
            self.assertEqual(source.cleanup[-1]['status'], 'local_call_returned')
            self.assertEqual(service.exit_calls, 1)

        asyncio.run(exercise())

    def test_expired_acquisition_still_bounds_hanging_close_and_preserves_primary(self):
        async def exercise():
            service = FakeDiagnostics([{}], hang_exit=True)
            source = make_source(FakeLockdown(), service, [], max_points=2,
                                 interval_s=.1, max_duration_s=.025, stop_timeout_s=.02)
            with self.assertRaises(TransportError) as ctx:
                async with source:
                    await source.run(lambda _: {'durable': True}, threading.Event())
            self.assertEqual(ctx.exception.code, 'timeout')
            self.assertIn('temperature_cleanup', ctx.exception.evidence)
            self.assertEqual(source.cleanup[-1]['status'], 'failed')

        started = time.monotonic()
        asyncio.run(exercise())
        self.assertLess(time.monotonic() - started, 1)

    def test_single_service_incremental_delivery_explicit_units_and_legal_zero(self):
        lockdown = FakeLockdown()
        service = FakeDiagnostics([
            {"BatteryTemperature": 25000},
            {"BatteryTemperature": 3000, "BatteryTemperatureUnit": "millicelsius"},
            {"BatteryTemperature": 0, "BatteryTemperatureUnit": "C"},
        ])
        factory_calls = []
        clock_values = iter(range(1_000_000_000, 4_000_000_000, 1_000_000_000))

        def factory(parent):
            factory_calls.append(parent)
            return service

        async def exercise():
            evidence, observations = [], []
            source = TemperatureSource(lockdown, evidence_receiver(evidence), factory=factory,
                                       provenance="synthetic", source_version="fixture",
                                       clock=lambda: next(clock_values), interval_s=.001, max_points=3)

            def emit(observation):
                if len(observations) == 1:
                    self.assertLess(service.get_calls, 3)
                observations.append(observation)
                return {"durable": True}

            async with source:
                summary = await source.run(emit, threading.Event())
            return source, summary, evidence, observations

        source, summary, evidence, observations = asyncio.run(exercise())
        self.assertEqual((summary["status"], summary["termination_trigger"]), ("complete", "point_limit"))
        self.assertEqual((summary["responses"], summary["points"], summary["displayable_points"]), (3, 3, 2))
        self.assertEqual(factory_calls, [lockdown])
        self.assertEqual((service.enter_calls, service.get_calls, service.exit_calls), (1, 3, 1))
        self.assertEqual(lockdown.close_calls, 0)
        self.assertEqual(observations[0]["metrics"], {})
        self.assertEqual(observations[0]["availability"], "unverified")
        first = observations[1]["metrics"]["temperature.battery_c"]
        self.assertEqual(first["value"], 3)
        self.assertEqual(first["native_unit"], "millicelsius")
        self.assertEqual(first["display_unit"], "c")
        self.assertEqual(first["conversion_formula"], "native_value * 0.001")
        self.assertEqual(first["scope"], "device")
        self.assertIn("not SoC", first["reason"])
        self.assertEqual(observations[2]["metrics"]["temperature.battery_c"]["value"], 0)
        self.assertEqual([item["host_observed_monotonic_ns"] for item in observations],
                         [1_000_000_000, 2_000_000_000, 3_000_000_000])
        self.assertEqual([item["raw_evidence_ref"] for item in observations],
                         [{"response_seq": index} for index in range(3)])

    def test_missing_null_bool_string_nonfinite_and_unknown_unit_never_become_zero(self):
        service = FakeDiagnostics([
            None,
            {},
            {"BatteryTemperature": None},
            {"BatteryTemperature": True},
            {"BatteryTemperature": "30"},
            {"BatteryTemperature": float("nan")},
            {"BatteryTemperature": 25000},
        ])

        async def exercise():
            evidence, observations = [], []
            source = make_source(FakeLockdown(), service, evidence, max_points=7)
            async with source:
                await source.run(durable_emit(observations), threading.Event())
            return observations

        observations = asyncio.run(exercise())
        self.assertTrue(all(item["metrics"] == {} for item in observations))
        self.assertEqual([item["availability"] for item in observations],
                         ["temporarily_unavailable", "unsupported", "temporarily_unavailable",
                          "unknown", "unknown", "unknown", "unverified"])
        self.assertEqual(observations[5]["diagnostics"][0]["native_value"],
                         {"$type": "nonfinite_float", "value": "nan"})

    def test_kelvin_negative_celsius_and_multiple_candidates(self):
        service = FakeDiagnostics([
            {"BatteryTemperature": 273.15, "BatteryTemperatureUnit": "K"},
            {"BatteryTemperature": -5, "BatteryTemperatureUnit": "C"},
            {"Temperature": 30, "TemperatureUnit": "C", "BatteryTemperature": 31,
             "BatteryTemperatureUnit": "C"},
        ])

        async def exercise():
            observations = []
            source = make_source(FakeLockdown(), service, [], max_points=3)
            async with source:
                await source.run(durable_emit(observations), threading.Event())
            return observations

        observations = asyncio.run(exercise())
        self.assertEqual(observations[0]["metrics"]["temperature.battery_c"]["value"], 0)
        self.assertEqual(observations[1]["metrics"]["temperature.battery_c"]["value"], -5)
        self.assertEqual(observations[2]["metrics"], {})
        self.assertEqual(observations[2]["availability"], "ambiguous")
        self.assertEqual(len(observations[2]["diagnostics"]), 2)
        self.assertEqual(observations[2]["diagnostics"][1]["unit_evidence_path"], ["BatteryTemperatureUnit"])

    def test_evidence_is_bounded_to_temperature_metadata_and_encodes_types(self):
        timestamp = datetime.datetime(2026, 10, 28, 1, 2, 3, tzinfo=datetime.timezone.utc)
        response = {
            "BatteryTemperature": b"\x01\x02",
            "Sensor": timestamp,
            "SerialNumber": "must-not-be-retained",
            "Nested": {"BatteryTemperature": 2, "BatteryTemperatureUnit": "C", "DeviceName": "also-omitted"},
        }
        service = FakeDiagnostics([response])

        async def exercise():
            evidence, observations = [], []
            source = make_source(FakeLockdown(), service, evidence)
            async with source:
                await source.run(durable_emit(observations), threading.Event())
            return evidence, observations

        evidence, observations = asyncio.run(exercise())
        serialized = json.dumps(evidence, ensure_ascii=False)
        self.assertNotIn("must-not-be-retained", serialized)
        self.assertNotIn("also-omitted", serialized)
        paths = [field["path"] for field in evidence[0]["selected_fields"]]
        self.assertIn(["BatteryTemperature"], paths)
        self.assertIn(["Sensor"], paths)
        self.assertIn(["Nested", "BatteryTemperature"], paths)
        temperature = next(field for field in evidence[0]["selected_fields"] if field["path"] == ["BatteryTemperature"])
        self.assertEqual(temperature["value"]["$type"], "bytes")
        sensor = next(field for field in evidence[0]["selected_fields"] if field["path"] == ["Sensor"])
        self.assertEqual(sensor["value"]["utc_isoformat"], "2026-10-28T01:02:03+00:00")
        self.assertEqual(observations[0]["availability"], "ambiguous")

    def test_only_durable_evidence_and_observation_ack_count(self):
        for ack in (None, False, {"accepted": True}, {"durable": False}):
            with self.subTest(emit_ack=ack):
                service = FakeDiagnostics([{"BatteryTemperature": 30, "BatteryTemperatureUnit": "C"}])
                source = make_source(FakeLockdown(), service, [])

                async def exercise():
                    async with source:
                        await source.run(lambda observation: ack, threading.Event())

                with self.assertRaises(TransportError) as ctx:
                    asyncio.run(exercise())
                self.assertEqual(ctx.exception.code, "emit_failed")
                self.assertEqual(source.last_summary["points"], 0)
                self.assertEqual(source.last_summary["displayable_points"], 0)

        for ack in (None, {"accepted": True}, {"durable": True, "reference": {}}):
            with self.subTest(evidence_ack=ack):
                service = FakeDiagnostics([{}])
                source = TemperatureSource(FakeLockdown(), lambda record: ack,
                                           factory=lambda parent: service,
                                           provenance="synthetic", source_version="fixture")

                async def exercise():
                    async with source:
                        await source.run(lambda observation: {"durable": True}, threading.Event())

                with self.assertRaises(TransportError) as ctx:
                    asyncio.run(exercise())
                self.assertEqual(ctx.exception.code, "evidence_failed")
                self.assertEqual(source.last_summary["points"], 0)

    def test_stop_after_ack_preserves_point_without_another_read(self):
        stop = threading.Event()
        service = FakeDiagnostics([{"BatteryTemperature": 1, "BatteryTemperatureUnit": "C"},
                                   {"BatteryTemperature": 2, "BatteryTemperatureUnit": "C"}])

        async def exercise():
            observations = []
            source = make_source(FakeLockdown(), service, [], max_points=2)

            def emit(observation):
                observations.append(observation)
                stop.set()
                return {"durable": True}

            async with source:
                summary = await source.run(emit, stop)
            return summary, observations

        summary, observations = asyncio.run(exercise())
        self.assertEqual((summary["status"], summary["termination_trigger"]), ("cancelled", "stop_requested"))
        self.assertEqual((summary["points"], len(observations), service.get_calls), (1, 1, 1))

    def test_read_failure_partial_enter_and_cleanup_failure_preserve_primary(self):
        async def read_failure():
            service = FakeDiagnostics([], read_error=PermissionError("synthetic read denied"),
                                      exit_error=RuntimeError("close failed"))
            source = make_source(FakeLockdown(), service, [])
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaisesRegex(PermissionError, "synthetic read denied") as read_ctx:
            asyncio.run(read_failure())
        self.assertIn("temperature_cleanup", read_ctx.exception.temperature_cleanup_evidence)

        async def enter_failure():
            service = FakeDiagnostics([], enter_error=PermissionError("synthetic enter denied"),
                                      exit_error=RuntimeError("close failed"))
            source = make_source(FakeLockdown(), service, [])
            async with source:
                pass

        with self.assertRaisesRegex(PermissionError, "synthetic enter denied") as enter_ctx:
            asyncio.run(enter_failure())
        self.assertIn("temperature_cleanup", enter_ctx.exception.temperature_cleanup_evidence)

        async def close_failure():
            service = FakeDiagnostics([{}], exit_error=RuntimeError("close failed"))
            source = make_source(FakeLockdown(), service, [])
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as close_ctx:
            asyncio.run(close_failure())
        self.assertEqual(close_ctx.exception.code, "cleanup_failed")

    def test_read_timeout_slow_consumer_and_ignore_cancellation_are_bounded(self):
        async def read_timeout():
            service = FakeDiagnostics([], hang_read=True)
            source = make_source(FakeLockdown(), service, [], stage_timeout_s=.02, stop_timeout_s=.02)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as read_ctx:
            asyncio.run(read_timeout())
        self.assertEqual(read_ctx.exception.code, "timeout")

        async def slow_emit():
            service = FakeDiagnostics([{}])
            source = make_source(FakeLockdown(), service, [], stage_timeout_s=.02, stop_timeout_s=.02)

            async def emit(observation):
                await asyncio.sleep(1)
                return {"durable": True}

            async with source:
                await source.run(emit, threading.Event())

        with self.assertRaises(TransportError) as slow_ctx:
            asyncio.run(slow_emit())
        self.assertEqual(slow_ctx.exception.code, "timeout")

        async def ignore_cancel():
            service = FakeDiagnostics([{}])
            source = make_source(FakeLockdown(), service, [], stage_timeout_s=.02, stop_timeout_s=.02)

            async def emit(observation):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.Event().wait()

            async with source:
                await source.run(emit, threading.Event())

        started = time.monotonic()
        with self.assertRaises(TransportError) as ignore_ctx:
            asyncio.run(ignore_cancel())
        self.assertEqual(ignore_ctx.exception.code, "timeout")
        self.assertIn("temperature_cleanup", ignore_ctx.exception.evidence)
        self.assertLess(time.monotonic() - started, 1)

    def test_close_timeout_is_bounded_and_parent_lockdown_stays_open(self):
        async def exercise():
            lockdown = FakeLockdown()
            service = FakeDiagnostics([{}], hang_exit=True)
            source = make_source(lockdown, service, [], stop_timeout_s=.02)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())
            return lockdown

        started = time.monotonic()
        with self.assertRaises(TransportError) as ctx:
            asyncio.run(exercise())
        self.assertEqual(ctx.exception.code, "cleanup_failed")
        self.assertLess(time.monotonic() - started, 1)

    def test_response_and_total_evidence_budgets(self):
        async def large_response():
            service = FakeDiagnostics([{"BatteryTemperature": "x" * 2000}])
            source = make_source(FakeLockdown(), service, [], max_response_bytes=1024,
                                 max_evidence_bytes=1024)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as large_ctx:
            asyncio.run(large_response())
        self.assertEqual(large_ctx.exception.code, "budget_exceeded")

        async def total_budget():
            service = FakeDiagnostics([{"BatteryTemperature": 1}, {"BatteryTemperature": 2}])
            source = make_source(FakeLockdown(), service, [], max_points=2,
                                 max_response_bytes=1024, max_evidence_bytes=1024)
            async with source:
                await source.run(lambda observation: {"durable": True}, threading.Event())

        with self.assertRaises(TransportError) as total_ctx:
            asyncio.run(total_budget())
        self.assertEqual(total_ctx.exception.code, "budget_exceeded")

    def test_unsupported_selected_value_is_retained_but_not_projected(self):
        async def exercise():
            evidence, observations = [], []
            service = FakeDiagnostics([{"BatteryTemperature": object()}])
            source = make_source(FakeLockdown(), service, evidence)
            async with source:
                await source.run(durable_emit(observations), threading.Event())
            return evidence, observations

        with self.assertRaises(TransportError) as ctx:
            asyncio.run(exercise())
        self.assertEqual(ctx.exception.code, "protocol_error")

    def test_pinned_sdk_import_signature_and_default_factory_do_not_connect(self):
        from pymobiledevice3.services.diagnostics import DiagnosticsService

        self.assertEqual(list(inspect.signature(DiagnosticsService.get_battery).parameters), ["self"])
        self.assertEqual(list(inspect.signature(DiagnosticsService.ioregistry).parameters),
                         ["self", "plane", "name", "ioclass"])
        lockdown = FakeLockdown()
        service = _default_factory(lockdown)
        self.assertIsInstance(service, DiagnosticsService)
        self.assertIs(service.lockdown, lockdown)
        self.assertEqual(lockdown.close_calls, 0)
        self.assertIsNone(service._service)


if __name__ == "__main__":
    unittest.main()
