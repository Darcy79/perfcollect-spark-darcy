"""WebView2 capture window with independently owned capture/history services."""
import argparse
import json
import logging
from html import escape
from logging.handlers import RotatingFileHandler
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import desktop_update
import sys
import threading
import time
from urllib.parse import urlsplit
import webbrowser

from desktop_runtime import (ROOT, InstanceLock, ServiceProcess, capture_environment,
                             publish_ready, request, runtime_dir)


class Desktop:
    def __init__(self, output, state):
        self.output, self.state = Path(output).resolve(), state
        self.window = None
        self.capture = None
        self.history = None
        self.closing = False
        self.can_close = False
        self.history_lock = threading.Lock()
        self.update_lock = threading.Lock()
        self.capture_lock = threading.Lock()
        self.startup_error = None
        self.startup_failed = False
        self.page_visible = False
        self.loading_view = None

    def notify(self, message, error=False):
        if self.window:
            try:
                self.window.evaluate_js('window.PerfDesktopToast && window.PerfDesktopToast(' +
                    json.dumps(message) + ', ' + ('true' if error else 'false') + ')')
            except Exception:
                logging.exception('Window notification failed')

    def activate(self):
        if self.window and (self.page_visible or self.loading_view):
            if os.name == 'nt':
                from perfcollect.workbench.desktop_window import bring_to_front
                bring_to_front(self.window)
            else:
                self.window.restore()
                self.window.show()

    def on_shown(self):
        if not self.closing:
            self.activate()

    def before_show(self):
        if os.name == 'nt':
            from perfcollect.workbench.desktop_window import StartupView
            self.loading_view = StartupView(self.window)

    def prepare_capture_service(self):
        with self.capture_lock:
            if self.closing or self.capture is not None:
                return
            python, env = capture_environment()
            self.capture = self.new_capture_service(python, env, self.state / 'capture.json')

    def new_capture_service(self, python, env, ready_file):
        return ServiceProcess([python, '-u', '-B', str(ROOT / 'collector/main.py'),
            '--web', '--no-browser', '--port', '0', '--output', str(self.output),
            '--desktop-ready-file', str(ready_file)], ready_file, self.state / 'capture.log', env=env)

    def prepare_ios_usb(self):
        if not self.update_lock.acquire(blocking=False):
            return {'ok': False, 'error': '已有准备或更新任务正在执行。'}
        replacement = None
        log = self.state / 'ios-usb-setup.log'
        try:
            self.require_idle()
            prep = request(self.capture.port, '/api/preparation', timeout=2)
            if prep.get('platform') != 'ios' or prep.get('preparation_action') != 'prepare_ios_usb':
                raise ValueError('请先选择需要准备环境的 iOS 设备页。')
            script = ROOT / 'platforms/ios/deployment/prepare-ios-usb.ps1'
            shell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
            with log.open('wb') as stream:
                subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                                '-File', str(script)], cwd=ROOT, stdin=subprocess.DEVNULL,
                               stdout=stream, stderr=subprocess.STDOUT, check=True, timeout=1200,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            # A user may have closed the window or selected another system during download.
            self.require_idle()
            if request(self.capture.port, '/api/preparation').get('platform') != 'ios':
                return {'ok': True}
            managed = dict(os.environ)
            for key in ('PERFCOLLECT_IOS_SOURCE', 'PERFCOLLECT_IOS_PYTHON'):
                managed.pop(key, None)
            python, env = capture_environment(environ=managed)
            if not env.get('PERFCOLLECT_IOS_PYTHON'):
                raise RuntimeError('准备后的 iOS 解释器未通过版本校验。')
            with tempfile.TemporaryDirectory(dir=self.state) as directory:
                replacement = self.new_capture_service(python, env, Path(directory) / 'ready.json')
                port = replacement.wait_ready()['port']
                result = request(port, '/api/platform?platform=ios', data=b'')
                if not result.get('ok'):
                    raise RuntimeError(result.get('error') or '无法恢复 iOS 设备发现。')
                with self.capture_lock:
                    self.require_idle()
                    snapshot = request(self.capture.port, '/api/preparation')
                    if snapshot.get('platform') != 'ios' or snapshot.get('busy'):
                        return {'ok': True}
                    old = self.capture
                    self.window.load_url(f'http://127.0.0.1:{port}/?desktop=1')
                    self.capture, replacement = replacement, None
                    old.stop()
                    old.close_log()
            return {'ok': True}
        except Exception:
            logging.exception('iOS USB preparation failed')
            return {'ok': False, 'error': f'iOS 环境准备失败，可检查网络后重试。日志：{log}'}
        finally:
            if replacement:
                replacement.stop()
                replacement.close_log()
            self.update_lock.release()

    def prepare_ios_device(self, serial):
        if not self.update_lock.acquire(blocking=False):
            return {'ok': False, 'error': '已有准备或更新任务正在执行。'}
        try:
            self.require_idle()
            state = request(self.capture.port, '/api/preparation', timeout=3)
            device = next((row for row in state.get('devices', [])
                           if row.get('serial') == serial and row.get('state') == 'device'
                           and row.get('transport') == 'usb'), None)
            if state.get('platform') != 'ios' or state.get('busy') or not device or not serial:
                raise ValueError('USB 设备已变化，请重新选择。')
            python, env = capture_environment()
            if not env.get('PERFCOLLECT_IOS_PYTHON'):
                raise ValueError('请先准备 iOS USB 环境。')
            env['PYTHONPATH'] = str(ROOT / 'platforms/ios/src')
            with (self.state / 'ios-device-setup.log').open('wb') as log:
                result = subprocess.run([python, '-B', '-m', 'perfcollectios.prepare_usb_device',
                                         '--udid', serial, '--parent-pid', str(os.getpid())],
                                        cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=log,
                                        encoding='utf-8', errors='replace', timeout=600,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            lines = result.stdout.strip().splitlines()
            reply = json.loads(lines[-1]) if lines else {}
            if result.returncode or reply.get('ok') is not True:
                raise ValueError(reply.get('error') or '设备准备未完成，请检查 USB 连接后重试。')
            return {'ok': True}
        except subprocess.TimeoutExpired:
            return {'ok': False, 'error': '设备准备超时，请检查设备上的授权提示后重试。'}
        except Exception as exc:
            logging.exception('iOS USB device preparation failed')
            return {'ok': False, 'error': str(exc)}
        finally:
            self.update_lock.release()

    def prepare_device_tool(self, platform, use_local=False):
        from perfcollect.workbench.desktop_device_tools import EXECUTABLES, prepare_device_tool
        if platform not in EXECUTABLES or type(use_local) is not bool or not self.workstation_origin():
            return {'ok': False, 'error': '请在设备准备页选择平台。'}
        if not self.update_lock.acquire(blocking=False):
            return {'ok': False, 'error': '已有准备或更新任务正在执行。'}
        try:
            self.require_idle()
            def selected():
                state = request(self.capture.port, '/api/preparation')
                return state.get('platform') == platform and state.get('preparation_action') == 'prepare_' + platform
            if not selected():
                raise ValueError('请重新选择需要准备的系统。')
            archive = None
            if use_local:
                import webview
                files = self.window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=False,
                                                       file_types=('ZIP (*.zip)',))
                if not files:
                    return {'ok': True}
                archive = files[0]
            prepare_device_tool(platform, archive)
            # Normal discovery runs periodically and picks up the new executable.
            return {'ok': True}
        except Exception as exc:
            logging.exception('Device tool preparation failed for %s', platform)
            return {'ok': False, 'error': f'工具准备失败：{exc}'}
        finally:
            self.update_lock.release()

    def show_ready_window(self):
        if self.closing or self.page_visible:
            return
        url = self.window.get_current_url() or ''
        if self.startup_failed or (self.capture and self.capture.port and
                url.startswith(f'http://127.0.0.1:{self.capture.port}/')):
            self.page_visible = True
            self.window.evaluate_js('''(() => {
                const body = document.body;
                const old = body.getAttribute('tabindex');
                body.setAttribute('tabindex', '-1');
                body.focus({preventScroll: true});
                if (old === null) body.removeAttribute('tabindex');
                else body.setAttribute('tabindex', old);
            })()''')
            if self.loading_view:
                self.loading_view.dismiss()
            self.window.show()

    def start_capture_service(self):
        try:
            if self.startup_error:
                raise self.startup_error
            self.prepare_capture_service()
            if self.closing or self.capture is None:
                return
            ready = self.capture.wait_ready()
            if not self.closing:
                self.window.load_url(f'http://127.0.0.1:{ready["port"]}/?desktop=1')
        except Exception as exc:
            logging.exception('Capture service startup failed')
            if self.capture:
                self.capture.stop()
            if not self.closing:
                self.startup_error, self.startup_failed = exc, True
                self.window.load_html(startup_error_page(exc))

    def open_history(self, href='/report.html'):
        parsed = urlsplit(href)
        if parsed.scheme or parsed.netloc or parsed.path != '/report.html':
            raise ValueError('Invalid history destination')
        with self.history_lock:
            if self.closing:
                return {'ok': False, 'error': '窗口正在退出。'}
            try:
                if self.history is None or self.history.process.poll() is not None:
                    if self.history:
                        self.history.close_log()
                    self.history = ServiceProcess([sys.executable, '-B', str(ROOT / 'collector/history_service.py'),
                        '--output', str(self.output), '--ready-file', str(self.state / 'history.json')],
                        self.state / 'history.json', self.state / 'history.log', owned=False)
                    self.history.wait_ready()
                url = f'http://127.0.0.1:{self.history.port}/report.html'
                if parsed.fragment:
                    url += '#' + parsed.fragment
                if not webbrowser.open(url):
                    raise RuntimeError('无法打开默认浏览器。')
                return {'ok': True}
            except Exception as exc:
                logging.exception('History launch failed')
                return {'ok': False, 'error': str(exc)}

    def workstation_origin(self):
        if self.closing or not self.capture or not self.capture.port:
            return False
        url = urlsplit(self.window.get_current_url() or '')
        return (url.scheme, url.netloc, url.path) == ('http', f'127.0.0.1:{self.capture.port}', '/')

    def update_available(self):
        try:
            return self.workstation_origin() and bool(desktop_update.check(ROOT))
        except Exception:
            logging.info('Update check unavailable', exc_info=True)
            return False

    def require_idle(self):
        if not self.workstation_origin():
            raise ValueError('工作台尚未就绪')
        status = request(self.capture.port, '/api/status', timeout=2)
        if status.get('running') or status.get('phase') != 'prepare':
            raise ValueError('请回到连接设备页后更新')

    def apply_update(self):
        if not self.update_lock.acquire(blocking=False):
            return {'ok': False, 'error': '正在更新'}
        job = None
        try:
            self.require_idle()
            offer = desktop_update.check(ROOT)
            if not offer:
                raise ValueError('当前没有可用更新')
            job = Path(tempfile.mkdtemp(prefix='.perfcollect-update-', dir=ROOT))
            desktop_update.stage(ROOT, job, offer)
            for module in ('desktop_update.py', 'desktop_runtime.py'):
                shutil.copyfile(ROOT / 'collector' / module, job / module)
            self.require_idle()
            subprocess.Popen([sys.executable, '-B', str(job / 'desktop_update.py'),
                              str(ROOT), str(job), str(self.state)], cwd=self.state,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            job = None
            self.on_closing()
            return {'ok': True}
        except Exception as exc:
            logging.exception('Update failed')
            return {'ok': False, 'error': str(exc)}
        finally:
            if job:
                shutil.rmtree(job, ignore_errors=True)
            self.update_lock.release()

    def on_closing(self):
        if self.can_close:
            return True
        if self.closing:
            return False
        self.closing = True
        # The native closing callback blocks the UI loop. In particular,
        # evaluate_js here deadlocks WebView2 waiting for its own UI thread.
        threading.Thread(target=self.finish_close, name='desktop-close', daemon=True).start()
        return False

    def finish_close(self):
        with self.capture_lock:
            capture = self.capture
        status = None
        if capture and capture.port and capture.process.poll() is None:
            try:
                status = request(capture.port, '/api/status', timeout=.5)
            except (OSError, ValueError):
                logging.info('Capture status unavailable during window close')
        if status and (status.get('running') or status.get('phase') in ('running', 'saving')):
            self.window.set_title('PerfCollect · 正在停止并保存…')
            self.notify('正在停止并保存，完成后窗口将自动关闭。')
        else:
            # Even an idle workstation owns a server and may own prepared device
            # connections. Keep graceful cleanup, but do not claim a report is saved.
            self.window.hide()
        with self.capture_lock:
            capture = self.capture
            if capture:
                capture.stop()
        if capture:
            while capture.process.poll() is None:
                time.sleep(.2)
            capture.close_log()
        self.can_close = True
        if self.loading_view:
            self.loading_view.dismiss()
        self.window.destroy()


class WindowAPI:
    """Native actions available to the workbench."""
    def __init__(self, desktop):
        self._desktop = desktop

    def check_update(self):
        return self._desktop.update_available()

    def prepare_ios_usb(self):
        return self._desktop.prepare_ios_usb()

    def prepare_ios_device(self, serial):
        return self._desktop.prepare_ios_device(serial)

    def prepare_device_tool(self, platform, use_local=False):
        return self._desktop.prepare_device_tool(platform, use_local)

    def apply_update(self):
        return self._desktop.apply_update()

    def open_history(self, href):
        return self._desktop.open_history(href)


def activation_server(desktop, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != '/activate' or self.headers.get('Authorization') != 'Bearer ' + token:
                self.send_error(403)
                return
            desktop.activate()
            payload = b'{"ok":true}'
            self.send_response(200)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name='desktop-activate').start()
    return server


def startup_error_page(error):
    return ('''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0e151d;
color:#dbe9f4;font:16px "Segoe UI",sans-serif}main{max-width:40em;padding:32px}
p{white-space:pre-wrap;overflow-wrap:anywhere}</style>
<main><h2>采集工作台启动失败</h2><p>''' + escape(str(error)) + '</p></main></html>')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', default=str(ROOT / 'collector/output'))
    parser.add_argument('--state-dir', help=argparse.SUPPRESS)
    args = parser.parse_args()
    state = Path(args.state_dir).resolve() if args.state_dir else runtime_dir()
    state.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(state / 'desktop.log', maxBytes=2 * 1024**2, backupCount=2, encoding='utf-8')
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        lock = InstanceLock(state / 'window.lock')
    except RuntimeError:
        for _ in range(50):
            try:
                info = json.loads((state / 'window.json').read_text(encoding='utf-8'))
                request(info['port'], '/activate', data=b'', token=info['token'])
                return 0
            except (OSError, ValueError):
                time.sleep(.1)
        raise RuntimeError('工作台正在启动或退出，请稍候再试。')
    desktop = Desktop(args.output, state)
    control = None
    try:
        # Start the owned backend while WebView2/CLR initializes, not afterwards.
        try:
            desktop.prepare_capture_service()
        except Exception as exc:
            desktop.startup_error = exc
        import webview
        if os.name == 'nt':
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p('PerfCollect.Desktop'))
        webview.settings['ALLOW_DOWNLOADS'] = True
        webview.settings['OPEN_EXTERNAL_LINKS_IN_BROWSER'] = True
        desktop.window = webview.create_window('PerfCollect · 采集工作台',
            js_api=WindowAPI(desktop), width=1280, height=860, min_size=(920, 640),
            background_color='#0e151d', text_select=True, shadow=False)
        desktop.window.events.closing += desktop.on_closing
        desktop.window.events.before_show += desktop.before_show
        desktop.window.events.shown += desktop.on_shown
        desktop.window.events.loaded += desktop.show_ready_window
        token = secrets.token_urlsafe(32)
        control = activation_server(desktop, token)
        publish_ready(state / 'window.json', control.server_address[1], token=token)
        webview.start(desktop.start_capture_service, gui='edgechromium',
                      private_mode=False, storage_path=str(state / 'webview'),
                      icon=str(ROOT / 'tools/desktop_launcher/perfcollect.ico'))
    finally:
        if desktop.capture:
            desktop.capture.stop()
        if control:
            control.shutdown()
            control.server_close()
        (state / 'window.json').unlink(missing_ok=True)
        lock.close()
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        logging.exception('Desktop startup failed')
        if os.name == 'nt' and os.environ.get('PERFCOLLECT_LAUNCHER_QUIET') != '1':
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,
                '采集窗口启动失败：' + str(exc) + '\n请确认已安装 Microsoft Edge WebView2 Runtime。',
                'PerfCollect', 0x10)
        raise SystemExit(1)
