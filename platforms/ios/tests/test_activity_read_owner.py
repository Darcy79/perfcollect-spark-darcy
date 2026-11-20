"""Deterministic consumed-but-not-returned cancellation, using real guard."""
import asyncio
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from perfcollectios.activity_read_owner import ActivityReadOwner,WAITING
from perfcollectios.dtx_budget import BudgetState

HERE=Path('docs-local/ios-activity-read-handoff-20261104')


class ReadOwnerTests(unittest.TestCase):
    def race(self,mode):
        async def run():
            state=BudgetState();q=asyncio.Queue(maxsize=2)
            await q.put(('data',b'unique-DATA'))
            consumed=asyncio.Event();release=asyncio.Event();original_wait=asyncio.wait
            async def controlled_wait(tasks,*args,**kwargs):
                result=await original_wait(tasks,*args,**kwargs)
                if any(getattr(task.get_coro(),'__qualname__','')=='Queue.get' for task in tasks):
                    consumed.set();await release.wait()
                return result
            async def read():return await state.guard(q.get())
            with patch.object(asyncio,'wait',controlled_wait):
                if mode=='old':
                    task=asyncio.create_task(state.guard(q.get()))
                    await consumed.wait();task.cancel()
                    with self.assertRaises(asyncio.CancelledError):await task
                    result={'returned':False,'queue_remaining':q.qsize(),'budget_error':state.error}
                else:
                    owner=ActivityReadOwner(read,budget=state)
                    waiting=asyncio.create_task(owner.poll(10 if mode=='cancel' else .001))
                    await consumed.wait()
                    if mode=='cancel':
                        waiting.cancel()
                        with self.assertRaises(asyncio.CancelledError):await waiting
                    else:self.assertIs(await waiting,WAITING)
                    self.assertEqual(q.qsize(),0);self.assertEqual(owner.calls,1)
                    self.assertFalse(owner.task.cancelled())
                    release.set()
                    item=await owner.poll(.5)
                    self.assertEqual(item,('data',b'unique-DATA'))
                    # Re-polling an uncommitted lease returns the exact same
                    # result and never starts a second queue reader.
                    self.assertIs(await owner.poll(0),item);self.assertEqual(owner.calls,1)
                    owner.commit();summary=await owner.close()
                    result={'returned':True,'queue_remaining':q.qsize(),'result_sha256':hashlib.sha256(item[1]).hexdigest(),
                        'budget_error':state.error,'owner':summary}
            return result
        return asyncio.run(run())

    def test_original_guard_consumed_result_is_lost_on_cancel(self):
        result=self.race('old');self.assertFalse(result['returned']);self.assertEqual(result['queue_remaining'],0)
        HERE.mkdir(exist_ok=True);(HERE/'before-cancel.json').write_text(json.dumps(result,indent=2),encoding='utf-8')

    def test_poll_timeout_retains_one_result_until_delivery(self):
        result=self.race('timeout');self.assertTrue(result['returned'])
        (HERE/'after-timeout.json').write_text(json.dumps(result,indent=2),encoding='utf-8')

    def test_cancelled_poll_does_not_cancel_consumed_read(self):
        result=self.race('cancel');self.assertTrue(result['returned'])
        (HERE/'after-cancel.json').write_text(json.dumps(result,indent=2),encoding='utf-8')

    def test_budget_failure_preserves_already_completed_result_then_raises(self):
        async def run():
            state=BudgetState();q=asyncio.Queue(maxsize=2);owner=ActivityReadOwner(q.get,budget=state)
            self.assertIs(await owner.poll(.001),WAITING)
            await q.put(('data',b'before-budget-failure'));await asyncio.sleep(0)
            error=state.reject('injected budget failure')
            item=await owner.poll(.01);self.assertEqual(item[1],b'before-budget-failure')
            owner.commit()
            with self.assertRaises(type(error)) as caught:await owner.poll(.01)
            self.assertIs(caught.exception,error)
            await owner.close()
        asyncio.run(run())

    def test_budget_failure_with_pending_read_keeps_it_for_same_owner_tail(self):
        async def run():
            state=BudgetState();q=asyncio.Queue(maxsize=2);owner=ActivityReadOwner(q.get,budget=state)
            self.assertIs(await owner.poll(.001),WAITING)
            error=state.reject('injected budget failure')
            with self.assertRaises(type(error)):await owner.poll(.01)
            self.assertEqual(owner.calls,1);self.assertFalse(owner.task.cancelled())
            await q.put(('data',b'tail'))
            self.assertEqual(await owner.poll(.1,monitor_budget=False),('data',b'tail'))
            owner.commit();await owner.close();self.assertEqual(owner.delivered,1)
        asyncio.run(run())

    def test_cancel_settle_retains_success_if_read_finishes_during_cancel(self):
        async def run():
            started=asyncio.Event()
            async def read():
                started.set()
                try:await asyncio.Event().wait()
                except asyncio.CancelledError:return ('data',b'completed-at-cancel')
            owner=ActivityReadOwner(read);await owner.poll(.001);await started.wait()
            summary=await owner.close()
            self.assertEqual(summary['retained_result']['state'],'completed_not_delivered')
            self.assertEqual(summary['retained_result']['sha256'],hashlib.sha256(b'completed-at-cancel').hexdigest())
            self.assertFalse(summary['unsettled'])
        asyncio.run(run())

    def test_concurrent_poll_is_rejected_without_a_second_read(self):
        async def run():
            q=asyncio.Queue(maxsize=2);owner=ActivityReadOwner(q.get)
            first=asyncio.create_task(owner.poll(10));await asyncio.sleep(0)
            with self.assertRaisesRegex(RuntimeError,'Concurrent'):await owner.poll(.01)
            self.assertEqual(owner.calls,1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):await first
            await q.put(('data',b'after-poll-cancel'))
            self.assertEqual(await owner.poll(.1),('data',b'after-poll-cancel'))
            owner.commit();await owner.close()
        asyncio.run(run())

    def test_failed_archive_preserves_current_and_one_prefetched_packet(self):
        async def run():
            queue=asyncio.Queue(maxsize=2)
            first=('data',b'first',10)
            second=('data',b'second',20)
            queue.put_nowait(first);queue.put_nowait(second)
            owner=ActivityReadOwner(queue.get)
            self.assertEqual(await owner.poll(1),first)
            owner.start_read_ahead()
            with self.assertRaises(RuntimeError):owner.start_read_ahead()
            await owner.ahead
            owner.reject_delivery('archive failed')
            receipt=await owner.close()
            self.assertEqual(receipt['delivered_results'],0)
            self.assertEqual(receipt['read_calls'],2)
            self.assertEqual(receipt['retained_result']['sha256'],hashlib.sha256(first[1]).hexdigest())
            self.assertEqual(receipt['retained_read_ahead']['sha256'],hashlib.sha256(second[1]).hexdigest())
            self.assertEqual(receipt,await owner.close())
        asyncio.run(run())


if __name__=='__main__':unittest.main()
