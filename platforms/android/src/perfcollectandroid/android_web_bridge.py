"""Bind the existing Android workspace to the capture UI callback boundary."""
from perfcollect.capture.capture_ui import CaptureUI
from android_web_services import attach_android_services


def create_android_ui(args, output_dir, adb, process_pattern, prepared_web=None):
    from perfcollect.workbench.web import WebServer, open_browser_when_ready
    server = prepared_web if prepared_web is not None else WebServer(
        port=args.port, output_dir=output_dir)
    attach_android_services(server, adb, process_pattern)
    from android_workspace import ANDROID_CAPABILITIES
    server.set_status(capture_format="android-samples-v3", target_capabilities=ANDROID_CAPABILITIES.to_dict())
    port = server.port if prepared_web is not None else server.start()
    def close_workspace():
        if prepared_web is not None:
            server.preparation.closed.set()
    return CaptureUI(port=port, set_status=server.set_status, add_sample=server.add_sample,
        clear_latest=server.clear_latest, set_pending_target=server.set_pending_target,
        probe_candidates=server.probe_candidates, take_start_request=server.take_start_request,
        set_switch_callback=server.set_switch_callback, set_stop_callback=server.set_stop_callback,
        set_shutdown_callback=server.set_shutdown_callback, abort_label_resolve=server.abort_label_resolve,
        close_workspace=close_workspace, stop=server.stop,
        open_browser=lambda:open_browser_when_ready(port))
