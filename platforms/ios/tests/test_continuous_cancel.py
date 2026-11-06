import asyncio
import json
from pathlib import Path
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
from perfcollectios.continuous_capture import run_continuous_metrics_owned
from perfcollectios.continuous_storage import Archive
from perfcollectios.continuous_native import ContinuousDecoder
from perfcollectios.continuous_projection import Projector
from test_continuous_sdk import MultiDvt
from test_continuous_storage import request
from long_activity_fixture import configuration,binding
from test_activity_stop_tail import guarded_sdk


class CancelTests(unittest.TestCase):
    def test_parent_cancel_preserves_unsettled_VM_and_explicit_prefix(self):
        async def run():
            entered=threading.Event();release=threading.Event();finished=threading.Event();archives=[];projectors=[];premature=[]
            original_feed=ContinuousDecoder.feed;original_close=ContinuousDecoder.close
            archive_init=Archive.__init__;projector_init=Projector.__init__
            def blocked(owner,*args):
                entered.set()
                try:release.wait(8);return original_feed(owner,*args)
                finally:finished.set()
            def close(owner):
                if entered.is_set() and not finished.is_set():premature.append(True)
                return original_close(owner)
            def archive_created(owner,*args,**kwargs):archive_init(owner,*args,**kwargs);archives.append(owner)
            def projector_created(owner,*args,**kwargs):projector_init(owner,*args,**kwargs);projectors.append(owner)
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory:
                dvt=MultiDvt();config={**configuration(Path(directory)/'capture'),**request()};config['continuous']['duration_s']=20
                try:
                    with (patch.object(ContinuousDecoder,'feed',blocked),patch.object(ContinuousDecoder,'close',close),
                          patch.object(Archive,'__init__',archive_created),patch.object(Projector,'__init__',projector_created)):
                        task=asyncio.create_task(run_continuous_metrics_owned(dvt,types.SimpleNamespace(budget=budget),config,
                            emit=lambda point:True,validate_target=binding))
                        async with asyncio.timeout(5):
                            while not entered.is_set():await asyncio.sleep(.02)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):await task
                        receipt=json.loads((Path(directory)/'capture/manifest.json').read_bytes())
                        self.assertEqual(receipt['stop_reason'],'parent_terminated')
                        self.assertTrue(receipt['unsettled_io_requires_parent_reap'])
                        self.assertEqual(premature,[])
                finally:
                    release.set()
                    async with asyncio.timeout(3):
                        while entered.is_set() and not finished.is_set():await asyncio.sleep(.02)
                    await asyncio.sleep(.05)
                    for projector in projectors:projector.close()
                    for archive in archives:
                        for source in archive.sources.values():source.close_files()
                        archive.close()
                    await dvt.close()
        asyncio.run(run())


if __name__=='__main__':unittest.main()
