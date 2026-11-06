"""Machine-readable observations, not device support or accuracy certification."""
from __future__ import annotations

FAILURE_CODES = ('tool_missing', 'tool_unavailable', 'device_unauthorized',
    'device_unavailable', 'target_disappeared', 'target_mismatch', 'target_unresolved', 'permission_denied', 'timeout',
    'output_budget_exceeded', 'incomplete_transport', 'invalid_batch',
    'stop_waiting', 'cancelled', 'unknown_failure', 'probe_required')


def classify_failure(*, result=None, exception=None, reason='', state=None):
    text = (' '.join((reason, str(exception or ''),
                      result.combined_output if result is not None else ''))).lower()
    code = 'unknown_failure'
    if isinstance(exception, FileNotFoundError):
        code = 'tool_missing'
    elif result is not None and result.timed_out:
        code = 'timeout'
    elif result is not None and result.output_limited:
        code = 'output_budget_exceeded'
    elif result is not None and not result.output_complete:
        code = 'incomplete_transport'
    elif state == 'unauthorized' or any(s in text for s in ('unauthorized', 'not authorized', '未授权')):
        code = 'device_unauthorized'
    elif isinstance(exception, PermissionError) or any(s in text for s in ('permission denied', 'access denied', '权限不足')):
        code = 'permission_denied'
    elif state in ('offline', 'unknown') or any(s in text for s in ('device not founded', 'not match target', '没有可用', '未找到设备', '不可用')):
        code = 'device_unavailable'
    elif '采集响应目标不匹配' in text:
        code = 'target_mismatch'
    elif '采集响应目标身份缺失或无效' in text:
        code = 'target_unresolved'
    elif any(s in text for s in ('no such process', '目标包名未解析', 'pid 或包名发生变化', '进程实例变化')):
        code = 'target_disappeared'
    elif any(s in text for s in ('未找到可用的 hdc', '找不到指定的 hdc')):
        code = 'tool_missing'
    elif isinstance(exception, OSError) or 'hdc 无法运行' in text:
        code = 'tool_unavailable'
    elif any(s in text for s in ('时间戳', '轮数不符', '批次失败', '未报告完成')):
        code = 'invalid_batch'
    availability = ('permission_denied' if code == 'permission_denied' else
                    'unknown' if code in ('unknown_failure', 'invalid_batch', 'target_mismatch', 'target_unresolved') else 'temporarily_unavailable')
    return {'code': code, 'availability': availability,
            'evidence_kind': 'observed_local_exception' if exception is not None else 'response_or_reason_classification',
            'semantic_status': 'unverified', 'reason': reason or str(exception or '') or code,
            'remote_cleanup': 'unverified'}


def stop_state(stop_event, *, command_inflight=False):
    requested = bool(stop_event is not None and stop_event.is_set())
    return {'requested': requested, 'code': 'stop_waiting' if requested and command_inflight else
            'stop_requested' if requested else 'not_requested',
            'is_stopped': None, 'verified_upper_bound_seconds': None,
            'reason': 'Caller must observe collect return/finally and platform durable end separately.'}
