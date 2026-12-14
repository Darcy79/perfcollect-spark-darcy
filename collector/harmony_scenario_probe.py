"""Explicit, bounded diagnostic session; does not publish performance samples."""
import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import webbrowser

STAGES = ('聊天页基线', '小程序A运行', '返回聊天页', '重新进入A', '小程序B运行', '再次返回A', '公众号文章对照')
PACKAGE = 'com.tencent.wechat'


def candidates(apps):
    raw = apps.get('evidence', {}).get('processes', {})
    if apps.get('status') != 'complete' or raw.get('returncode') != 0 or not raw.get('output_complete') or raw.get('output_limited'):
        return []
    rows = []
    for line in raw.get('stdout', '').splitlines():
        fields = line.split()
        if len(fields) == 8 and fields[1].isdecimal() and (fields[7] == PACKAGE or fields[7].startswith(PACKAGE + ':')):
            rows.append({'pid': int(fields[1]), 'ppid': fields[2], 'name': fields[7]})
    return rows


class ScenarioProbe:
    def __init__(self, backend, root, *, clock=time.monotonic):
        self.backend, self.root, self.clock = backend, Path(root), clock
        self.root.mkdir(parents=True, exist_ok=False)
        self.serial = None
        self.rows = []
        self.probes = 0
        self.started = clock()
        self.finished = False
        self.window_command = None
        self.window_reason = '尚未检查设备服务帮助'
        self.lock = threading.Lock()
        self.save('session.json', {'format':'harmony-scenario-diagnostic-v1', 'package':PACKAGE,
            'started_utc':datetime.now(timezone.utc).isoformat(), 'stages':STAGES,
            'production_samples':0, 'mini_program_attribution':'unknown'})

    def save(self, name, value):
        with (self.root / name).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)

    def state(self):
        return {'device':self.serial, 'output':str(self.root), 'finished':self.finished,
                'window_route':self.window_reason,
                'snapshots':[{k:v for k,v in row.items() if k != 'apps'} for row in self.rows],
                'probes':self.probes, 'production_samples':0, 'mini_program_attribution':'unknown'}

    def dispatch(self, action, body):
        if not self.lock.acquire(blocking=False):
            raise ValueError('正在执行上一项，请等待完成。')
        try:
            if self.finished or self.clock()-self.started > 3600:
                raise ValueError('本轮已结束或超过1小时，请新建专项会话。')
            if action == 'connect':
                if self.serial: raise ValueError('本轮已绑定设备。')
                result, devices = self.backend.client.list_targets()
                self.save('devices.json', asdict(result))
                usable = [d for d in devices if d.usable and d.transport == 'usb' and not d.is_uart]
                if not result.ok or len(usable) != 1:
                    raise ValueError('需要且只能有一台已授权USB鸿蒙设备；详细结果已保存，请结束本轮后重新启动。')
                self.serial = usable[0].connect_key
                self.inspect_window_route()
                return self.state()
            if not self.serial: raise ValueError('请先连接设备。')
            if action == 'snapshot':
                stage = body.get('stage')
                if stage not in STAGES or len(self.rows) >= 21: raise ValueError('阶段无效或快照超过21次。')
                index = len(self.rows)
                # Reserve the attempt before I/O so failures cannot overwrite evidence.
                row = {'index':index, 'stage':stage, 'requested_utc':datetime.now(timezone.utc).isoformat(),
                       'at':self.clock(), 'candidates':[], 'status':'pending'}
                self.rows.append(row)
                apps = self.backend.adapter.apps(self.serial, include_labels=False)
                self.save(f'{index:02d}-apps.json', apps)
                row.update(apps=apps, candidates=candidates(apps), status=apps.get('status', 'unknown'))
                row['window_status'] = self.window_reason
                if self.window_command:
                    response = self.backend.client.shell(self.serial, self.window_command, timeout_s=8)
                    self.save(f'{index:02d}-windows.json', asdict(response))
                    row['window_status'] = '已保存原始窗口响应（不等于小程序映射已确认）' if response.ok else '窗口响应失败/不完整，原文已保存'
                row['at'] = self.clock()
                self.save(f'{index:02d}-stage.json', {k:v for k,v in row.items() if k != 'apps'})
                return self.state()
            if action == 'probe':
                return self.probe(body)
            if action == 'finish':
                self.finished = True
                self.save('summary.json', self.state())
                return self.state()
            raise ValueError('未知操作。')
        finally:
            self.lock.release()

    def inspect_window_route(self):
        # Public OpenHarmony hidumper documentation describes these read-only
        # commands; the current device must also advertise the names/options.
        help_result = self.backend.client.shell(self.serial, 'hidumper -h', timeout_s=8)
        self.save('hidumper-help.json', asdict(help_result))
        if not help_result.ok or not re.search(r'^\s*-ls\s+', help_result.stdout, re.M):
            self.window_reason = 'hidumper服务列表能力不可用，保留进程专项'
            return
        services = self.backend.client.shell(self.serial, 'hidumper -ls', timeout_s=8)
        self.save('services.json', asdict(services))
        self.window_reason = '服务列表未确认WindowManagerService，未猜测服务ID'
        if not services.ok: return
        if re.search(r'\bRenderService\b', services.stdout):
            render_help = self.backend.client.shell(self.serial, 'hidumper -s RenderService -a h', timeout_s=8)
            self.save('render-service-help.json', asdict(render_help))
        if not re.search(r'\bWindowManagerService\b', services.stdout): return
        window_help = self.backend.client.shell(self.serial, 'hidumper -s WindowManagerService', timeout_s=8)
        self.save('window-service-help.json', asdict(window_help))
        if window_help.ok and re.search(r'^\s*-a\s+[^\n]*(?:window|窗口)', window_help.stdout, re.M | re.I):
            self.window_command = "hidumper -s WindowManagerService -a '-a'"
            self.window_reason = '每个阶段附加窗口列表原文；可用性以实际返回为准'
        else:
            self.window_reason = '当前窗口服务未声明窗口列表选项，不执行猜测参数'

    def probe(self, body):
        from perfcollectharmony.pid_probe import pid_probe_plan, evaluate_pid_probe
        index, pid = body.get('snapshot'), body.get('pid')
        if type(index) is not int or not 0 <= index < len(self.rows) or type(pid) is not int:
            raise ValueError('请选择快照中的准确PID。')
        row = self.rows[index]
        selected = next((r for r in row['candidates'] if r['pid'] == pid), None)
        if not selected or self.clock()-row['at'] > 30:
            raise ValueError('候选不存在或快照超过30秒，请先重新拍摄当前阶段快照。')
        if self.probes >= 8: raise ValueError('本轮最多8次单轮验证。')
        number = self.probes
        self.probes += 1
        prefix = f'probe-{number:02d}'
        self.save(prefix+'-selection.json', {'snapshot':index, 'stage':row['stage'], 'selected':selected})
        fresh = self.backend.adapter.apps(self.serial, include_labels=False)
        self.save(prefix+'-fresh-apps.json', fresh)
        current = candidates(fresh)
        if selected not in current: raise ValueError('PID/名称/父进程已变化，未启动SP；请重新拍摄快照。')
        raw = fresh.get('evidence', {}).get('processes', {}).get('stdout', '')
        if any(len(f:=line.split()) >= 8 and f[7].rsplit('/',1)[-1] == 'SP_daemon' for line in raw.splitlines()):
            raise ValueError('检测到已有SP_daemon，未启动采集；请先由原工具正常停止。')
        help_result = self.backend.client.shell(self.serial, 'SP_daemon --help', timeout_s=10)
        self.save(prefix+'-help.json', asdict(help_result))
        plan = pid_probe_plan(fresh, PACKAGE, pid, help_result, rounds=1)
        self.save(prefix+'-plan.json', plan)
        before = self.backend.client.process_identity(self.serial, pid)
        self.save(prefix+'-identity-before.json', {k:asdict(v) for k,v in before.items()})
        response = self.backend.client.shell(self.serial, plan['command'], timeout_s=12)
        self.save(prefix+'-response.json', asdict(response))
        evaluation = evaluate_pid_probe(response, pid=pid, process_name=selected['name'], rounds=1)
        after = self.backend.client.process_identity(self.serial, pid)
        self.save(prefix+'-identity-after.json', {k:asdict(v) for k,v in after.items()})
        self.save(prefix+'-evaluation.json', evaluation)
        return {'evaluation':evaluation, 'note':'仅单轮准确PID响应证据；不证明小程序归属、FPS或持续采集。'}


