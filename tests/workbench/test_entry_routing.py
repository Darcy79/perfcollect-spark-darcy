"""Public bootstrap must not import or initialize Android collection eagerly."""
from pathlib import Path
import subprocess
import sys
import unittest

COLLECTOR = Path(__file__).resolve().parents[2] / 'collector'

class EntryRoutingTests(unittest.TestCase):
    def check_child(self, code):
        result = subprocess.run([sys.executable, '-c', code], cwd=COLLECTOR,
                                capture_output=True, text=True, timeout=10,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_import_entry_does_not_load_android_device_modules(self):
        self.check_child('import main,sys; assert not ({"adb","android_capture","android_runtime","cpu_probe"} & set(sys.modules)); assert not any(m.startswith("platforms.android") for m in sys.modules)')

    def test_workspace_bootstrap_does_not_start_android_capture(self):
        self.check_child('''import main, sys, types
sys.argv=['main.py','--web','--no-browser']
sys.modules['perfcollect.workbench.workspace']=types.SimpleNamespace(run_workspace=lambda args,capture:'workspace')
assert main.main()=='workspace'
assert 'android_capture' not in sys.modules
''')

    def test_confirmed_device_routes_to_android_with_same_options(self):
        self.check_child('''import main, sys, types
seen=[]
def capture(args,on_error,web,serial):
 seen.append((args.package,args.interval,web,serial,callable(on_error)))
 return 'android'
sys.modules['android_capture']=types.SimpleNamespace(run_android_capture=capture)
sys.argv=['main.py','--web','--package','example.game','--interval','0.5']
assert main.main('web','USB')=='android'
assert seen==[('example.game',0.5,'web','USB',True)]
''')
