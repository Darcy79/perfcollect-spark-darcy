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
        self.task=None;self.delivered+=1

    def snapshot(self):
        pending=None
        if self.task is not None:
            pending={'state':'pending'}
            if self.task.cancelled():pending={'state':'cancelled_consumption_unknown'}
            elif self.task.done():
                if self.task.exception() is not None:pending={'state':'error','type':type(self.task.exception()).__name__}
                else:
                    item=self.task.result();pending={'state':'completed_not_delivered'}
                    if isinstance(item,tuple) and len(item)==2:
                        kind,payload=item;pending['kind']=kind
                        if isinstance(payload,bytes):pending.update(length=len(payload),sha256=hashlib.sha256(payload).hexdigest())
        return {'read_calls':self.calls,'delivered_results':self.delivered,'poll_timeouts':self.timeouts,
            'cancel_requests':self.cancel_requests,'retained_result':pending,'delivery_failure':self.delivery_failure,
            'terminal_error':type(self.terminal).__name__ if self.terminal else None,
            'maximum_read_tasks':1,'unsettled':self.unsettled,'closed':self.closed}

    async def close(self,timeout=.1):
        if self.closed:return self.snapshot()
        if self.polling:raise RuntimeError('Settle Activity poll caller before closing its owner')
        if self.task is not None and not self.task.done():
            self.cancel_requests+=1;self.task.cancel()
            await asyncio.wait([self.task],timeout=timeout)
            self.unsettled=not self.task.done()
            # If cancellation raced with a returned result, keep that result;
            # never clear a successful task merely because cancel was requested.
        if self.budget_task is not None:
            if not self.budget_task.done():self.budget_task.cancel()
            await asyncio.gather(self.budget_task,return_exceptions=True)
        self.closed=True
        return self.snapshot()