PAGE = r'''<!doctype html><meta charset="utf-8"><title>鸿蒙小程序可行性专项</title>
<style>body{background:#101820;color:#d9e8f2;font:16px system-ui;max-width:1050px;margin:35px auto;padding:20px}button,select{font:inherit;padding:10px;margin:6px;background:#203847;color:inherit;border:1px solid #57bee7;border-radius:6px}button:disabled{opacity:.4}pre{white-space:pre-wrap;overflow-wrap:anywhere}td,th{padding:9px;border-bottom:1px solid #38505e;text-align:left}#message{color:#83dcff}h1{font-size:26px}</style>
<h1>鸿蒙微信小程序 · 进程归属专项验证</h1>
<p>先关闭DevEco Testing及其他采集。只连接一台USB设备。本页不启动普通性能采集，不生成小程序性能结论。</p>
<button id="connect">① 检测并绑定USB设备</button><p id="device"></p>
<p>按顺序在手机切换场景，停留约10秒，再拍摄快照。A/B请使用两个不同小程序；最后打开公众号文章作对照。可重复拍摄同一阶段。</p>
<select id="stage"></select><button id="snapshot">② 保存当前阶段快照</button>
<p>快照保存完整进程与前台Ability原文；窗口/渲染映射是否可获取需另核实，不以进程后缀直接认定小程序。</p>
<table><thead><tr><th>PID</th><th>PPID</th><th>原始进程名（仅候选）</th><th>有限验证</th></tr></thead><tbody id="rows"></tbody></table>
<p>单轮验证只选当前快照中的候选，30秒后需刷新；每次最多1轮CPU/内存，本轮最多8次。建议与协作者确认候选后再点，不必逐个全测。</p>
<button id="finish">③ 保存总结并结束本轮</button><p id="message" role="status"></p><pre id="result"></pre><pre id="history"></pre>
<script>
const token=TOKEN;const stages=STAGES;
for(const stage of stages){const o=document.createElement('option');o.value=o.textContent=stage;document.querySelector('#stage').append(o)}
let busy=false;
async function call(action,body={}){if(busy)return;busy=true;document.querySelectorAll('button').forEach(b=>b.disabled=true);document.querySelector('#message').textContent='执行中，请保持手机场景…';try{const r=await fetch('/api/'+action,{method:'POST',headers:{'X-Probe-Token':token,'Content-Type':'application/json'},body:JSON.stringify(body)});const d=await r.json();if(!r.ok)throw Error(d.error);document.querySelector('#result').textContent=JSON.stringify(d.evaluation||{},null,2);document.querySelector('#message').textContent=d.note||'完成';}catch(e){document.querySelector('#message').textContent=e.message}finally{busy=false;await refresh()}}
async function refresh(){const s=await(await fetch('/api/state')).json();document.querySelector('#device').textContent='设备：'+(s.device||'未绑定')+'；证据：'+s.output+'；窗口能力：'+s.window_route;document.querySelectorAll('button').forEach(b=>b.disabled=s.finished);document.querySelector('#connect').disabled=!!s.device||s.finished;document.querySelector('#snapshot').disabled=!s.device||s.finished;document.querySelector('#history').textContent=s.snapshots.map(r=>r.index+' · '+r.stage+' · '+r.status+' · '+r.candidates.length+'个候选 · '+(r.window_status||'')).join('\n');const root=document.querySelector('#rows');root.textContent='';const last=s.snapshots.at(-1);if(last)for(const r of last.candidates){const tr=document.createElement('tr');for(const v of [r.pid,r.ppid,r.name]){const td=document.createElement('td');td.textContent=v;tr.append(td)}const td=document.createElement('td'),b=document.createElement('button');b.textContent='单轮CPU/内存';b.disabled=s.finished;b.onclick=()=>call('probe',{snapshot:last.index,pid:r.pid});td.append(b);tr.append(td);root.append(tr)}}
document.querySelector('#connect').onclick=()=>call('connect');document.querySelector('#snapshot').onclick=()=>call('snapshot',{stage:document.querySelector('#stage').value});document.querySelector('#finish').onclick=()=>call('finish');refresh();
</script>'''


