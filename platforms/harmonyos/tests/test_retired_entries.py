from contextlib import redirect_stderr
import importlib.util
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
from build_distribution import distribution_files


class RetiredEntryTests(unittest.TestCase):
    def test_python_entries_do_not_start_server_browser_or_child_process(self):
        for name in ('dashboard','serve_collector'):
            spec=importlib.util.spec_from_file_location('retired_'+name,ROOT/'tools'/(name+'.py'))
            module=importlib.util.module_from_spec(spec)
            with (patch('socket.socket',side_effect=AssertionError('no server')),
                    patch('webbrowser.open',side_effect=AssertionError('no browser')),
                    patch('subprocess.Popen',side_effect=AssertionError('no subprocess'))):
                spec.loader.exec_module(module)
                output=io.StringIO()
                with redirect_stderr(output):result=module.main(['--port','8081','--no-browser'])
            self.assertEqual(2,result)
            self.assertIn('[RETIRED]',output.getvalue())
            self.assertIn('shared PerfCollect',output.getvalue())

    def test_standalone_batch_launchers_are_not_distributed(self):
        for name in ('start_perfcollect.bat','start_dashboard.bat'):
            self.assertFalse((ROOT/name).exists())

    def test_distribution_keeps_diagnostics_and_library_compatibility(self):
        names={path.relative_to(ROOT).as_posix() for path in distribution_files(ROOT)}
        for name in ('tools/dashboard.py','tools/serve_collector.py','tools/capture_app_labels.py',
                     'tools/inspect_app_labels.py','tools/probe_harmony.py',
                     'src/perfcollectharmony/adapter.py','src/perfcollectharmony/web.py','start_probe.bat'):
            self.assertIn(name,names)
