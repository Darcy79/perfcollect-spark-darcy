"""iOS target policy; device/SDK eligibility is enforced by the backend."""
import re
from perfcollect.capture.platform_capture_policy import ApplicationCapturePolicy

def ios_target_error(package, pattern):
    if pattern or not isinstance(package, str) or not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', package):
        return '请输入有效的iOS应用Bundle ID，不支持Android进程模式。'
    return None

IOS_CAPTURE_POLICY = ApplicationCapturePolicy(
    target_error=ios_target_error,
    connection_label='USB',
    target_prompt='请选择应用，并保持被测场景在手机前台。',
)
