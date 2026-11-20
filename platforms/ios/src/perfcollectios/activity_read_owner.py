"""A single Activity read lease survives polling timeout and caller cancellation.

No generic RPC cancellation changes, no extra FIFO, no put-back. The completed
task owns its one result until the caller synchronously acknowledges delivery.
"""
import asyncio
import hashlib

WAITING=object()


class ActivityReadOwner:
    def __init__(self,read,*,budget=None):
        self.read=read;self.budget=budget;self.task=None;self.budget_task=None
        self.calls=self.delivered=self.timeouts=self.cancel_requests=0
        self.terminal=None;self.delivery_failure=None;self.closed=False;self.unsettled=False
        self.polling=False
        self.ahead=None

    def start_read_ahead(self):
        """Overlap one adapter read with durable processing of the delivered result."""
        if self.closed or self.polling or self.task is None or not self.task.done() or self.ahead is not None:
            raise RuntimeError('Read-ahead requires one completed, uncommitted delivery')
        if self.budget is not None and self.budget.failed.is_set():return
        self.ahead=asyncio.create_task(self.read(),name='CoreProfileReadAhead')
        self.calls+=1

    @property
    def pending(self):return self.task is not None

    def reject_delivery(self,reason):self.delivery_failure=str(reason)[:256]

    async def poll(self,timeout,*,monitor_budget=True):
        if self.polling:raise RuntimeError('Concurrent Activity read polls forbidden')
        self.polling=True
        try:return await self._poll(timeout,monitor_budget=monitor_budget)
        finally:self.polling=False

    async def _poll(self,timeout,*,monitor_budget):
        if self.closed:raise RuntimeError('Activity read owner closed')
        if self.delivery_failure:raise RuntimeError('Previous Activity read delivery failed; retained for terminal evidence')
        if self.terminal is not None:raise self.terminal
        if self.task is None:
            if monitor_budget and self.budget is not None and self.budget.failed.is_set():raise self.budget.error
            self.task=asyncio.create_task(self.read(),name='ActivityOwnedRead')
            self.calls+=1
        if monitor_budget and self.budget is not None and self.budget_task is None:
            self.budget_task=asyncio.create_task(self.budget.failed.wait(),name='ActivityBudgetSignal')
        watch=[self.task]
        if monitor_budget and self.budget_task is not None:watch.append(self.budget_task)
        # asyncio.wait never cancels watched tasks on timeout or caller cancel.
        await asyncio.wait(watch,timeout=max(0,timeout),return_when=asyncio.FIRST_COMPLETED)
        if self.task.done():
            if self.task.cancelled():raise asyncio.CancelledError()
            exc=self.task.exception()
            if exc is not None:
                self.task=None;self.terminal=exc
                if monitor_budget and self.budget is not None and self.budget.failed.is_set():
                    closed=any(t.__name__ in ('QueueShutDown','ConnectionTerminatedError','NotConnectedError') for t in type(exc).__mro__)
                    if closed:raise self.budget.error
                raise exc
            # Deliver a consumed result before reporting a simultaneous budget
            # failure. commit() retires it; the next poll reports that failure.
            return self.task.result()
        if monitor_budget and self.budget is not None and self.budget.failed.is_set():raise self.budget.error
        self.timeouts+=1
        return WAITING

    def commit(self):
        if self.polling:raise RuntimeError('Cannot commit while Activity poll is active')
        if self.task is None or not self.task.done() or self.task.cancelled() or self.task.exception() is not None:
            raise RuntimeError('No completed Activity result to commit')
        self.task,self.ahead=self.ahead,None
        self.delivered+=1

    @staticmethod
    def _retained(task):
        if task is None:return None
        if task.cancelled():return {'state':'cancelled_consumption_unknown'}
        if not task.done():return {'state':'pending'}
        if task.exception() is not None:return {'state':'error','type':type(task.exception()).__name__}
        item=task.result();result={'state':'completed_not_delivered'}
        if isinstance(item,tuple) and len(item) in (2,3):
            kind,payload=item[:2];result['kind']=kind
            if isinstance(payload,bytes):result.update(length=len(payload),sha256=hashlib.sha256(payload).hexdigest())
        return result

    def snapshot(self):
        result={'read_calls':self.calls,'delivered_results':self.delivered,'poll_timeouts':self.timeouts,
            'cancel_requests':self.cancel_requests,'retained_result':self._retained(self.task),'delivery_failure':self.delivery_failure,
            'terminal_error':type(self.terminal).__name__ if self.terminal else None,
            'maximum_read_tasks':1,'unsettled':self.unsettled,'closed':self.closed}
        if self.ahead is not None:result['retained_read_ahead']=self._retained(self.ahead)
        return result

    async def close(self,timeout=.1):
        if self.closed:return self.snapshot()
        if self.polling:raise RuntimeError('Settle Activity poll caller before closing its owner')
        reads=[task for task in (self.task,self.ahead) if task is not None and not task.done()]
        if reads:
            for task in reads:
                self.cancel_requests+=1;task.cancel()
            _,outstanding=await asyncio.wait(reads,timeout=timeout)
            self.unsettled=bool(outstanding)
            # If cancellation raced with a returned result, keep that result;
            # never clear a successful task merely because cancel was requested.
        if self.budget_task is not None:
            if not self.budget_task.done():self.budget_task.cancel()
            await asyncio.gather(self.budget_task,return_exceptions=True)
        self.closed=True
        return self.snapshot()