def handler_for(probe, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def valid_host(self):
            return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}'
        def reply(self, status, data, kind='application/json; charset=utf-8'):
            payload = data.encode() if isinstance(data, str) else json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(payload)
        def do_GET(self):
            if not self.valid_host(): return self.reply(403, {'error':'invalid host'})
            if self.path == '/':
                self.reply(200, PAGE.replace('TOKEN',json.dumps(token)).replace('STAGES',json.dumps(STAGES,ensure_ascii=False)), 'text/html; charset=utf-8')
            elif self.path == '/api/state': self.reply(200, probe.state())
            else: self.reply(404, {'error':'not found'})
        def do_POST(self):
            if not self.valid_host() or self.headers.get('X-Probe-Token') != token:
                return self.reply(403, {'error':'invalid session token'})
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 2048: raise ValueError('request budget exceeded')
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict): raise ValueError('JSON object required')
                self.reply(200, probe.dispatch(self.path.removeprefix('/api/'), body))
            except Exception as exc:
                self.reply(400, {'error':str(exc)})
    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description='手动阶段快照与显式PID单轮诊断；无自动设备命令')
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args(argv)
    from perfcollect.adapters.harmonyos.harmony_backend import HarmonyBackend
    root = Path(__file__).resolve().parents[1]/'docs-local'/('harmony-scenario-'+datetime.now().strftime('%Y%m%d_%H%M%S')+'-'+secrets.token_hex(3))
    probe = ScenarioProbe(HarmonyBackend(), root)
    server = ThreadingHTTPServer(('127.0.0.1', args.port), handler_for(probe, secrets.token_urlsafe(24)))
    url = f'http://127.0.0.1:{server.server_port}'
    print('专项页面：'+url+'\n证据目录：'+str(root)+'\n仅点击后执行；Ctrl+C关闭。', flush=True)
    if not args.no_browser: webbrowser.open(url)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()


if __name__ == '__main__': main()
