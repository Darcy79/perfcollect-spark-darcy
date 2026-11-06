"""iOS target policy; device/SDK eligibility is enforced by the backend."""
import re
from platform_capture_policy import ApplicationCapturePolicy

def ios_target_error(package, pattern):
    if pattern or not isinstance(package, str) or not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', package):
        return '请输入有效的iOS应用Bundle ID，不支持Android进程模式。'
    return None

IOS_CAPTURE_POLICY = ApplicationCapturePolicy(
    target_error=ios_target_error,
    connection_label='USB（实验性iOS采集路线）',
    target_prompt='请选择已运行的普通App。采集模式及窗口以当前后端说明为准；选择微信只表示宿主进程，不证明独立小程序归属。',
)
