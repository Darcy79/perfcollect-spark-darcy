import unittest

from tools._miniapp_phase_sysmon import phase_processes


class MiniappPhaseTests(unittest.TestCase):
    def test_bundle_only_and_host_app_directory_extensions_are_candidates(self):
        root = '/var/containers/Bundle/Application/example/Main.app/'
        rows = [{'pid': 1, 'name': 'Main', 'bundleIdentifier': 'com.tencent.xin', 'realAppName': root + 'Main'},
                {'pid': 2, 'name': 'Extension', 'bundleIdentifier': 'com.tencent.xin.share'},
                {'pid': 3, 'name': 'Renderer', 'path': root + 'PlugIns/Renderer.appex/Renderer'},
                {'pid': 4, 'name': 'Extension', 'bundleIdentifier': 'com.tencent.xinfoo'},
                {'pid': 5, 'name': 'com.apple.WebKit.WebContent', 'uniqueID': 10}]
        selected = {row['pid']: row for row in phase_processes(rows)}
        self.assertEqual(set(selected), {1, 2, 3, 5})
        self.assertEqual(selected[2]['candidate_basis'], ['wechat_bundle_or_extension'])
        self.assertEqual(selected[3]['candidate_basis'], ['wechat_app_directory'])
        self.assertEqual(selected[5]['instance'], {'uniqueID': 10})
