"""Harmony workspace rules, independent of the optional device SDK."""
import re

from perfcollect.capture.platform_capture_policy import ApplicationCapturePolicy


def harmony_target_error(package, pattern):
    if pattern or not isinstance(package, str) or not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+", package):
        return "请输入有效的Harmony应用包名，不支持Android进程模式。"
    return None


HARMONY_CAPTURE_POLICY = ApplicationCapturePolicy(
    target_error=harmony_target_error,
    connection_label="HDC（连接已验证）",
    target_prompt="请选择设备应用目录中的应用；未运行时先在手机打开，再重新探测。",
)
