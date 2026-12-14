"""Public selection lifetime; process discovery and measurements belong to adapters."""
from copy import deepcopy
import threading
import time
import uuid

PROCESS_SELECTION = 'platform_process'


class PlatformProcessTargets:
    def __init__(self, backend, serial, stop, *, clock=time.monotonic):
        self.backend, self.serial, self.stop, self.clock = backend, serial, stop, clock
        self.lock = threading.Lock()
        self.io_lock = threading.Lock()
        self.generation = 0
        self.cache = None

    def invalidate(self):
        with self.lock:
            self.generation += 1
            self.cache = None

    @staticmethod
    def error(message):
        return {'ok': False, 'error': str(message), 'candidates': []}

    def probe(self, context, force=False):
        if not self.io_lock.acquire(blocking=False):
            return self.error('正在读取候选，请等待当前操作结束。')
        try:
            return self._probe(context, force)
        finally:
            self.io_lock.release()

    def _probe(self, context, force=False):
        _, pattern, package = context
        if not pattern:
            result = {'ok': True, 'direct': True, 'target': package, 'candidates': []}
            if getattr(self.backend, 'supports_application_readiness', False) is True:
                try:
                    ready = self.backend.application_readiness(self.serial, package, self.stop, force=force)
                    if not isinstance(ready, dict) or type(ready.get('ok')) is not bool:
                        raise ValueError('后端未返回明确的应用进程状态。')
                    if type(ready.get('running')) is bool:
                        result['target_running'] = ready['running']
                    result.update(ok=ready['ok'], presentation={'notice':ready.get('notice') or '请确认应用运行状态。'})
                except Exception as exc:
                    result.update(ok=False, presentation={'notice':str(exc)})
            plan = getattr(self.backend, 'default_capture_window', None)
            if isinstance(plan, dict):
                result['capture_rounds']=plan['rounds']
                result['capture_start_label']=plan.get('start_label')
                result.setdefault('presentation',{}).setdefault('notice',
                    getattr(self.backend,'capture_notice',None) or
                    '普通应用短测：'+str(plan['rounds'])+'轮CPU/内存，完成后自动结束，也可提前停止。')
            return result
        if pattern != PROCESS_SELECTION:
            return self.error('不支持的进程选择模式。')
        with self.lock:
            if not force and self.cache and self.cache['context'] == context and self.clock()-self.cache['at'] < 30:
                return deepcopy(self.cache['result'])
            self.generation += 1
            generation = self.generation
            self.cache = None
        try:
            options = {'measure': force} if getattr(self.backend, 'supports_quick_process_list', False) is True else {}
            result = self.backend.process_candidates(self.serial, package, self.stop, **options)
            if not result.get('ok'):
                return self.error(result.get('error') or '候选探测失败。')
            rows = result.get('candidates', [])
            if len(rows) > 128:
                raise ValueError('候选数量超过128个。')
            tokens, public, seen = {}, [], set()
            for row in rows:
                pid = row['pid']
                if type(pid) is not int or pid <= 0 or pid in seen:
                    raise ValueError('候选PID无效或重复。')
                seen.add(pid)
                token = uuid.uuid4().hex
                tokens[token] = deepcopy(row)
                public.append({k: deepcopy(v) for k, v in row.items() if k != 'selection'})
                public[-1].update(selection_id=token, recommended=row.get('recommended') is True)
            result = {**result, 'candidates': public}
            with self.lock:
                if generation != self.generation or self.stop.is_set():
                    return self.error('目标或设备已切换，请重新探测。')
                self.cache = {'context': context, 'at': self.clock(), 'result': result, 'tokens': tokens}
            return deepcopy(result)
        except Exception as exc:
            return self.error(exc)

    def _resolve(self, context, token):
        # Never silently probe/reselect when an old credential expires.
        cached = self.cache
        if (self.stop.is_set() or not cached or cached['context'] != context or
                not 0 <= self.clock()-cached['at'] < 30 or token not in cached['tokens']):
            raise ValueError('候选选择已失效，请重新探测并选择。')
        return deepcopy(cached['tokens'][token])

    def select_token(self, context, token):
        with self.lock:
            if self.io_lock.locked():
                return None, '候选读取尚未结束，请稍候。'
            try:
                row = self._resolve(context, token)
                return {'name': context[2], 'pid': row['pid'], 'selected_process': row['selection'],
                        'capture_route': self.cache['result'].get('capture_route')}, None
            except (ValueError, KeyError) as exc:
                return None, str(exc)

    def select(self, context, pid):
        if context[1] or pid not in (None, ''):
            return None, '请选择当前候选标识，不能直接提交PID。'
        if not context[2]:
            return None, '请先选择应用。'
        return {'name': context[2], 'pid': None}, None

    def observe_token(self, context, token):
        if not self.io_lock.acquire(blocking=False):
            return self.error('正在读取候选，请等待当前操作结束。')
        try:
            return self._observe_token(context, token)
        finally:
            self.io_lock.release()

    def _observe_token(self, context, token):
        with self.lock:
            try:
                row = self._resolve(context, token)
            except ValueError as exc:
                return self.error(exc)
            generation = self.generation
        try:
            result = self.backend.observe_process(self.serial, context[2], row['selection'], self.stop)
        except Exception as exc:
            return self.error(exc)
        with self.lock:
            if generation != self.generation or self.stop.is_set():
                return self.error('目标或设备已切换，本次观测不再显示。')
            if result.get('ok') and self.cache:
                for candidate in self.cache['result']['candidates']:
                    if candidate['selection_id'] == token:
                        candidate['observation'] = deepcopy(result.get('observation'))
            return deepcopy(result)
