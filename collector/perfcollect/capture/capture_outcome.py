"""Capture completion is distinct from report export and measurement validity."""
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class CaptureOutcome:
    status: str
    reason: str
    samples: int | None = None
    error: str | None = None

    def __post_init__(self):
        if self.status not in ('complete', 'cancelled', 'failed'):
            raise ValueError('Invalid capture outcome')
        if self.samples is not None and (type(self.samples) is not int or self.samples < 0):
            raise ValueError('Invalid sample count')

    def to_dict(self):
        return asdict(self)


def invoke_capture(capture):
    """Normalize backend return/exception; never infer success from a file path."""
    try:
        result = capture()
        if not isinstance(result, CaptureOutcome):
            return CaptureOutcome('failed', 'missing_outcome', error='采集后端未返回明确的结束结果。')
        return result
    except (Exception, SystemExit) as error:
        return CaptureOutcome('failed', 'capture_error', error=str(error))


def completion_message(outcome, exports=None):
    if outcome.status == 'failed':
        return f'采集准备或运行失败：{outcome.error or outcome.reason}。已有记录不会被覆盖。'
    if exports and any(item.get('status') == 'failed' for item in exports.get('artifacts', [])):
        return '采集已结束，但部分报告产物生成失败；原始记录已保留。'
    if outcome.status == 'cancelled':
        if outcome.samples and outcome.reason in ('user_stop', 'user_requested'):
            return None
        if outcome.samples:
            return f'采集已取消，已保存 {outcome.samples} 个样本；可查看已保存记录。'
        return '采集已取消，未完成正式采样。'
    if outcome.samples == 0:
        return '采集流程已结束，但没有有效采样点，请勿将此记录作为性能结论。'
    return None
