"""Android target probing and PID selection policy, independent of HTTP."""
import threading
import time
import uuid

from perfcollect.capture.target_monitor import TargetMismatchTracker


def present_android_targets(result):
    """Keep selection/evidence fields unchanged; supply Android-owned display text."""
    layer = result.get('layer') or {}
    presentation = {
        'title': '选择小游戏进程',
        'summary': ('游戏渲染层: ' + str(layer['name']) + '（AppBrandUI' + str(layer.get('appbrand_index')) + '）')
                   if layer.get('name') else '未识别到游戏渲染层（可手动选择候选进程）',
        'empty': '未找到候选进程：请先在手机上打开被测小游戏并保持前台，再点「重新探测」',
        'candidates': {},
    }
    for candidate in result.get('candidates') or []:
        presentation['candidates'][str(candidate.get('pid'))] = {
            'label': 'appbrand' + str(candidate.get('index') if candidate.get('index') is not None else '?') + '  ·  pid ' + str(candidate.get('pid')),
            'detail': '内存 ' + str(candidate.get('rss_mb') if candidate.get('rss_mb') is not None else '?') + ' MB · CPU增量 ' + str(candidate.get('cpu_delta_pct') if candidate.get('cpu_delta_pct') is not None else '?') + '%',
        }
    return {**result, 'presentation': presentation}


class AndroidTargetQueries:
    def __init__(self, queries_provider, clock=time.monotonic):
        self.queries_provider = queries_provider
        self.clock = clock
        self._lock = threading.Lock()
        self._generation = 0
        self._selection_epoch = uuid.uuid4().hex
        self._cache = None

    def invalidate(self):
        with self._lock:
            self._generation += 1
            self._selection_epoch = uuid.uuid4().hex
            self._cache = None

    def probe(self, context, force=False):
        adb, pattern, target = context
        if not pattern:
            return {'ok': True, 'direct': True, 'target': target, 'candidates': [],
                    'layer': {'name': None, 'appbrand_index': None}}
        with self._lock:
            generation = self._generation
            epoch = self._selection_epoch
            cached = self._cache
            if not force and cached and cached[0] is adb and cached[1:3] == (pattern, target) and self.clock() - cached[3] < 8:
                return cached[4]
        if adb is None:
            result = self._error('看板未连接采集器（离线模式无法探测进程）')
        else:
            try:
                query = self.queries_provider().probe_candidates
                if target == TargetMismatchTracker.WECHAT_PACKAGE:
                    result = query(adb, pattern, wechat_package=target)
                else:
                    result = query(adb, pattern)
            except Exception as error:
                result = self._error(f'探测失败: {error}')
        result = present_android_targets(result)
        result['candidates'] = [{**candidate, 'selection_id': f'{epoch}:{candidate.get("pid")}'}
                                for candidate in result.get('candidates') or []]
        with self._lock:
            if generation != self._generation:
                return self._error('目标或设备已切换，请重新探测。')
            self._cache = (adb, pattern, target, self.clock(), result)
        return result

    @staticmethod
    def _error(message):
        return {'ok': False, 'error': message, 'candidates': [],
                'layer': {'name': None, 'appbrand_index': None}}

    def select_token(self, context, token):
        if not context[1]:
            return None, '当前目标无需候选选择标识。'
        result = self.probe(context)
        for candidate in result.get('candidates') or []:
            if candidate.get('selection_id') == token:
                return {'pid': candidate['pid'], 'name': candidate.get('name')}, None
        return None, '候选选择已失效，请重新探测并选择。'

    def select(self, context, pid):
        _, pattern, target = context
        if not pattern:
            if not target:
                return None, '请先选择要采集的应用'
            return {'pid': None, 'name': target}, None
        try:
            pid = int(pid)
        except (ValueError, TypeError):
            return None, 'pid 非法'
        result = self.probe(context)
        candidates = {item.get('pid'): item for item in (result.get('candidates') or [])}
        if not candidates:
            return None, result.get('error') or '没有可用的候选进程（请先刷新探测）'
        if pid not in candidates:
            return None, f'pid {pid} 不在当前候选列表中（请刷新探测后重新选择）'
        return {'pid': pid, 'name': candidates[pid].get('name')}, None
