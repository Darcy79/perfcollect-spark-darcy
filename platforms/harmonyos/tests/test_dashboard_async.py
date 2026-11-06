"""Exercise the actual inline dashboard script with delayed HTTP responses."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.dashboard import INDEX_HTML


@unittest.skipUnless(shutil.which('node'), 'Node is needed for dashboard async regression')
class DashboardAsyncTests(unittest.TestCase):
    def test_stale_live_error_and_overlapping_refresh(self):
        script = INDEX_HTML.split('<script>')[1].split('</script>')[0].replace('boot();', '')
        harness = r"""
const vm=require('node:vm'),assert=require('node:assert/strict');
function setup(){
 const els=new Map(), pending=[], rendered=[];
 const get=id=>{if(!els.has(id))els.set(id,{dataset:{},classList:{add(){},remove(){}},addEventListener(name,fn){this[name]=fn;}});return els.get(id);};
 const ctx=vm.createContext({document:{body:{dataset:{}},getElementById:get},
  fetch:(path,options)=>new Promise((resolve,reject)=>pending.push({path,options,resolve:data=>resolve({ok:true,json:async()=>data}),reject})),setInterval(){}});
 vm.runInContext(SOURCE,ctx);ctx.output=rendered;
 vm.runInContext('render=points=>output.push(points);renderRuns=()=>{};',ctx);
 return {ctx,pending,rendered,get};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
 let s=setup();let refresh=vm.runInContext('refresh()',s.ctx);
 s.pending.find(p=>p.path==='/api/status').resolve({phase:'idle'});
 s.pending.find(p=>p.path==='/api/runs').resolve({runs:[]});await tick();
 const live=s.pending.find(p=>p.path==='/api/latest');
 const history=vm.runInContext("selectHistory('20261008_120000')",s.ctx);
 const report=s.pending.find(p=>p.path.startsWith('/api/report'));
 report.resolve({meta:{},points:[{round:99}],page:{total:1,has_next:false}});await history;
 live.resolve({points:[{round:1}]});await refresh;
 assert.equal(s.rendered.length,1);assert.equal(s.rendered[0][0].round,99);
 s=setup();const old=vm.runInContext("selectHistory('20261008_120000')",s.ctx);
 vm.runInContext('selectLive()',s.ctx);s.pending[0].reject(Error('stale error'));await old;
 assert.notEqual(s.get('error').textContent,'stale error');
 s=setup();vm.runInContext('refresh();refresh();',s.ctx);
 assert.equal(s.pending.length,2);
 s=setup();s.get('package').value='com.example.app';s.get('duration').value='30';
 s.get('chunk-rounds').value='3';s.get('connect-key').value='';
 const submit=s.get('capture-form').submit({preventDefault(){}});
 assert.equal(JSON.parse(s.pending[0].options.body).chunk_rounds,3);
 s.pending[0].resolve({});await submit;
 console.log('dashboard async regression PASS');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run([shutil.which('node')], input='const SOURCE=' + json.dumps(script) + ';\n' + harness,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_device_application_selection_and_stale_responses(self):
        script = INDEX_HTML.split('<script>')[1].split('</script>')[0].replace('boot();', '')
        harness = r"""
const vm=require('node:vm'),assert=require('node:assert/strict');
function setup(){
 const els=new Map(),pending=[];
 const make=()=>({value:'',textContent:'',children:[],dataset:{},classList:{add(){},remove(){}},
   addEventListener(name,fn){this[name]=fn;},replaceChildren(){this.children=[];},append(child){this.children.push(child);}});
 const get=id=>{if(!els.has(id))els.set(id,make());return els.get(id);};
 const ctx=vm.createContext({document:{body:{dataset:{}},getElementById:get,createElement:make},
   fetch:(path,options)=>new Promise((resolve,reject)=>pending.push({path,resolve:data=>resolve({ok:true,json:async()=>data}),reject})),setInterval(){}});
 vm.runInContext(SOURCE,ctx);return {ctx,pending,get};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const app=(key,foreground=true)=>({package:key,pids:[42],foreground});
(async()=>{
 let s=setup();s.get('connect-key').value='A';
 const old=vm.runInContext("readApps('A')",s.ctx);
 s.get('connect-key').value='B';s.get('connect-key').input();
 s.pending[0].resolve({apps:[app('com.example.old')],warnings:[]});await old;
 assert.equal(s.get('package').value,'');assert.equal(s.get('app-choice').children.length,1);
 assert.equal(s.get('app-choice').disabled,false);
 const newer=vm.runInContext("readApps('B')",s.ctx);
 s.pending[1].resolve({apps:[app('com.example.new')],warnings:[]});await newer;
 assert.equal(s.get('package').value,'com.example.new');
 s.get('package').value='com.example.manual';
 const manual=vm.runInContext("readApps('B')",s.ctx);
 s.pending[2].resolve({apps:[app('com.example.new')],warnings:[]});await manual;
 assert.equal(s.get('package').value,'com.example.manual');
 s.get('app-choice').value='com.example.new';s.get('app-choice').onchange();
 assert.equal(s.get('package').value,'com.example.new');
 s=setup();const multiple=s.get('discover').onclick();
 s.pending[0].resolve({devices:[{connect_key:'A',auto_selectable:true,usable:true},{connect_key:'B',auto_selectable:true,usable:true}]});
 await multiple;assert.equal(s.pending.length,1);assert.equal(s.get('connect-key').value,'');
 assert.equal(s.get('discover').disabled,false);
 s=setup();const single=s.get('discover').onclick();
 s.pending[0].resolve({devices:[{connect_key:'A',auto_selectable:true,usable:true}]});await tick();
 assert.equal(s.pending[1].path,'/api/apps?connect_key=A');
 s.pending[1].resolve({apps:[app('com.example.game',null)],warnings:['unknown foreground']});await single;
 assert.equal(s.get('package').value,'');assert.equal(s.get('discovery-note').textContent,'unknown foreground');
 console.log('device/application selection regression PASS');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run([shutil.which('node')], input='const SOURCE=' + json.dumps(script) + ';\n' + harness,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
