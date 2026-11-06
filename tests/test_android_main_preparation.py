"""Entry-point tests use real AndroidPreparation with injected device dependencies."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
import main
from android_preparation import AndroidPreparation
from capture_session import CaptureSession


class AndroidMainPreparationTests(unittest.TestCase):
    def run_preparation(self, stage):
        session = CaptureSession()
        adb = Mock(serial='USB')
        resolver = Mock(pid=7, proc_name='example.app')
        resolver.resolve.return_value = 7
        collectors = Mock(return_value={k:Mock() for k in ('fps','cpu','mem','net')})
        cores = Mock(return_value=8)
        device = Mock(return_value={})
        if stage == 'cancel_resolve':
            resolver.resolve.side_effect = lambda: (session.request_stop(), 7)[1]
        elif stage == 'cancel_cores':
            cores.side_effect = lambda _: (session.request_stop(), 8)[1]
        elif stage == 'metadata_failure':
            device.side_effect = RuntimeError('metadata failed')
        preparation = AndroidPreparation(adb_factory=Mock(return_value=adb),
            connection_reader=lambda _: {'label':'USB', 'network_note':None},
            resolver_factory=Mock(return_value=resolver), collectors_factory=collectors,
            thermal_factory=Mock(), cores_reader=cores, device_reader=device)
        with tempfile.TemporaryDirectory() as folder:
            argv = ['main.py','--auto','--no-cpu-probe','--output',folder]
            with patch.object(sys,'argv',argv), patch('android_capture.load_config',return_value={'package':'example.app','process_pattern':''}), \
                 patch('android_capture.AndroidPreparation',return_value=preparation), patch('android_capture.CaptureSession',return_value=session), \
                 patch('android_capture.signal.signal'), patch('android_capture.configure_sampling') as sampling, \
                 patch('android_capture.AndroidRuntime') as runtime, contextlib.redirect_stdout(io.StringIO()):
                sampling.return_value = (None, {'cpu_probe':{'reason':'disabled'}}, {})
                if stage in ('sampling_failure', 'cleanup_failure'):
                    sampling.side_effect = RuntimeError('sampling failed')
                if stage == 'cleanup_failure':
                    adb.close_fps_shell.side_effect = OSError('close failed')
                if stage.endswith('failure'):
                    with self.assertRaisesRegex(RuntimeError, 'metadata failed' if stage == 'metadata_failure' else 'sampling failed') as error:
                        main.main()
                    if stage == 'cleanup_failure':
                        self.assertEqual(error.exception.android_cleanup_errors, ('close failed',))
                else:
                    main.main()
                runtime.assert_not_called()
                self.assertFalse(list(Path(folder).rglob('*.jsonl')))
                adb.close_fps_shell.assert_called_once()
        return collectors, cores, device

    def test_cancel_after_pid_does_not_construct_collectors(self):
        collectors, cores, _ = self.run_preparation('cancel_resolve')
        collectors.assert_not_called()
        cores.assert_not_called()

    def test_cancel_during_metadata_skips_remaining_queries(self):
        _, _, device = self.run_preparation('cancel_cores')
        device.assert_not_called()

    def test_metadata_failure_cleans_connection_without_output(self):
        self.run_preparation('metadata_failure')

    def test_sampling_failure_cleans_connection_without_output(self):
        self.run_preparation('sampling_failure')

    def test_secondary_cleanup_error_preserves_primary_error(self):
        self.run_preparation('cleanup_failure')
