import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.request import urlopen
from urllib.error import HTTPError

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from platform_export import export_model, render_platform_html
from web import WebServer


def report():
    return [{'event':'meta','format':'perfcollect-platform-v1','platform':'harmonyos','session_id':'fixture','execution':'synthetic'},
            {'event':'session_end','payload':{'status':'failed','reason':'target mismatch'}}]


class PlatformExportTests(unittest.TestCase):
    def test_unfinished_and_android_legacy_are_not_mislabeled(self):
        with self.assertRaisesRegex(ValueError,'尚未收尾'):export_model(report()[:1])
        with self.assertRaisesRegex(ValueError,'仅支持'):export_model([{'event':'meta'}])

    def test_failure_and_untrusted_text_are_preserved_without_script_injection(self):
        rows=report();attack='</script><script>window.injected=true</script>'
        rows[0]['device_info']={'model':attack}
        rows.insert(1,{'event':'diagnostic','payload':{'raw_evidence':'MUST_NOT_EMBED_RAW'}})
        html=render_platform_html(rows)
        self.assertNotIn(attack,html)
        self.assertNotIn('MUST_NOT_EMBED_RAW',html)
        self.assertIn('target mismatch',html)
        self.assertIn('PerfPlatformCards.render',html)
        self.assertIn('PerfPlatformSummary.render',html)
        self.assertIn('\\u003c/script',html)

    def test_http_export_is_read_only_and_uses_report_path_validation(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'fixture.jsonl';content=''.join(json.dumps(r)+'\n' for r in report())
            path.write_text(content,encoding='utf-8')
            server=WebServer(port=0,output_dir=root);port=server.start()
            try:
                with urlopen(f'http://127.0.0.1:{port}/api/platform-html?name=fixture.jsonl') as response:
                    self.assertIn('text/html',response.headers['Content-Type'])
                    self.assertIn(b'target mismatch',response.read())
                with self.assertRaises(HTTPError) as error:
                    urlopen(f'http://127.0.0.1:{port}/api/platform-html?name=../outside.jsonl')
                self.assertEqual(error.exception.code,400)
                self.assertEqual(path.read_text(encoding='utf-8'),content)
                self.assertEqual(len(list(Path(root).iterdir())),1)
            finally:server.stop()
