"""Actual pinned SDK fragment/allocator/Tap audit injections, no phone."""
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import types
import unittest
import shutil
import threading
from unittest.mock import patch

from perfcollectios.receive_audit import ReceiveAudit,AuditError,Journal
from perfcollectios.receive_audit_verify import verify_receive_archive
from perfcollectios import activity_long_capture as long,activity_frame_probe as probe
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt
from long_activity_fixture import ContinuousData,LongDvt,configuration,binding

HERE=Path('docs-local/ios-receive-continuity-20261104')


def wire(identifier,payload,*,channel=-1,conversation=0,split=False):
    from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
    from pymobiledevice3.dtx.fragment import DTXFragment
    message=DTXMessage(type=DTXMessageType.DATA,identifier=identifier,channel_code=channel,conversation_index=conversation)
    message.payload_data=memoryview(payload);raw=b''.join(message.chunks())
    if not split:return [DTXFragment(index=0,count=1,data_size=len(raw),identifier=identifier,channel_code=channel,conversation_index=conversation,payload=memoryview(raw))]
    middle=len(raw)//2
    return [DTXFragment(index=0,count=3,data_size=len(raw),identifier=identifier,channel_code=channel,conversation_index=conversation),
        DTXFragment(index=1,count=3,data_size=middle,identifier=identifier,channel_code=channel,conversation_index=conversation,payload=memoryview(raw[:middle])),
        DTXFragment(index=2,count=3,data_size=len(raw)-middle,identifier=identifier,channel_code=channel,conversation_index=conversation,payload=memoryview(raw[middle:]))]


def send(dvt,fragments):
    for fragment in fragments:dvt.dtx._reader.feed_data(b''.join(fragment.chunks()))


class ReceiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.data=ContinuousData()

    async def setup_audit(self,root):
        dvt=DynamicDvt(b'');audit=ReceiveAudit(root/'audit');audit.attach(dvt)
        session=probe._make_sdk_session(dvt,probe.Limits(),python_parser=False)
        await session.prepare();audit.bind(session)
        # Same real serial queue/gates, but no source producer for injections.
        session.install_read_gate()
        return dvt,audit,session

    async def persist_one(self,session,audit,seq):
        kind,payload=await asyncio.wait_for(session.read(),.5)
        token=audit.received(kind,payload,seq)
        ref={'file':'payloads.bin','seq':seq,'offset':0,'length':len(payload),'sha256':hashlib.sha256(payload).hexdigest()}
        audit.archived(token,seq,kind,{'file':'payloads.jsonl','offset':0,'length':1,'sha256':'a'*64},ref)
        return payload

    async def finish(self,dvt,audit,session):
        # Real cancel reply includes a queued plist tail: consume it before detach.
        closing=asyncio.create_task(session.close());seq=100
        while not closing.done() or session.has_stop_tail_pending():
            try:kind,payload=await asyncio.wait_for(session.read(),.02)
            except TimeoutError:continue
            except EOFError:await closing;break
            except Exception as exc:
                if type(exc).__name__=='QueueShutDown':await closing;break
                raise
            seq+=1;token=audit.received(kind,payload,seq)
            audit.archived(token,seq,kind,{'file':'tail.jsonl','offset':0,'length':1,'sha256':'b'*64})
        await closing;session.cleanup_observers();await dvt.close()
        return audit.close(owner_closed=True)

    def exercise(self,fn):
        async def run():
            with guarded_sdk(),tempfile.TemporaryDirectory() as temp:
                dvt,audit,session=await self.setup_audit(Path(temp))
                try:return await fn(dvt,audit,session)
                finally:
                    if not audit.closed:
                        session.cleanup_observers();await dvt.close();audit.close(owner_closed=True)
                    destination=HERE/'injections'/self._testMethodName
                    destination.mkdir(parents=True,exist_ok=True)
                    for path in audit.root.iterdir():
                        if path.is_file():shutil.copyfile(path,destination/path.name)
                    (destination/'case.json').write_text(json.dumps({'device_operations':False,'case':self._testMethodName,
                        'archive_refs_are_unit_test_tokens':True,'summary':audit.summary},indent=2),encoding='utf-8')
        return asyncio.run(run())

    def test_normal_sparse_identifiers_other_channel_and_stop_tail(self):
        async def run(dvt,audit,session):
            send(dvt,wire(100,b'first'));self.assertEqual(await self.persist_one(session,audit,1),b'first')
            # A reply on channel 0 consumes an unrelated connection identifier.
            dvt.rpc_reply(500,None)
            send(dvt,wire(900,b'second'));self.assertEqual(await self.persist_one(session,audit,2),b'second')
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'consistent_observed',summary)
            self.assertTrue(summary['wrappers_restored']);self.assertEqual(summary['incomplete']['pending_messages'],0)
            self.assertEqual(summary['archived_DATA_bytes'],11)
            self.assertLessEqual(summary['journal']['peak_writer_records'],64)
            self.assertNotIn('_perfcollect_fragment_observer',dvt.dtx._reader.__dict__)
        self.exercise(run)

    def test_fragment_indices_reordered_are_reassembled_and_hash_linked(self):
        async def run(dvt,audit,session):
            parts=wire(101,b'fragmented-body',split=True)
            send(dvt,[parts[0],parts[2],parts[1]])
            self.assertEqual(await self.persist_one(session,audit,1),b'fragmented-body')
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'consistent_observed',summary)
            events=[json.loads(line) for line in (audit.root/'receive-events.jsonl').read_bytes().splitlines()]
            indices=[e['index'] for e in events if e['event']=='fragment_ready' and e['identifier']==101]
            self.assertEqual(indices,[0,2,1])
            self.assertEqual(sum(e['event']=='reassembly_link' for e in events if e.get('message')=='m2'),2)
        self.exercise(run)

    def test_later_message_overtakes_incomplete_same_channel_is_identified(self):
        async def run(dvt,audit,session):
            earlier=wire(100,b'earlier',split=True);later=wire(900,b'later')
            send(dvt,[earlier[0],*later,*earlier[1:]])
            self.assertEqual(await self.persist_one(session,audit,1),b'later')
            self.assertEqual(await self.persist_one(session,audit,2),b'earlier')
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertIn('target_completion_overtook_earlier_first_fragment',[e['kind'] for e in summary['issues']])
        self.exercise(run)

    def test_duplicate_complete_message_identity_is_not_certified(self):
        async def run(dvt,audit,session):
            fragments=wire(100,b'repeated');send(dvt,fragments);await self.persist_one(session,audit,1)
            send(dvt,fragments);await self.persist_one(session,audit,2)
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertIn('repeated_complete_identity',[e['kind'] for e in summary['issues']])
        self.exercise(run)

    def test_missing_body_fragment_remains_explicitly_incomplete(self):
        async def run(dvt,audit,session):
            send(dvt,wire(100,b'missing',split=True)[:2]);await asyncio.sleep(.03)
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertEqual(summary['incomplete']['fragment_groups'],1)
            self.assertEqual(summary['pending_fragment_examples'][0]['indices'],[0,1])
        self.exercise(run)

    def test_DATA_modified_between_DTX_and_tap_is_identified(self):
        async def run(dvt,audit,session):
            callback=session.service._channel.on_data
            async def corrupt(payload):return await callback(payload+b'changed')
            session.service._channel.on_data=corrupt
            send(dvt,wire(100,b'original'));await self.persist_one(session,audit,1)
            summary=await self.finish(dvt,audit,session)
            self.assertIn('DTX_to_tap_DATA_changed',[e['kind'] for e in summary['issues']])
        self.exercise(run)

    def test_source_read_reordering_or_missing_archive_is_identified(self):
        async def run(dvt,audit,session):
            send(dvt,wire(100,b'one'));send(dvt,wire(200,b'two'))
            one=await session.read();two=await session.read()
            audit.received(*two,1)
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertIn('source_receive_content_or_order_changed',[e['kind'] for e in summary['issues']])
            self.assertGreater(summary['incomplete']['pending_messages'],0)
        self.exercise(run)

    def test_actual_SDK_capture_full_pipeline_and_outer_restore(self):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as temp:
                root=Path(temp);stop=asyncio.Event();dvt=LongDvt(self.data,count=3,interval=.6,stop=stop)
                audit=ReceiveAudit(root/'audit');audit.attach(dvt)
                session=probe._make_sdk_session(dvt,probe.Limits(),python_parser=False);points=[]
                try:
                    result=await long.run_long_180s_owned(dvt,types.SimpleNamespace(budget=budget),configuration(root/'capture'),
                        emit=lambda p:points.append(p) or True,validate_target=binding,stop_event=stop,_session=session,receive_audit=audit)
                finally:await dvt.close()
                summary=audit.close(owner_closed=True)
                self.assertEqual(result['status'],'stopped',result)
                self.assertEqual(summary['status'],'consistent_observed',summary)
                self.assertEqual(summary['archived_messages'],result['durability']['confirmed_source_messages'])
                self.assertEqual(summary['archived_DATA_bytes'],result['durability']['confirmed_DATA_bytes'])
                self.assertEqual(len(points),3)
                self.assertEqual(result['source_termination']['integrity']['status'],'local_cancel_reply_and_queues_drained')
                HERE.mkdir(exist_ok=True)
                verified=verify_receive_archive(audit.root,root/'capture')
                self.assertEqual(verified['status'],'consistent_observed',verified)
                self.assertEqual(verified['DATA_messages_wire_reconstructed'],15)
                # Independent verifier must reject omitted/reordered journal rows.
                original=(audit.root/'receive-events.jsonl').read_bytes()
                lines=original.splitlines(keepends=True)
                (audit.root/'receive-events.jsonl').write_bytes(b''.join([lines[0],*lines[2:]]))
                with self.assertRaises(ValueError):verify_receive_archive(audit.root,root/'capture')
                (audit.root/'receive-events.jsonl').write_bytes(original)
                destination=HERE/'normal-flow'
                destination.mkdir(exist_ok=True)
                shutil.copytree(audit.root,destination/'audit',dirs_exist_ok=True)
                shutil.copytree(root/'capture',destination/'capture',dirs_exist_ok=True)
                (HERE/'normal-SDK-receipt.json').write_text(json.dumps({'device_operations':False,'capture':result,'receive_audit':summary},indent=2),encoding='utf-8')
        asyncio.run(run())

    def test_other_channel_fragment_interleaving_does_not_imply_target_gap(self):
        async def run(dvt,audit,session):
            from pymobiledevice3.services.dvt.instruments.tap import TapService
            other=await dvt.dtx.open_channel('other.audit',TapService)
            earlier=wire(100,b'target',split=True)
            unrelated=wire(200,b'other',channel=-other._channel.code,split=True)
            send(dvt,[earlier[0],unrelated[0],unrelated[2],earlier[1],unrelated[1],earlier[2]])
            self.assertEqual(await self.persist_one(session,audit,1),b'target')
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'consistent_observed',summary)
        self.exercise(run)

    def test_fragment_identifier_collision_across_channels_is_explicit(self):
        async def run(dvt,audit,session):
            one=wire(100,b'one',split=True);two=wire(100,b'two',channel=-7,split=True)
            send(dvt,[one[0],two[0]])
            await asyncio.sleep(.04)
            session.cleanup_observers();await dvt.close();summary=audit.close(owner_closed=True)
            self.assertNotEqual(summary['status'],'consistent_observed')
            self.assertIn('SDK_identifier_reassembly_collision',[x['kind'] for x in summary['issues']])
            self.assertEqual(summary['reader_error']['type'],'DTXProtocolError')
        self.exercise(run)

    def test_duplicate_body_fragment_preserves_original_reader_error(self):
        async def run(dvt,audit,session):
            parts=wire(100,b'repeated',split=True);send(dvt,[parts[0],parts[1],parts[1]])
            await asyncio.sleep(.04)
            session.cleanup_observers();await dvt.close();summary=audit.close(owner_closed=True)
            self.assertIn('duplicate_fragment_index',[x['kind'] for x in summary['issues']])
            self.assertEqual(summary['reader_error']['type'],'DTXProtocolError')
        self.exercise(run)

    def test_bounded_backpressure_keeps_two_slot_queues_and_order(self):
        async def run(dvt,audit,session):
            for i in range(7):send(dvt,wire(100+i*10,bytes([i])))
            await asyncio.sleep(.04)
            values=[await self.persist_one(session,audit,i+1) for i in range(7)]
            self.assertEqual(values,[bytes([i]) for i in range(7)])
            self.assertEqual(session.service.messages.maxsize,2)
            self.assertEqual(session.service._channel._queue.maxsize,2)
            self.assertGreater(session.source_waits,0)
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'consistent_observed',summary)
        self.exercise(run)

    def test_cancelled_tap_wait_has_no_phantom_receive(self):
        async def run(dvt,audit,session):
            task=asyncio.create_task(session.read());await asyncio.sleep(.01);task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
            send(dvt,wire(100,b'after-cancel'));await self.persist_one(session,audit,1)
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'consistent_observed',summary)
        self.exercise(run)

    def test_record_capacity_fails_explicitly_and_restores_instance_hooks(self):
        async def run():
            with guarded_sdk(),tempfile.TemporaryDirectory() as temp:
                dvt=DynamicDvt(b'');audit=ReceiveAudit(Path(temp)/'audit',limits={'records':6})
                audit.attach(dvt)
                session=probe._make_sdk_session(dvt,probe.Limits(),python_parser=False)
                try:
                    try:await session.prepare();audit.bind(session)
                    except Exception:pass
                finally:
                    session.cleanup_observers();await dvt.close();summary=audit.close(owner_closed=True)
                self.assertEqual(summary['status'],'failed')
                self.assertIn('capacity',summary['journal']['fault'])
                self.assertNotIn('_perfcollect_fragment_observer',dvt.dtx._reader.__dict__)
        asyncio.run(run())

    def test_slow_writer_queue_overflow_is_finite_and_never_claims_continuity(self):
        entered=threading.Event();release=threading.Event()
        original=Journal._write_raw
        def blocked(owner,raw):entered.set();release.wait(3);return original(owner,raw)
        with tempfile.TemporaryDirectory() as temp,patch.object(Journal,'_write_raw',blocked):
            audit=ReceiveAudit(Path(temp)/'audit',limits={'writer_records':2})
            self.assertTrue(entered.wait(1))
            try:
                audit.record('one');audit.record('two')
                with self.assertRaises(AuditError):audit.record('overflow')
            finally:release.set();summary=audit.close()
            self.assertEqual(summary['status'],'failed')
            self.assertEqual(summary['journal']['peak_writer_records'],2)
            self.assertFalse(summary['journal']['unsettled'])

    def test_writer_disk_error_is_preserved_in_summary(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(Journal,'_write_raw',side_effect=OSError('injected audit disk error')):
            audit=ReceiveAudit(Path(temp)/'audit')
            audit.journal.thread.join(1)
            summary=audit.close()
            self.assertEqual(summary['status'],'failed')
            self.assertIn('injected audit disk error',summary['journal']['fault'])

    def test_diagnostic_duration_is_explicit_and_short_window_bound_enforced(self):
        async def run():
            for duration in (19,31,True):
                with self.assertRaises(ValueError):
                    await long.run_receive_diagnostic_owned(None,None,{},emit=lambda x:True,validate_target=binding,receive_audit=object(),duration_s=duration)
        asyncio.run(run())

    def test_fragment_metadata_count_change_is_not_hidden_by_SDK_assembly(self):
        async def run(dvt,audit,session):
            parts=wire(100,b'count-changed',split=True)
            parts[1].count=4;parts[2].count=4
            send(dvt,parts);self.assertEqual(await self.persist_one(session,audit,1),b'count-changed')
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertIn('fragment_count_changed',[e['kind'] for e in summary['issues']])
        self.exercise(run)

    def test_parent_cancel_with_incomplete_fragment_is_inconclusive_and_restores(self):
        async def run(dvt,audit,session):
            send(dvt,wire(100,b'incomplete',split=True)[:1]);await asyncio.sleep(.02)
            await dvt.close();session.cleanup_observers();summary=audit.close(owner_closed=True)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertEqual(summary['incomplete']['fragment_groups'],1)
            self.assertTrue(summary['wrappers_restored'])
        self.exercise(run)

    def test_two_diagnostics_never_patch_other_connections_or_global_SDK(self):
        async def run():
            with guarded_sdk(),tempfile.TemporaryDirectory() as temp:
                from pymobiledevice3.dtx.fragment import DTXFragment
                original_read=DTXFragment.read
                one=DynamicDvt(b'');two=DynamicDvt(b'')
                original_two_process=two.dtx._process_message
                audit=ReceiveAudit(Path(temp)/'audit');audit.attach(one)
                self.assertIs(DTXFragment.read,original_read)
                self.assertEqual(two.dtx._process_message,original_two_process)
                self.assertNotIn('_perfcollect_fragment_observer',two.dtx._reader.__dict__)
                await one.close();await two.close();audit.close(owner_closed=True)
        asyncio.run(run())

    def test_unsettled_audit_writer_is_reported_for_parent_reap(self):
        entered=threading.Event();release=threading.Event();original=Journal._write_raw
        def blocked(owner,raw):entered.set();release.wait(3);return original(owner,raw)
        with tempfile.TemporaryDirectory() as temp,patch.object(Journal,'_write_raw',blocked):
            audit=ReceiveAudit(Path(temp)/'audit',limits={'close_s':.05})
            self.assertTrue(entered.wait(1))
            try:
                summary=audit.close()
                self.assertEqual(summary['status'],'failed')
                self.assertTrue(summary['journal']['unsettled'])
            finally:release.set();audit.journal.thread.join(1)

    def test_body_from_another_channel_is_flagged_before_SDK_silently_uses_it(self):
        async def run(dvt,audit,session):
            parts=wire(100,b'cross-channel-body',split=True)
            parts[1].channel_code=-7;parts[2].channel_code=-7
            send(dvt,parts)
            # Pinned SDK accepts these body headers by identifier alone.
            self.assertEqual(await self.persist_one(session,audit,1),b'cross-channel-body')
            summary=await self.finish(dvt,audit,session)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertIn('fragment_without_matching_first',[x['kind'] for x in summary['issues']])
            self.assertIn('incomplete_reassembly',[x['kind'] for x in summary['issues']])
        self.exercise(run)

    def test_cancel_during_partial_fragment_body_is_never_certified(self):
        async def run(dvt,audit,session):
            fragment=wire(100,b'partially-received')[0]
            chunks=fragment.chunks()
            dvt.dtx._reader.feed_data(bytes(chunks[0])+bytes(chunks[1][:3]))
            await asyncio.sleep(.02)
            await dvt.close();session.cleanup_observers();summary=audit.close(owner_closed=True)
            self.assertEqual(summary['status'],'inconclusive')
            self.assertEqual(summary['incomplete']['partial_fragment_read'],1)
            self.assertEqual(summary['unfinished_header']['identifier'],100)
            self.assertEqual(summary['incomplete']['unread_transport_bytes'],3)
        self.exercise(run)


if __name__=='__main__':unittest.main()
