from dataclasses import asdict
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_labels import (AppLabelCache, RESOURCE_UNSUPPORTED_NOTICE,
    diagnose_label_response, parse_labels, label_projection)
from perfcollectharmony.hdc import CommandResult, HdcClient
from build_bridge_fixtures import fake_runner
from inspect_app_labels import inspect_saved_response, main


def response(text, **kwargs):
    return CommandResult(('synthetic-hdc', '-t', 'PHONE', 'shell', 'bm dump -a -l'), 0, text, '', **kwargs)


class LabelDiagnosticsTests(unittest.TestCase):
    def test_official_resource_notice_is_not_generic_bad_json_or_retail_proof(self):
        diagnosis = diagnose_label_response(response(RESOURCE_UNSUPPORTED_NOTICE))
        self.assertEqual('bundle_resource_reported_unsupported', diagnosis['reason'])
        self.assertEqual('label_response_unrecognized', diagnosis['legacy_reason'])
        self.assertEqual('unavailable', diagnosis['status'])
        self.assertEqual({}, diagnosis['labels'])

    def test_unresolved_references_and_ids_never_become_display_names(self):
        inputs = [('$string:app_name', {}, 'unresolved_resource_reference'),
                  ('@string/app_name', {}, 'unresolved_resource_reference'),
                  ('@16777216', {}, 'unresolved_resource_reference'),
                  (None, {'labelId': 16777216}, 'unresolved_resource_id'),
                  (16777216, {}, 'unresolved_resource_id'),
                  ('  ', {}, 'label_empty'), ('坏\ufffd名', {}, 'label_contains_replacement_character')]
        for value, extra, reason in inputs:
            with self.subTest(value=value):
                text = json.dumps([{'bundleName': 'com.example.app', 'label': value, **extra}])
                diagnosis = diagnose_label_response(response(text))
                app = label_projection([{'package': 'com.example.app'}], diagnosis['labels'], diagnostics=diagnosis)[0]
                self.assertEqual('com.example.app', app['display_name'])
                self.assertEqual(reason, app['label_metadata']['detail_reason'])
                self.assertFalse(app['label_metadata']['resource_resolution_attempted'])

    def test_bom_and_literal_names_are_preserved_without_alias_or_numeric_name_guessing(self):
        text = '\ufeff' + json.dumps([{'bundleName': 'com.example.app', 'label': '测试名称'},
                                    {'bundleName': 'com.example.numeric', 'label': '2048'}])
        self.assertEqual({'com.example.app': '测试名称', 'com.example.numeric': '2048'}, parse_labels(text))
        diagnosis = diagnose_label_response(response('[{"bundleName":"com.example.app","appName":"猜测名"}]'))
        self.assertIsNone(diagnosis['labels']['com.example.app'])

    def test_transport_failure_has_priority_over_even_valid_looking_json(self):
        text = '[{"bundleName":"com.example.app","label":"不能接纳的前缀"}]'
        for kwargs, code in (({'timed_out': True}, 'timeout'),
                             ({'output_limited': True}, 'output_budget_exceeded'),
                             ({'output_complete': False}, 'incomplete_transport')):
            diagnosis = diagnose_label_response(response(text, **kwargs))
            self.assertEqual(code, diagnosis['reason'])
            self.assertEqual({}, diagnosis['labels'])
            self.assertFalse(diagnosis['response_output_complete'])

    def test_unsupported_empty_unknown_shape_and_missing_package_have_distinct_details(self):
        for text, code in (('[Fail]unknown operation command', 'label_command_unsupported'),
                           ('error: unknown option --l', 'label_command_unsupported'),
                           ('', 'label_response_empty'), ('{}', 'label_response_schema_unrecognized')):
            self.assertEqual(code, diagnose_label_response(response(text))['reason'])
        diagnosis = diagnose_label_response(response('[]'))
        app = label_projection([{'package': 'com.example.app'}], diagnostics=diagnosis)[0]
        self.assertEqual('package_not_in_label_response', app['label_metadata']['detail_reason'])
        self.assertEqual('empty_label_array', diagnosis['reason'])

    def test_adapter_preserves_packages_and_detailed_failure_on_cache_hit_without_extra_commands(self):
        commands = []
        def runner(argv, timeout):
            commands.append(argv)
            return response(RESOURCE_UNSUPPORTED_NOTICE) if argv[-1] == 'bm dump -a -l' else fake_runner('online')(argv, timeout)
        adapter = HarmonyAdapter(HdcClient('synthetic-hdc', runner=runner))
        options = dict(include_labels=True, label_cache=AppLabelCache(), connection_scope='fresh',
                       language_scope='unverified-current', user_scope='unverified-current')
        first = adapter.apps('PHONE', **options); second = adapter.apps('PHONE', **options)
        for result in (first, second):
            self.assertEqual('complete', result['status'])
            self.assertEqual('com.example.app', result['apps'][0]['display_name'])
            self.assertEqual('bundle_resource_reported_unsupported', result['apps'][0]['label_metadata']['detail_reason'])
            self.assertEqual('label_response_unrecognized', result['apps'][0]['label_metadata']['reason'])
        self.assertEqual('hit', second['label_cache_status'])
        self.assertEqual(1, sum(argv[-1] == 'bm dump -a -l' for argv in commands))
        self.assertEqual(7, len(commands))  # First list/ps/aa/bm, then fresh list/ps/aa.
        self.assertNotIn('labels', second['evidence'])  # Cached evidence must not masquerade as a new response.

    def test_saved_evidence_cli_is_offline_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'saved.json'; out = Path(temp) / 'diagnosis.json'
            source.write_text(json.dumps({'evidence': {'labels': asdict(response(
                '[{"bundleName":"com.example.app","label":"$string:app_name"}]'))}}), encoding='utf-8')
            argv = ['--response', str(source), '--out', str(out), '--package', 'com.example.app']
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, main(argv))
            result = json.loads(out.read_text(encoding='utf-8'))
            self.assertEqual('unresolved_resource_reference', result['package_result']['reason'])
            self.assertFalse(result['device_commands_executed'])
            before = out.read_bytes()
            with redirect_stdout(io.StringIO()):
                self.assertEqual(2, main(argv))
            self.assertEqual(before, out.read_bytes())

    def test_saved_report_without_label_evidence_does_not_invent_a_successful_query(self):
        self.assertEqual('unresolved', inspect_saved_response(asdict(response('[]')))['status'])
        diagnosis = inspect_saved_response({'event': 'meta', 'device_info': {}}, 'com.example.app')
        self.assertEqual('missing_evidence', diagnosis['status'])
        incomplete = inspect_saved_response({'stdout': '[]', 'stderr': '', 'returncode': 0})
        self.assertEqual('label_transport_evidence_incomplete', incomplete['reason'])

