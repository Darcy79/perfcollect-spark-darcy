/**
 * web/assets/app.js 纯函数最小验证（2026-08-25，二次评估 #3）
 *
 * 只验证 nearestCat（事件标注线的二分查找）——它决定 logcat 事件竖线落在哪个
 * 类目上，越界/相等/未命中都容易写错，且浏览器里出错是"静默不渲染"，很难发现。
 *
 * 不引任何测试框架：把 app.js 当普通脚本执行（它是 IIFE，顶层只挂 window.PerfCharts，
 * document/echarts 仅在函数体内使用 → 无 DOM 也能加载），再对导出的纯函数断言。
 *
 * 运行（项目根目录，二选一）：
 *     bun tests/frontend/test_nearest_cat.js
 *     node tests/frontend/test_nearest_cat.js
 */
'use strict';

const fs = require('fs');
const path = require('path');

// 无 DOM 环境：造一个 window 壳给 app.js 挂载导出
globalThis.window = globalThis;
const APP_SOURCE = require('./dashboard_source.cjs');
new Function(APP_SOURCE)();

const nearestCat = window.PerfCharts && window.PerfCharts.nearestCat;
if (typeof nearestCat !== 'function') {
  console.error('[x] app.js 未导出 window.PerfCharts.nearestCat');
  process.exit(1);
}

let passed = 0;
const failures = [];
function eq(actual, expected, name) {
  if (actual === expected) { passed++; return; }
  failures.push(`${name}: 期望 ${JSON.stringify(expected)}，实际 ${JSON.stringify(actual)}`);
}

// Presentation only. Each source gets one native window, never two consecutive ones.
{
  const disk='io.process_disk_read_bytes_per_second', cpu='cpu.process_percent_of_device_capacity';
  const temperature='temperature.battery_c';
  const draw=(key,platform,dt,extra={},metric={})=>{
    const points=[0,dt,2*dt].map((time,i)=>({time,instance:'A',values:{gpu_load:20,[key]:i?null:0}}));
    Object.assign(points[1],extra);
    return window.PerfPlatformCards.displayPoints(points,1000,[],{[key]:metric},platform);
  };
  for(const [key,platform] of [[disk,'harmonyos'],[cpu,'harmonyos'],[temperature,'ios']]) {
    const p=draw(key,platform,2050);
    eq(p[1].held?.has(key),true,key+' 低频源按自身周期沿用一次');
    eq(p[1].values[key],0,key+' 低频源沿用真实零值');
    eq(p[2].values[key],null,key+' 连续缺测留空');
    eq(draw(key,platform,3001)[1].values[key],null,key+' 不跨越整段缺口');
    eq(draw(key,platform,2000,{instance:'B'})[1].values[key],null,key+' 不跨目标');
    eq(draw(key,platform,2000,{round_gap:true})[1].values[key],null,key+' 不跨整批延迟');
  }
  for(const key of [disk,cpu,'cpu.system_total_pct'])
    eq(draw(key,'ios',2000)[1].values[key],null,key+' iOS Sysmon 仍按 1s');
  eq(draw(disk,'harmonyos',1800,{}, {sampling:{requested_interval_ms:1000}})[1].values[disk],null,'显式周期优先');
  for (const reason of ['process_disk_counter_reset','process_disk_first_window','process_disk_source_changed',
                          'process_disk_window_discontinuity','gpu_reconnecting','Native cumulative disk counter regressed',
                          'process_disk_device_clock_unavailable','process_disk_wall_arrival_unverified',
                          'process_cpu_capacity_delta_invalid','process_disk_storage_source_unknown','process_disk_invalid_snapshot']) {
    const samples=[0,1].map(i=>({source_timestamp:{value:i*1000,unit:'ms'},
      metrics:{gpu_load:{value:30},[disk]:{value:i?null:500,reason_code:i?reason:null}}}));
    const model=window.PerfReportModel.fromSamples(samples,{platform:'harmonyos'});
    const p=window.PerfPlatformCards.displayPoints(model.points,1000,[],model.descriptors,'harmonyos');
    eq(p[1].values[disk],null,'明确基线或链路失效不沿用 '+reason);
  }
  const sparse=[{time:0,values:{[temperature]:31},observation_mode:'metric_update'},
      {time:1000,values:{'cpu.system_total_pct':23},observation_mode:'metric_update'},
      {time:2000,values:{[temperature]:null},observation_mode:'metric_update'}];
  const p=window.PerfPlatformCards.displayPoints(sparse,1000,[],{},'ios');
  eq(p[1].values[temperature],undefined,'未发布的温度不生成观测');
  eq(p[2].values[temperature],31,'独立温度源由邻近健康事件确认');
  eq(sparse[2].values[temperature],null,'原始温度及统计输入不改写');
}

// Android live, history and offline reports share this chart header.
{
  const header = {};
  const original = globalThis.document;
  try {
    globalThis.document = {getElementById: id => id === 'stat-fps' ? header : null};
    window.PerfCharts.updateStats({}, [{fps:{fps:57.3}}], {history:true, jankRate:3.76});
    eq(header.textContent.includes('57.3') && !header.textContent.includes('卡顿率'), true,
      'Android 帧率图保留 FPS，旧调用方提供按次数的卡顿率也不展示');
  } finally {
    if (original === undefined) delete globalThis.document;
    else globalThis.document = original;
  }
}

// 采样点：0s / 1s / 2s / 3.5s（t_ms），类目轴取值 = ms/1000 保留 1 位小数
const T = [0, 1000, 2000, 3500];

// 空/无效输入
eq(nearestCat([], 500), null, '空数组返回 null');
eq(nearestCat(null, 500), null, 'times 为 null 返回 null');
eq(nearestCat(undefined, 500), null, 'times 为 undefined 返回 null');
eq(nearestCat(T, null), null, 'ms 为 null 返回 null');
eq(nearestCat(T, undefined), null, 'ms 为 undefined 返回 null');

// A manual scale belongs to one chart; live updates keep it, a new report starts in auto.
{
  const {renderMetric, getAxisScale, setAxisScale, forgetAxisScales} = window.PerfCharts;
  const metric = values => ({frameTimeMs:true, scaleEligible:true, yAxis:{type:'value', name:'ms', min:0},
    series:[{name:'Duration', data:values}]});
  const events = [];
  const originalEvent = globalThis.CustomEvent;
  if (!originalEvent) globalThis.CustomEvent = class { constructor(type, options){Object.assign(this, {type}, options);} };
  const dom = {nodeType:1, dispatchEvent:e=>events.push(e)};
  const a = {options:[], getDom:()=>dom, setOption(o){this.options.push(o);}};
  const b = {setOption(){}};
  const ordinary = metric(Array(40).fill(12));
  renderMetric(a, ordinary);
  renderMetric(b, ordinary);
  eq(getAxisScale(a).mode, 'auto', '首次打开按自动模式选轴');
  eq(getAxisScale(a).axes[0], 'linear', '稳定数据的自动轴为线性');
  const original = window.echarts;
  window.echarts = {getInstanceByDom:el => el === dom ? a : undefined};
  const state = setAxisScale(dom, 'symlog');
  window.echarts = original;
  eq(state.mode, 'symlog', '美化层可直接通过图表 DOM 切换');
  eq(state.axes[0], 'symlog', '有正值时手动请求保零对数生效');
  eq(a.options.at(-1).dataZoom, undefined, '单图切换不重新设置水平缩放');
  eq(a.options.at(-1).legend, undefined, '单图切换不重新设置图例');
  state.axes[0] = 'changed';
  eq(getAxisScale(a).axes[0], 'symlog', '调用者无法改写内部状态');
  eq(getAxisScale(b).mode, 'auto', '相邻图表独立保留模式');
  eq(setAxisScale(a, 'unknown'), null, '无效模式不改变图表');
  const next = metric([...Array(39).fill(18), 1800]);
  renderMetric(a, next);
  eq(getAxisScale(a).mode, 'symlog', '刷新原始数据后保留单图覆盖');
  const beforeAuto = a.options.length;
  eq(setAxisScale(a, 'auto').axes[0], 'symlog', '恢复自动按最新数据判断');
  eq(a.options.length, beforeAuto, '实际轴相同时改模式无需再布局绘制');
  eq(events.at(-1).detail.mode, 'auto', '仅模式变化仍通知当前图控件');
  eq(events.at(-1).bubbles, true, '懒加载图的状态可由卡片容器接收');
  eq(setAxisScale(a, 'linear').axes[0], 'linear', '用户可随时看线性比例');
  forgetAxisScales({a});
  eq(getAxisScale(a), null, '切出报告时释放旧的原始数据和状态');
  eq(events.at(-1).detail, null, '切出报告时通知复用的控件释放状态');
  renderMetric(a, next);
  eq(getAxisScale(a).mode, 'auto', '复用图表实例打开下一份报告时恢复自动');
  eq(setAxisScale(a,'capped').axes[0], 'capped', '稀疏尖峰支持手动限幅');
  const capped = a.options.at(-1);
  eq(capped.yAxis.max, 225, '限幅上沿按当前轴原始峰值计算');
  eq(capped.series[0].data.at(-1), 1800, '限幅不修改尖峰原值');
  eq(capped.series[0].markPoint.data[0].coord.join(','), '39,225', '越界点标在对应时刻的上沿');
  setAxisScale(a,'linear');
  eq(a.options.at(-1).series[0].markPoint.data.length, 0, '全景模式清除旧限幅标记');
  renderMetric(a, {...next, frameTimeMs:false, scaleEligible:false});
  eq(setAxisScale(a,'symlog'), null, '不支持的指标不提供切换状态');
  eq(getAxisScale({isDisposed:()=>true,setOption(){}}), null, '已销毁图表不可再切换');
  const merges = [];
  const net = {setOption:(opt,merge) => merges.push(merge)};
  const network = {yAxis:{type:'value',name:'KB/s',min:0},
    series:['下行','上行'].map(rateDirection=>({rateDirection, data:[1, 2, 3]}))};
  const normalMerge = {replaceMerge:['series']};
  renderMetric(net, network, normalMerge);
  renderMetric(net, {...network, series:[network.series[1]]}, normalMerge);
  eq(merges[1].replaceMerge.join(','), 'series,yAxis', '双向变为单向时 ECharts 删除旧的另一根轴');
  renderMetric(net, network, normalMerge);
  eq(merges[2].replaceMerge.join(','), 'series,yAxis', '单向恢复双向时重新匹配两根轴');
  renderMetric(net, network, normalMerge);
  eq(merges[3], normalMerge, '轴数稳定时保留原增量更新参数');
  if (!originalEvent) delete globalThis.CustomEvent;
}

// Initial paint needs only the active axes. The same control must work on its
// first click even if a new report was selected before its deferred mount.
{
  const api = window.PerfCharts, saved = {};
  for (const k of ['document', 'echarts', 'requestAnimationFrame', 'setTimeout']) saved[k] = globalThis[k];
  const queue = [], frames = [], plots = new Map();
  globalThis.requestAnimationFrame = fn => frames.push(fn);
  globalThis.setTimeout = fn => queue.push(fn);
  globalThis.echarts = {getInstanceByDom:plot => plots.get(plot)};
  globalThis.document = {hidden:false, createElement:()=>({dataset:{},firstChild:{style:{}},setAttribute(){}})};
  function fixture() {
    const head = {button:null, querySelector:s=>s==='h2'?{textContent:'帧时间'}:head.button,
      closest:()=>card, appendChild(b){head.button=b;b.remove=()=>{head.button=null;};}};
    const card = {querySelector:s=>s==='.chart'?plot:head};
    const plot = {nodeType:1,closest:()=>card};
    const chart = {draws:0,getDom:()=>plot,setOption(opt){chart.option=opt;chart.draws++;}};
    plots.set(plot,chart);
    return {head,chart};
  }
  const spec = data => ({frameTimeMs:true,scaleEligible:true,yAxis:{type:'value',name:'ms',min:0},series:[{name:'帧时间 P95',data}]});
  const network = (down,up) => ({yAxis:{type:'value',name:'KB/s',min:0},
    series:[{rateDirection:'下行',data:down},{rateDirection:'上行',data:up}]});
  function paintControls() {while(frames.length)frames.shift()();while(queue.length)queue.shift()();}
  function cycle(widget,expected,label) {
    const actual=[], drawn=[];
    const before=widget.chart.draws;
    for (let i=0;i<expected.length;i++) {
      widget.head.button.onclick({stopPropagation(){}});
      const state=api.getAxisScale(widget.chart);
      actual.push(state.mode+':'+state.axes.join('+'));
      const axes=[].concat(widget.chart.option.yAxis);
      drawn.push(axes.map(axis=>axis.name?.includes('限幅')?'capped':axis.name?.includes('保零对数')?'symlog':'linear').join('+'));
    }
    eq(actual.join('/'),expected.join('/'),label+'的实际选项及每根轴顺序');
    eq(drawn.join('/'),expected.map(step=>step.split(':')[1]).join('/'),label+'的绘图参数与读回状态一致');
    eq(widget.chart.draws-before,expected.length,label+'每次点击都改变并重画当前视图');
  }
  try {
    const old=fixture(), tail=fixture(), steady=fixture(), zeros=fixture(), mixed=fixture(), oneDirection=fixture();
    const common=spec(Array.from({length:128},(_,i)=>15+i%9));
    const spikes=[...Array(39).fill(12),1800], regular=Array(40).fill(14);
    api.renderMetric(old.chart,common);
    api.forgetAxisScales({old:old.chart});
    api.renderMetric(tail.chart,spec(spikes));
    api.renderMetric(steady.chart,common);
    api.renderMetric(zeros.chart,spec([0,0]));
    api.renderMetric(mixed.chart,network(spikes,regular));
    api.renderMetric(oneDirection.chart,network(spikes,[0,0]));
    eq(steady.head.button,null,'首帧不创建手动切换控件');
    eq(steady.chart.option.series[0].markPoint,undefined,'默认线性图不创建限幅标记组件');
    eq(tail.chart.option.series[0].markPoint,undefined,'默认保零对数图不创建限幅标记组件');
    eq(frames.length,1,'同帧多个图表共用一次控件挂载调度');
    paintControls();
    eq(old.head.button,null,'挂载前切出报告不会恢复旧按钮');
    eq(zeros.head.button,null,'全零轴没有可切换的有效视图');
    cycle(tail,['linear:linear','capped:capped','auto:symlog'],'单轴尖峰的自动与保零对数合并');
    eq(tail.head.button.dataset.turn,'360','三次有效点击各转120度');
    eq(api.getAxisScale(steady.chart).mode,'auto','操作同页其他图时保留本图自动模式');
    cycle(steady,['symlog:symlog','auto:linear'],'普通图的自动与线性合并，跳过无效限幅');
    for (const widget of [mixed,oneDirection]) {
      eq(widget.head.button,null,'网络卡经过延后挂载阶段仍无切换按钮');
      const before=widget.chart.draws;
      eq(api.getAxisScale(widget.chart)===null && api.setAxisScale(widget.chart,'symlog')===null,true,'网络速率图不注册手动纵轴模式');
      eq(widget.chart.draws,before,'向固定线性图请求切换不会引起重画');
    }
    api.setAxisScale(steady.chart,'linear');
    cycle(steady,['symlog:symlog','auto:linear'],'外部调用手选与自动等效的线性后');
    api.renderMetric(tail.chart,common);
    cycle(tail,['symlog:symlog','auto:linear'],'自动图随实时尖峰移出而重新选择模式');
    const state={};
    api.metricOption(common,state);
    const profile=state.profiles[0];
    eq(profile.k,null,'默认线性不提前抽样计算手动对数尺度');
    api.metricOption({...common,axisMode:'symlog',axisProfiles:[profile]});
    eq(profile.k>0 && profile.logInputs===null,true,'实际使用时缓存尺度并释放采样引用');
    api.renderMetric(steady.chart,{...common,frameTimeMs:false});
    paintControls();
    eq(steady.head.button===null && api.setAxisScale(steady.chart,'symlog')===null,true,'图表实例改画普通指标时清理已挂载的帧时间按钮');
  } finally {
    for(const [key,value] of Object.entries(saved)){
      if(value===undefined)delete globalThis[key];else globalThis[key]=value;
    }
  }
}

// 单点数组
eq(nearestCat([1000], 0), 1, '单点：左越界夹到唯一点');
eq(nearestCat([1000], 9999), 1, '单点：右越界夹到唯一点');
eq(nearestCat([1000], 1000), 1, '单点：精确命中');

// 左右边界（事件早于首个采样点 / 晚于最后一个采样点 → 夹到端点，不返回 null）
eq(nearestCat(T, -1), 0, '左越界夹到首点');
eq(nearestCat(T, 0), 0, '命中首点');
eq(nearestCat(T, 99999), 3.5, '右越界夹到末点');
eq(nearestCat(T, 3500), 3.5, '命中末点');

// 精确命中中间采样点
eq(nearestCat(T, 1000), 1, '精确命中中间点');
eq(nearestCat(T, 2000), 2, '精确命中中间点2');

// 未命中：取最近的采样点
eq(nearestCat(T, 1200), 1, '偏左 → 取左邻');
eq(nearestCat(T, 1800), 2, '偏右 → 取右邻');
eq(nearestCat(T, 1500), 1, '正中间等距 → 取左邻（口径固定）');
eq(nearestCat(T, 2900), 3.5, '不等距区间内偏右 → 取右邻');
eq(nearestCat(T, 2700), 2, '不等距区间内偏左 → 取左邻');

// 类目取值精度：四舍五入到 0.1s（与 renderAll 的 x 轴生成口径一致）
eq(nearestCat([10440], 10440), 10.4, '类目值保留 1 位小数');
eq(nearestCat([10460], 10460), 10.5, '类目值四舍五入');

// Label 条按 ID 增量更新，改名和分段必须是两个独立点击目标。
eq(APP_SOURCE.indexOf("dataset.labelKey") >= 0, true,
   'Label 增量渲染：使用稳定 ID 复用色块节点');
eq(APP_SOURCE.indexOf("label-split-button") >= 0, true,
   'Label 交互隔离：存在独立分段按钮');
eq(APP_SOURCE.indexOf("ev.kind === 'crash_log'") >= 0, true,
   '崩溃堆栈只落日志，不在图表重复画线');
eq(APP_SOURCE.indexOf("_zoomLabelTimeline") >= 0, true,
   'Label 缩放联动：时间轨注册全局拖动窗口');
eq(APP_SOURCE.indexOf("stopImmediatePropagation") >= 0, true,
   '历史滚轮：图表不再吞掉页面 wheel 默认滚动');
eq(APP_SOURCE.indexOf("_pinLockAll(idx, localX)") < 0, true,
   'Pin 吸附：锁定线不再保留原始点击像素');
eq(APP_SOURCE.indexOf("锁定点已在当前缩放窗口外") < 0, true,
   'Pin 缩放：窗口外只隐藏图内元素，不追加抖动页面的警告行');
eq(APP_SOURCE.indexOf("options.alignChartId") >= 0, true,
   'Label 对齐：时间轨支持声明图表绘图区坐标基准');

const timeToCategoryIndex = window.PerfCharts.timeToCategoryIndex;
const zoomCategoryWindow = window.PerfCharts.zoomCategoryWindow;
eq(typeof timeToCategoryIndex, 'function', 'Label 对齐：导出时间到类目索引换算');
eq(timeToCategoryIndex([1000, 2000, 4000], 1500), 0.5,
   'Label 对齐：非等间隔采样在相邻类目间插值');
eq(timeToCategoryIndex([1000, 2000, 4000], 3000), 1.5,
   'Label 对齐：毫秒比例转换为连续类目索引');
eq(timeToCategoryIndex([1000, 2000, 4000], 500), 0,
   'Label 对齐：窗口左侧时间夹到首类目');
eq(timeToCategoryIndex([1000, 2000, 4000], 5000), 2,
   'Label 对齐：窗口右侧时间夹到末类目');
eq(JSON.stringify(zoomCategoryWindow(211, 0, 31.25)), JSON.stringify({ start: 0, end: 65.625 }),
   'Label 对齐：dataZoom 百分比使用 n-1 类目跨度');

// 长序列：二分应稳定命中（顺带防死循环）
const LONG = Array.from({ length: 1000 }, (_, i) => i * 500);   // 0 ~ 499.5s，步长 0.5s
eq(nearestCat(LONG, 250 * 500 + 10), 125, '长序列：偏左取左邻');
eq(nearestCat(LONG, 250 * 500 - 10), 125, '长序列：偏右取右邻');
eq(nearestCat(LONG, 999 * 500), 499.5, '长序列：命中末点');

// ---------------- prepareRows：event 行过滤 + 核数抽取（v41 任务 3） ----------------
const prepareRows = window.PerfCharts && window.PerfCharts.prepareRows;
const setCores = window.PerfCharts && window.PerfCharts.setCores;
if (typeof prepareRows !== 'function' || typeof setCores !== 'function') {
  console.error('[x] app.js 未导出 window.PerfCharts.prepareRows/setCores');
  process.exit(1);
}
{
  const pr = prepareRows([
    { ts: 1.0, event: 'meta', cores: 8 },
    { t_ms: 500, cpu: { cpu_proc_pct: 50 } },
    { ts: 2.0, event: 'target_switch', to: 'com.x' },
  ]);
  eq(pr.rows.length, 1, 'prepareRows：event 行被过滤');
  eq(pr.rows[0].t_ms, 500, 'prepareRows：保留真实采样点');
  eq(pr.cores, 8, 'prepareRows：抽出核数 8');
}
{
  const pr2 = prepareRows([{ t_ms: 0, cpu: { cpu_proc_pct: 10 } }]);
  eq(pr2.rows.length, 1, 'prepareRows：无 meta 时保留采样点');
  eq(pr2.cores, null, 'prepareRows：无 meta 时核数为 null');
}
{
  setCores(12);
  const pr3 = prepareRows([{ t_ms: 0, cpu: {} }]);   // 无 meta → 重置为 null，不沿用上次 12
  eq(pr3.cores, null, 'prepareRows：无 meta 时重置核数（不沿用旧报告）');
}

// ---------------- prepareRows 抽取设备信息 + formatDeviceInfo（v46 优化 2） ----------------
const formatDeviceInfo = window.PerfCharts && window.PerfCharts.formatDeviceInfo;
if (typeof formatDeviceInfo !== 'function') {
  console.error('[x] app.js 未导出 window.PerfCharts.formatDeviceInfo');
  process.exit(1);
}
{
  const pr = prepareRows([
    { ts: 1.0, event: 'meta', cores: 8, device: { model: 'MODEL-A', market_name: 'Test Model A', cpu_hardware: 'TEST-SOC', cpu_max_freq_mhz: '1804.8', screen_resolution: '1080×2388' } },
    { t_ms: 500, cpu: { cpu_proc_pct: 50 } },
  ]);
  eq(pr.device && pr.device.model, 'MODEL-A', 'prepareRows：抽出设备信息 model');
  eq(pr.device.market_name, 'Test Model A', 'prepareRows：抽出设备信息市场名');
}
{
  const dev = { model: 'MODEL-A', market_name: 'Test Model A', cpu_hardware: 'TEST-SOC', cpu_max_freq_mhz: '1804.8', screen_resolution: '1080×2388' };
  const text = formatDeviceInfo(dev, 8);
  eq(text.indexOf('Test Model A') >= 0, true, 'formatDeviceInfo：含市场名');
  eq(text.indexOf('MODEL-A') >= 0, false, '设备名称统一采用市场名');
  eq(text.indexOf('TEST-SOC') >= 0, true, 'formatDeviceInfo：含 CPU 型号');
  eq(text.indexOf('1080×2388') >= 0, true, 'formatDeviceInfo：含分辨率');
  eq(text.indexOf('8 核') >= 0, true, 'formatDeviceInfo：含核数');
}
{
  eq(formatDeviceInfo(null, 8), '', 'formatDeviceInfo：null → 空串');
  eq(formatDeviceInfo({}, 8), '', 'formatDeviceInfo：空对象 → 空串');
  eq(formatDeviceInfo({ model: 'MODEL-A' }, null), 'MODEL-A', 'formatDeviceInfo：仅型号，无核数');
}

// ---------------- deviceInfoLines（v47：历史看板设备信息分行分字段） ----------------
const deviceInfoLines = window.PerfCharts && window.PerfCharts.deviceInfoLines;
if (typeof deviceInfoLines !== 'function') {
  console.error('[x] app.js 未导出 window.PerfCharts.deviceInfoLines');
  process.exit(1);
}
{
  for (const [model, code, expected] of [
    ['iPhone17,3','t8140','A18'], ['iPhone18,1','t8150','A19 Pro'],
    ['iPhone18,3','t8150','A19'], ['iPhone18,1','t8150','A19 Pro'],
    ['iPhone99,99','t9999','t9999（硬件代号）']
  ]) {
    const rows = deviceInfoLines({model, cpu_hardware:code, metadata:{platform:'ios'}});
    eq(rows.find(row => row.label === '芯片').value, expected, model + ' 芯片');
  }
  eq(deviceInfoLines({model:'SGT-AL10',cpu_hardware:'Kirin9030Pro',cpu_count:12})
    .find(row => row.label === '芯片').value, 'Kirin9030Pro · 12 核', '鸿蒙逻辑核数');
  const wifiDevice={model:'Phone',connection:{label:'无线ADB', network_note:'网络含ADB通信'},
    network_state:{default_transport:'Wi-Fi'}};
  const lines = deviceInfoLines(wifiDevice, 8);
  eq(lines.map(line=>line.label).join('/'),'设备/连接/网络','设备区保留采集连接和上网状态，省去网络统计口径');
  eq(lines[1].value, '无线ADB', 'deviceInfoLines：保留采集时连接方式');
  eq(wifiDevice.connection.network_note,'网络含ADB通信','格式化历史报告不改写已记录的无线采集元数据');
  eq(deviceInfoLines({ model: 'Phone', connection: { label: 'USB' } }, 8).length, 2, 'deviceInfoLines：USB不显示无线提示');
}
{
  const dev = { model: 'MODEL-A', system_version: 'Android 14' };
  const lines = deviceInfoLines(dev, 8);
  eq(lines.length, 2, 'deviceInfoLines：设备+系统两行');
  eq(lines[1].label, '系统', 'deviceInfoLines：系统标签');
  eq(formatDeviceInfo(dev, 8), 'MODEL-A · Android 14', 'formatDeviceInfo：保留系统版本');
}
{
  // 全字段：设备(市场名+型号) / 芯片(硬件·主频·核数) / 分辨率 三行，顺序固定
  const dev = { model: 'MODEL-A', market_name: 'Test Model A', cpu_hardware: 'TEST-SOC', cpu_max_freq_mhz: '1804.8', screen_resolution: '1080×2388' };
  const lines = deviceInfoLines(dev, 8);
  eq(lines.length, 3, 'deviceInfoLines：全字段 → 3 行');
  eq(lines[0].label, '设备', 'deviceInfoLines：第 1 行标签=设备');
  eq(lines[0].value, 'Test Model A', 'deviceInfoLines：优先市场名');
  eq(lines[1].label, '芯片', 'deviceInfoLines：第 2 行标签=芯片');
  eq(lines[1].value, 'TEST-SOC · 1804.8MHz · 8 核', 'deviceInfoLines：芯片行硬件·主频·核数');
  eq(lines[2].label, '分辨率', 'deviceInfoLines：第 3 行标签=分辨率');
  eq(lines[2].value, '1080×2388', 'deviceInfoLines：分辨率值');
}
{
  // 市场名与型号代码相同 → 不重复附 "(代码)"
  const lines = deviceInfoLines({ model: 'MODEL-A', market_name: 'MODEL-A' }, null);
  eq(lines.length, 1, 'deviceInfoLines：同名不附型号 → 仅设备行');
  eq(lines[0].value, 'MODEL-A', 'deviceInfoLines：市场名==型号时不重复');
}
{
  // 无市场名 → 设备行只显示型号代码
  const lines = deviceInfoLines({ model: 'SYNTHETIC-MODEL', model_code:'synthetic-code' }, null);
  eq(lines.length, 1, 'deviceInfoLines：无市场名仅 1 行');
  eq(lines[0].value, 'SYNTHETIC-MODEL', 'deviceInfoLines：无市场名 → 用型号');
}
{
  // 缺哪个跳哪个：无分辨率 → 无第 3 行；无主频 → 芯片行不含 MHz
  const lines = deviceInfoLines({ model: 'MODEL-A', cpu_hardware: 'TEST-SOC' }, 8);
  eq(lines.length, 2, 'deviceInfoLines：缺分辨率 → 2 行');
  eq(lines[1].value, 'TEST-SOC · 8 核', 'deviceInfoLines：芯片行缺主频跳主频');
}
{
  // 核数仅随芯片信息出现：无芯片信息时不孤零零出 "8 核" 行
  const lines = deviceInfoLines({ model: 'MODEL-A', screen_resolution: '1080×2388' }, 8);
  eq(lines.length, 2, 'deviceInfoLines：无芯片信息 → 设备+分辨率 2 行');
  eq(lines[1].label, '分辨率', 'deviceInfoLines：无芯片行，第 2 行=分辨率');
}
{
  // device 无效 → 空数组（老数据无 device 时 report.html 不渲染设备块）
  eq(deviceInfoLines({cpu_count:6})[0].value,'6 核','原生核数无需芯片名称也显示');
  eq(deviceInfoLines({cpu_hardware:'TEST',cpu_count:6})[0].value,'TEST · 6 核','原生核数接入芯片行');
  eq(deviceInfoLines({cpu_count:true}).length,0,'拒绝布尔核数');
  eq(deviceInfoLines({network_state:{default_transport:'Wi-Fi',radio_technology:'NR',display_label:'5G',ssid:'private'}})[0].value,'Wi-Fi · NR · 5G','只显示明确网络字段不暴露SSID');
  eq(deviceInfoLines({network_state:{default_transport:null}}).length,0,'没有网络观测不猜测');
  eq(deviceInfoLines(null, 8).length, 0, 'deviceInfoLines：null → []');
  eq(deviceInfoLines({}, 8).length, 0, 'deviceInfoLines：空对象 → []');
  eq(deviceInfoLines(undefined, null).length, 0, 'deviceInfoLines：undefined → []');
}
{
  // formatDeviceInfo 基于 deviceInfoLines 重组，一行版语义一致（index.html 状态栏不变）
  const dev = { model: 'MODEL-A', market_name: 'Test Model A', cpu_hardware: 'TEST-SOC', cpu_max_freq_mhz: '1804.8', screen_resolution: '1080×2388' };
  eq(formatDeviceInfo(dev, 8),
     'Test Model A · TEST-SOC · 1804.8MHz · 8 核 · 1080×2388',
     'formatDeviceInfo：基于 lines 重组为一行');
}

// ---------------- computeCompleteness（v61：数据完整度/缺数率/缺数区间） ----------------
const computeCompleteness = window.PerfCharts && window.PerfCharts.computeCompleteness;
if (typeof computeCompleteness !== 'function') {
  console.error('[x] app.js 未导出 window.PerfCharts.computeCompleteness');
  process.exit(1);
}
{
  // 空输入
  const c0 = computeCompleteness([]);
  eq(c0.total, 0, 'computeCompleteness：空输入 total=0');
  eq(c0.worst, null, 'computeCompleteness：空输入无最差指标');
  eq(c0.metrics.fps.missing, 0, 'computeCompleteness：空输入缺数 0');
}
{
  // 事故形态（run 20260911_162353 抽象）：6 点里 FPS 只有 2 点有值
  const rows = [
    { t_ms: 0,    fps: { fps: 59.8, frame_p50_ms: 16.7 }, mem: { pss_kb: 100 }, therm: { temp_c: 30 } },
    { t_ms: 1000, fps: { fps: null, error: 'probe_fail' } },
    { t_ms: 2000, fps: { fps: null, error: 'probe_fail' } },
    { t_ms: 3000, fps: { fps: null, error: 'no_layer' } },
    { t_ms: 4000, fps: { fps: 59.9, frame_p50_ms: 16.8 } },
    { t_ms: 5000, fps: { fps: 59.8, frame_p50_ms: 16.7 } },
  ];
  const c = computeCompleteness(rows);
  eq(c.total, 6, 'computeCompleteness：总点数');
  eq(c.metrics.fps.missing, 3, 'computeCompleteness：FPS 缺数 3');
  eq(c.metrics.fps.pct, 50, 'computeCompleteness：FPS 缺数率 50%');
  eq(c.metrics.fps.reasons.probe_fail, 2, 'computeCompleteness：区分 probe_fail');
  eq(c.metrics.fps.reasons.no_layer, 1, 'computeCompleteness：区分 no_layer');
  eq(c.metrics.fps.gaps.length, 1, 'computeCompleteness：连续缺数合并为 1 段');
  eq(c.metrics.fps.gaps[0].from, 1, 'computeCompleteness：缺数段起点 1.0s');
  eq(c.metrics.fps.gaps[0].to, 3, 'computeCompleteness：缺数段终点 3.0s');
  eq(c.metrics.fps.gaps[0].n, 3, 'computeCompleteness：缺数段含 3 点');
  eq(c.metrics.mem.missing, 5, 'computeCompleteness：mem 缺数 5（仅首点有值）');
  eq(c.metrics.mem.reasons.no_value, 5, 'computeCompleteness：无错误码归为 no_value');
  eq(c.metrics.temp.missing, 5, 'computeCompleteness：温度同理');
  eq(c.worst, 'cpu', 'computeCompleteness：最差指标取缺数率最高（cpu 字段全缺=100%）');
}
{
  // 全有值 → 无缺数（报告顶部不显示卡片）
  const rows = [
    { t_ms: 0, fps: { fps: 60, frame_p50_ms: 16.7 }, cpu: { cpu_proc_pct: 10 }, mem: { pss_kb: 1 },
      net: { rx_kbps: 1, tx_kbps: 1 }, therm: { temp_c: 30 } },
    { t_ms: 1000, fps: { fps: 60, frame_p50_ms: 16.7 }, cpu: { cpu_proc_pct: 10 }, mem: { pss_kb: 1 },
      net: { rx_kbps: 1, tx_kbps: 1 }, therm: { temp_c: 30 } },
  ];
  const c = computeCompleteness(rows);
  eq(c.metrics.fps.missing, 0, 'computeCompleteness：完整数据缺数 0');
  eq(c.metrics.fps.gaps.length, 0, 'computeCompleteness：完整数据无缺数段');
  eq(c.worst_pct, 0, 'computeCompleteness：完整数据 worst_pct=0');
}
{
  // 首尾缺数（开区间）与网络"任一方向有值即算有值"
  const rows = [
    { t_ms: 0, net: { rx_kbps: null, tx_kbps: null } },
    { t_ms: 1000, net: { rx_kbps: 5, tx_kbps: null } },
    { t_ms: 2000, net: {} },
  ];
  const c = computeCompleteness(rows);
  eq(c.metrics.net.missing, 2, 'computeCompleteness：网络缺数 2（任一方向有值即有值）');
  eq(c.metrics.net.gaps.length, 2, 'computeCompleteness：首尾各 1 段缺数');
  eq(c.metrics.net.gaps[0].from, 0, 'computeCompleteness：首段起点 0s');
  eq(c.metrics.net.gaps[1].from, 2, 'computeCompleteness：尾段起点 2s');
}
{
  // 分级阈值（>5% 黄、>20% 红）
  const g = window.PerfCharts.completenessGrade;
  eq(g(0), 'ok', 'completenessGrade：0% 绿');
  eq(g(5), 'ok', 'completenessGrade：5% 仍绿');
  eq(g(20), 'warn', 'completenessGrade：20% 黄');
  eq(g(20.1), 'bad', 'completenessGrade：>20% 红');
}

// ---------------- renderCompleteness 文案映射（v70：缺数原因要说人话） ----------------
{
  // 最小 DOM stub：renderCompleteness 只用到 innerHTML/style/querySelector/classList
  const els = {};
  globalThis.document = {
    getElementById: function (id) {
      if (!els[id]) {
        els[id] = {
          innerHTML: '', style: {},
          querySelector: function () { return { setAttribute: function () {}, addEventListener: function () {} }; },
          classList: { toggle: function () { return true; } },
        };
      }
      return els[id];
    },
  };
  const rows = [
    { t_ms: 0, mem: { pid: null, pss_kb: null, error: 'no_pid' } },   // 进程未解析到
    { t_ms: 1000 },                                                    // 连对象都没有 → 采样未就绪
  ];
  const c = window.PerfCharts.computeCompleteness(rows);
  window.PerfCharts.renderCompleteness('cmpj', c);
  const html = els['cmpj'].innerHTML;
  eq(html.indexOf('进程未知(未解析到)') >= 0, true, '文案：no_pid → 「进程未知(未解析到)」');
  eq(html.indexOf('未取到值(无原因码)') >= 0, true, '文案：无错误码 → 「未取到值(无原因码)」');
  eq(html.indexOf('该指标无值') >= 0, false, '文案：不再出现含糊的「该指标无值」');
  eq(html.indexOf('cmpl-toggle') >= 0, true, '结构：输出可折叠的标题行按钮');
  eq(html.indexOf('cmpl-body') >= 0, true, '结构：输出可折叠的内容区');

  // v71：历史数据（v70 前）内存/网络缺数不带码，但 pid=None 可推断为"进程未知"
  const legacy = [
    { t_ms: 0, mem: { pid: null, pss_kb: null, vmrss_kb: null },   // 老格式：无 error 字段
      net: { pid: null, rx_kbps: null, tx_kbps: null } },
    { t_ms: 1000, mem: { pid: 13694, pss_kb: 900000 }, net: { pid: 13694, rx_kbps: 1 } },
  ];
  const c2 = window.PerfCharts.computeCompleteness(legacy);
  eq(c2.metrics.mem.reasons.no_pid, 1, '历史数据：内存 pid=None → 推断为进程未知');
  eq(c2.metrics.net.reasons.no_pid, 1, '历史数据：网络 pid=None → 推断为进程未知');
  // 有 pid 但无值（异常形态）→ 不推断为进程未知，仍归"无原因码"
  const odd = [{ t_ms: 0, mem: { pid: 13694, pss_kb: null } }];
  eq(window.PerfCharts.computeCompleteness(odd).metrics.mem.reasons.no_value, 1,
     '有 pid 无值 → 不误推断为进程未知');
}

// ---------------- Pin 蓝线像素 ↔ 索引换算（v66：扣除 ECharts grid 边距） ----------------
{
  const pixelToIdx = window.PerfCharts.pixelToIdx;
  const idxToPixel = window.PerfCharts.idxToPixel;
  eq(typeof pixelToIdx, 'function', 'pixelToIdx：已导出纯函数');
  eq(typeof idxToPixel, 'function', 'idxToPixel：已导出纯函数');

  eq(pixelToIdx(100, 1500, 1505, 56, 24), 47, 'pixelToIdx：长报告左段');
  eq(pixelToIdx(640, 1500, 1505, 56, 24), 619, 'pixelToIdx：长报告中段');
  eq(pixelToIdx(1430, 1500, 1505, 56, 24), 1455, 'pixelToIdx：长报告右段');
  eq(pixelToIdx(56, 1500, 1505, 56, 24), 0, 'pixelToIdx：绘图区左边界');
  eq(pixelToIdx(1476, 1500, 1505, 56, 24), 1504, 'pixelToIdx：绘图区右边界');
  eq(pixelToIdx(0, 1500, 1505, 56, 24), 0, 'pixelToIdx：越界左侧 clamp');
  eq(pixelToIdx(1500, 1500, 1505, 56, 24), 1504, 'pixelToIdx：越界右侧 clamp');

  eq(Math.abs(idxToPixel(47, 1500, 1505, 56, 24) - 100.4) < 0.5, true,
     'idxToPixel：索引 47 约为 100.4px');
  eq(idxToPixel(0, 1500, 1505, 56, 24), 56, 'idxToPixel：首索引在左边界');
  eq(idxToPixel(1504, 1500, 1505, 56, 24), 1476, 'idxToPixel：末索引在右边界');

  [0, 47, 619, 1455, 1504].forEach((i) => {
    eq(pixelToIdx(idxToPixel(i, 1500, 1505, 56, 24), 1500, 1505, 56, 24), i,
       '像素索引往返一致：' + i);
  });

  eq(pixelToIdx(100, 1500, 0, 56, 24), 0, 'pixelToIdx：n=0 退化输入');
  eq(pixelToIdx(100, 40, 10, 56, 24), 0, 'pixelToIdx：usable<=0 退化输入');
}

// ---------------- FPS 短窗聚合读取（v76：新 schema 优先、旧数据兼容） ----------------
{
  const metric = window.PerfCharts.fpsMetric;
  eq(typeof metric, 'function', 'fpsMetric：已导出');
  const row = {
    fps: { jank_rate: 0, frame_p95_ms: 16.7, frame_max_ms: 20 },
    fps_window_summary: { jank_rate: 0.1667, frame_p95_peak_ms: 80, frame_max_peak_ms: 120 },
  };
  eq(metric(row, 'jank_rate'), 0.1667, 'fpsMetric：优先短窗加权 Jank');
  eq(metric(row, 'frame_p95_ms'), 80, 'fpsMetric：优先短窗 P95 峰值');
  eq(metric(row, 'frame_max_ms'), 120, 'fpsMetric：优先短窗 Max 峰值');
  eq(metric({ fps: { jank_rate: 0.25 } }, 'jank_rate'), 0.25,
     'fpsMetric：旧数据回退顶层字段');
  eq(metric({}, 'jank_rate'), null, 'fpsMetric：缺失数据返回 null');

  const stats = window.PerfCharts.computeStats([
    { t_ms: 1000, fps: { fps: 50, jank_rate: 0, frame_p95_ms: 16.7 },
      fps_window_summary: { window_count: 2, jank_count: 5, jank_total: 30,
        jank_rate: 0.1667, frame_p95_peak_ms: 80 } },
    { t_ms: 2000, fps: { fps: 60, jank_rate: 0, frame_p95_ms: 16.7 },
      fps_window_summary: { window_count: 2, jank_count: 1, jank_total: 10,
        jank_rate: 0.1, frame_p95_peak_ms: 40 } },
  ]);
  eq(stats.jank_avg, 15, 'computeStats：Jank 按帧数全局加权');
  eq(stats.ft_p95_avg, 60, 'computeStats：短窗 P95 峰值再按报告点求均值');
  eq(stats.fps_windowed, true, 'computeStats：标记短窗 schema');
  eq(stats.jank_frame_weighted, true, 'computeStats：标记 Jank 帧加权口径');

  const oldStats = window.PerfCharts.computeStats([
    { t_ms: 1000, fps: { fps: 60, jank_rate: 0.1, frame_p95_ms: 16.7 } },
    { t_ms: 2000, fps: { fps: 60, jank_rate: 0.3, frame_p95_ms: 33.3 } },
  ]);
  eq(oldStats.jank_avg, 20, 'computeStats：旧数据保持逐点 Jank 均值');
  eq(oldStats.ft_p95_avg, 25, 'computeStats：旧数据保持逐点 P95 均值');
  eq(oldStats.fps_windowed, false, 'computeStats：旧数据不误标短窗 schema');
  eq(oldStats.jank_frame_weighted, false, 'computeStats：旧数据不误标帧加权');
}

// ---------------- 指标新鲜度（v79：统计排除重复 latest） ----------------
{
  const isFresh = window.PerfCharts.metricIsFresh;
  eq(typeof isFresh, 'function', 'metricIsFresh：已导出');
  eq(isFresh({}, 'mem'), true, 'metricIsFresh：旧数据默认按新采样兼容');
  eq(isFresh({ metric_meta: { mem: { is_reused: false } } }, 'mem'), true,
     'metricIsFresh：明确的新采样保留');
  eq(isFresh({ metric_meta: { mem: { is_reused: true } } }, 'mem'), false,
     'metricIsFresh：复用快照被排除');

  const stats = window.PerfCharts.computeStats([
    { t_ms: 1000, cpu: { cpu_proc_pct: 10 }, mem: { pss_kb: 102400 }, therm: { temp_c: 30 },
      metric_meta: { cpu: { is_reused: false }, mem: { is_reused: false }, therm: { is_reused: false } } },
    { t_ms: 2000, cpu: { cpu_proc_pct: 90 }, mem: { pss_kb: 102400 }, therm: { temp_c: 30 },
      metric_meta: { cpu: { is_reused: false }, mem: { is_reused: true }, therm: { is_reused: true } } },
    { t_ms: 3000, cpu: { cpu_proc_pct: 20 }, mem: { pss_kb: 307200 }, therm: { temp_c: 40 },
      metric_meta: { cpu: { is_reused: false }, mem: { is_reused: false }, therm: { is_reused: false } } },
  ]);
  eq(stats.cpu_avg, 40, 'computeStats：CPU 使用三个新样本');
  eq(stats.pss_avg, 200, 'computeStats：内存复用点不重复加权');
  eq(stats.pss_peak, 300, 'computeStats：内存峰值仍取新采样最大值');
  eq(stats.temp_avg, 35, 'computeStats：温度复用点不重复加权');
  eq(stats.freshness_aware, true, 'computeStats：标记新鲜度 schema');

  const oldStats = window.PerfCharts.computeStats([
    { t_ms: 1000, mem: { pss_kb: 102400 } },
    { t_ms: 2000, mem: { pss_kb: 307200 } },
  ]);
  eq(oldStats.pss_avg, 200, 'computeStats：旧 JSONL 仍统计全部报告点');
  eq(oldStats.freshness_aware, false, 'computeStats：旧 JSONL 不误标新鲜度 schema');
}

// ---------------- 隐藏图表隔离（v88：FPS/帧时间全缺不中断报告） ----------------
{
  const oldDocument = globalThis.document;
  const cards = {};
  ['chart-fps', 'chart-frametime', 'chart-cpu', 'chart-mem', 'chart-net', 'chart-temp']
    .forEach((id) => { cards[id] = { parentElement: { style: {} } }; });
  globalThis.document = { getElementById: (id) => cards[id] || null };

  function fakeChart() {
    return {
      setOptionCalls: 0,
      resizeCalls: 0,
      setOption(o) { this.option=o; this.setOptionCalls++; },
      resize() { this.resizeCalls++; },
    };
  }
  const charts = {
    fps: fakeChart(), frametime: fakeChart(), cpu: fakeChart(),
    mem: fakeChart(), net: fakeChart(), temp: fakeChart(),
  };
  const rows = [0, 1].map((i) => ({
    t_ms: i * 1000,
    fps: { error: 'gfx_unavailable' },
    cpu: { cpu_total_pct: 30, cpu_proc_pct: 10 },
    mem: { pss_kb: 102400 },
    net: { rx_kbps: 1, tx_kbps: 1 },
    therm: { temp_c: 35, power_w: 2 },
  }));
  window.PerfCharts.renderAll(charts, rows, { zoom: true });

  eq(cards['chart-fps'].parentElement.style.display, 'none', '全缺 FPS：隐藏 FPS 卡片');
  eq(cards['chart-frametime'].parentElement.style.display, 'none', '全缺帧时间：隐藏帧时间卡片');
  eq(charts.fps.setOptionCalls, 0, '全缺 FPS：不对 0×0 隐藏图调用 setOption');
  eq(charts.frametime.setOptionCalls, 0, '全缺帧时间：不对 0×0 隐藏图调用 setOption');
  cards['chart-gpu']={parentElement:{style:{}}};
  charts.gpu=fakeChart();
  const paintGpu = data => window.PerfCharts.renderAll(charts,data.map((gpu,i)=>({t_ms:i*1000,gpu})),{zoom:true});
  paintGpu([{load_pct:0},{load_pct:null}]);
  eq(charts.gpu.option.yAxis.map(a=>a.position+':'+a.max).join(','),'left:100','Android GPU 单轴显示整机负载');
  eq(JSON.stringify(charts.gpu.option.series[0].data),'[0,null]','Android GPU 保留负载零和缺测');
  const androidRows=[0,null,null,50].map((v,i)=>({t_ms:i*500,cpu:{cpu_proc_pct:10,pid:1},gpu:{load_pct:v}}));
  window.PerfCharts.renderAll(charts,androidRows,{zoom:true});
  eq(charts.gpu.option.series[0].data[1]?.held,true,'安卓半秒窗沿用真实零值');
  eq(charts.gpu.option.series[0].data[2],null,'安卓连续第二次缺测留空');
  eq(androidRows[1].gpu.load_pct,null,'绘图沿用不修改安卓原始观测');
  eq(charts.gpu.option.series.length,1,'安卓 GPU 使用单一负载图例');
  eq(charts.gpu.option.legend.right,8,'安卓 GPU 使用中台单轴图例位置');
  const staggered=Array.from({length:12},(_,i)=>({
    t_ms:i*500,cpu:{pid:1,cpu_proc_pct:8},
    gpu:i<6?{load_pct:0}:{load_pct:null,error:'gpu_unavailable'},
    metric_meta:{gpu:{seq:1+Math.floor(i/2),sampled_at_ms:Math.floor(i/2)*1000,is_reused:!!(i%2)}}}));
  function paintStaggered(rows){
    window.PerfCharts.renderAll(charts,rows,{zoom:true});
    return charts.gpu.option.series[0].data;
  }
  const staggeredData=paintStaggered(staggered);
  eq(staggeredData[6]?.held,true,'安卓 500ms 报告中复用快照不清空 1s GPU 的上一窗');
  eq(staggeredData[7]?.value,0,'同一缺测序号的重复快照保留零值标记');
  eq(staggeredData[8],null,'新序号连续缺测仍断开');
  eq(staggered[6].gpu.load_pct,null,'绘图后缺测原值不变');
  for(const reason of ['gpu_timeout','gpu_reconnecting','gpu_read_fail','gpu_stopped']){
    const broken=staggered.slice(); broken[6]={...broken[6],gpu:{load_pct:null,error:reason}};
    eq(paintStaggered(broken)[6],null,reason+' 不沿用');
  }
  const jumped=staggered.slice();jumped[6]={...jumped[6],metric_meta:{gpu:{seq:5,sampled_at_ms:3000}}};
  eq(paintStaggered(jumped)[6],null,'跳过样本序号不可跨窗沿用');
  const switched=staggered.slice();switched[6]={...switched[6],cpu:{pid:2,cpu_proc_pct:1}};
  eq(paintStaggered(switched)[6],null,'换进程不可沿用 GPU');
  paintGpu([null]);
  eq(cards['chart-gpu'].parentElement.style.display,'none','旧 Android 报告无 GPU 图卡');
  eq(charts.fps.resizeCalls, 0, '全缺 FPS：不 resize 隐藏图');
  eq(charts.frametime.resizeCalls, 0, '全缺帧时间：不 resize 隐藏图');
  eq(charts.cpu.setOptionCalls > 0, true, 'FPS 全缺时 CPU 仍正常渲染');
  eq(charts.mem.setOptionCalls > 0, true, 'FPS 全缺时内存仍正常渲染');
  eq(charts.net.setOptionCalls > 0, true, 'FPS 全缺时网络仍正常渲染');
  eq(charts.temp.setOptionCalls > 0, true, 'FPS 全缺时温度仍正常渲染');
  window.PerfCharts.renderAll(charts,[{t_ms:0,fps:{fps:59.763,jank_rate:.0345}}],{zoom:true});
  const tooltip=charts.fps.option.tooltip.formatter([{dataIndex:0,axisValue:0}]);
  eq(tooltip.includes('59.8') && tooltip.includes('Jank') && !tooltip.includes('3.45'),true,'Android 悬浮帧率保留一位，旧报告不能用比例推断事件次数');
  eq(charts.fps.option.series[0].data[0][1],59.763,'帧率曲线保留完整采样精度');
  const pc=window.PerfCharts, linked=[charts.fps,charts.cpu], chartNodes=[cards['chart-fps'],cards['chart-cpu']];
  pc.renderAll(charts,[500,1500,2500].map(t_ms=>({t_ms,fps:{fps:60},cpu:{cpu_proc_pct:10}})),{zoom:true});
  const oldEcharts=globalThis.echarts;
  try {
    globalThis.echarts={getInstanceByDom:n=>linked[chartNodes.indexOf(n)]};
    globalThis.document.querySelectorAll=()=>chartNodes;
    linked.forEach(c=>Object.assign(c,{
      group:'report', isDisposed:()=>false, on(event,fn){this[event]=fn;},
      getDom:()=>({clientWidth:500,clientHeight:150}),
      getModel:()=>({getComponent:()=>({coordinateSystem:{getRect:()=>({y:0,height:100})}})}),
      convertToPixel:(_,value)=>value*100, dispatchAction(action){this.action=action;},
    }));
    pc.enableLink('report');
    const pointer=value=>({axesInfo:[{axisDim:'x',axisIndex:0,value}]});
    charts.fps.updateAxisPointer(pointer(2));
    eq(charts.cpu.action.axesInfo[0].value,2,'Android 帧窗 2.5 秒与资源图同在第 2 个类目索引');
    charts.cpu.updateAxisPointer(pointer(1));
    eq(charts.fps.action.axesInfo[0].value,1,'Android 资源图类目索引 1 精确对齐 1.5 秒帧窗');
    eq(charts.fps.action.axesInfo[0].axisIndex,0,'跨图联动定位到帧率和次数共用的时间轴');
    charts.cpu.updateAxisPointer({axesInfo:[]});
    eq(charts.fps.action.currTrigger,'leave','鼠标离开资源图时帧率与卡顿图同步收起悬停');
  } finally {globalThis.echarts=oldEcharts;}
  globalThis.document = oldDocument;

  eq(window.PerfCharts._reasonText('gfx_unavailable'),
     'gfxinfo 不支持该应用，已回退 SurfaceFlinger',
     'gfx_unavailable：完整度卡片显示中文回退说明');
}

// ---------------- FPS 质量标记可见性（v90） ----------------
{
  const qualityNote = window.PerfCharts.fpsQualityNote;
  eq(qualityNote([{ fps: { fps: 60 } }]), '', 'FPS 质量正常：不增加噪声');
  eq(qualityNote([
    { fps: { fps: 90, fps_warn: 'low_frames', fps_clamped: true } },
    { fps: { fps: 80, fps_warn: 'low_frames' } },
  ]), '  ⚠低帧数低置信 2 点 · FPS钳制 1 点',
  'FPS 质量异常：汇总低置信与钳制点');
  eq(qualityNote([
    { fps: { fps: 90, fps_warn: 'low_frames', fps_clamped: true },
      metric_meta: { fps: { is_reused: true } } },
  ]), '', 'FPS 质量标记：不重复统计复用快照');
}

// A shared Y axis looks for isolated peaks within each series. Manual overrides
// affect the plot coordinates only; tooltip and source values stay in native units.
{
  const data = [...Array(36).fill(22.5), 0, 125, 200, null, 2778.26];
  const yAxis = {type:'value', name:'ms', min:0, nameGap:36};
  function option(values, axisMode='auto', extra={}, state={}) {
    return window.PerfCharts.metricOption({scaleEligible:true, frameTimeMs:true, axisMode, yAxis,
      series:[{name:'Max', data:values}], ...extra}, state);
  }
  const state = {}, scaled = option(data,'auto',{},state);
  eq(state.axes.join(','),'symlog','孤立长尾选保零对数');
  eq(scaled.yAxis.name,'ms · 保零对数','非线性坐标明确标示');
  eq(scaled.series[0].data[36],0,'坐标原点保留实测零');
  eq(scaled.series[0].data[39],null,'缺测仍断线');
  eq(scaled.series[0].data[40],Math.log1p(2778.26/state.profiles[0].k)/Math.LN2,'尖峰使用连续保零映射');
  eq(scaled.yAxis.axisLabel.formatter(1),'20','纵轴显示还原后的毫秒');
  eq(scaled.tooltip.formatter([{dataIndex:40}]).includes('2778.26 ms'),true,'尖峰悬停读取原始值');
  eq(data[40],2778.26,'保零绘制不改写数据源');
  eq(option(data,'linear').series[0].data,data,'指定线性使用原始数组');
  eq(option(data,'linear').yAxis.axisLabel.formatter,null,'线性恢复原刻度格式');
  eq(option([1,5],'symlog').yAxis.name,scaled.yAxis.name,'手动压缩可以用于小样本');
  eq(option([-1,0,5],'symlog').yAxis.name,'ms','含负数的轴不丢失负值');
  eq(option([null,0,0],'symlog').yAxis.name,'ms','全零轴沿用有效的线性刻度');
  eq(option([...Array(18).fill(50),500]).yAxis.name,'ms','少于20个有效值不能自动压缩');
  eq(option([...Array(19).fill(50),400]).yAxis.name,scaled.yAxis.name,'95%在峰值八分之一以内触发自动压缩');
  eq(option([...Array(19).fill(50),399]).yAxis.name,'ms','不足八倍不能自动压缩');
  eq(option([...Array(18).fill(50),401,600]).yAxis.name,'ms','持续高值超过5%沿用线性');
  eq(option(data,'auto',{scaleEligible:false}).series[0].data,data,'未参与选轴的指标保持原始值');
  const mixed = option(data,'auto',{series:[{data:Array(100).fill(20)},{data:[200,200,700]}]});
  eq(mixed.yAxis.name,'ms','小样本高值序列不能被另一序列稀释');
  const network = {frameTimeMs:false,scaleEligible:false,series:[
    {name:'下行',rateDirection:'下行',data:data.map((v,i)=>[i,v])},
    {name:'上行',rateDirection:'上行',data:[[39.5,28],[40,30]]}
  ]};
  const dual = option(data,'auto',network,state);
  eq(dual.yAxis[0].max/dual.yAxis[1].max,20,'峰比约93时弱方带宽刻度放大20倍');
  eq(dual.series[0].data,network.series[0].data,'下行的千级短峰使用原始坐标');
  eq(dual.series[1].data,network.series[1].data,'线性方向沿用原数组');
  const hover = dual.tooltip.formatter([{value:dual.series[0].data[40],dataIndex:40}]);
  eq(hover.includes('2778.26') && hover.includes('30.00'),true,'双轴按独立时间读原值');
  eq(dual.yAxis[0].name,'下行 KB/s','强侧轴名保留物理单位');
}

// ---------------- 长报告悬停稳定性（v91 / 前端 v72） ----------------
{
  const oldDocument = globalThis.document;
  const cards = {};
  ['chart-fps', 'chart-frametime', 'chart-cpu', 'chart-mem', 'chart-net', 'chart-temp']
    .forEach((id) => { cards[id] = { parentElement: { style: {} } }; });
  globalThis.document = { getElementById: (id) => cards[id] || null };

  function captureChart() {
    return {
      options: [],
      setOption(opt) { this.options.push(opt); },
      resize() {},
    };
  }
  const charts = {
    fps: captureChart(), frametime: captureChart(), cpu: captureChart(),
    mem: captureChart(), net: captureChart(), temp: captureChart(),
  };
  const rows = [{
    t_ms: 1000,
    fps: { fps: 60, jank_rate: 0, frame_p50_ms: 16.7, frame_p95_ms: 16.8, frame_max_ms: 17 },
    cpu: { cpu_total_pct: 30, cpu_proc_pct: 50 },
    mem: { pss_kb: 102400, vmrss_kb: 204800 },
    net: { rx_kbps: 1, tx_kbps: 1 },
    therm: { temp_c: 35, power_w: 2 },
  }];
  window.PerfCharts.renderAll(charts, rows, { zoom: true });
  const fpsOption = charts.fps.options[0];
  eq(fpsOption.series.filter(s=>s.type==='line' && s.id==='frame-fps').every(s=>s.emphasis?.disabled===true), true,
     '长报告悬停：线系列禁用默认 emphasis 重画');
  eq(fpsOption.tooltip.transitionDuration, 0,
     '长报告悬停：tooltip 不做跨图位置过渡');
  eq(fpsOption.tooltip.axisPointer.animation, false,
     '长报告悬停：联动白线不做延迟动画');
  for (const chart of Object.values(charts)) {
    const opt = chart.options.find(o => o.series);
    eq(opt.series.filter(s=>s.type==='line' && s.data.length).every(line => line.connectNulls === false), true, '所有指标缺数断线');
  }
  eq([].concat(fpsOption.grid).length,1,'FPS 与卡顿柱共享一个绘图区');
  eq([].concat(fpsOption.xAxis).filter(x=>x.show!==false).length,1,'绘图区只有一条可见时间轴');
  eq(fpsOption.xAxis[1].data,charts.net.options[0].xAxis.data,'Android 帧图与网络图共享时间类目');
  eq(fpsOption.xAxis[1].axisLabel.formatter,charts.net.options[0].xAxis.axisLabel.formatter,'Android 帧图与网络图共享时间标签精度');
  eq((fpsOption.yAxis[0].position??'left')==='left' && fpsOption.yAxis[1].position==='right'
    && fpsOption.yAxis[1].minInterval===1,true,'FPS 用左轴，卡顿次数用右侧整数刻度');
  eq(charts.mem.options[0].series[1].lineStyle.width,2.2,'共享绘图保留Android RSS原线宽');
  eq(charts.mem.options[0].series[0].data[0],100,'共享绘图保留Android PSS转换');
  eq(charts.mem.options[0].yAxis.name,'MB','共享绘图保留Android历史单位标签');
  const gapRows = [0, 1, 2].map(i => ({ ...rows[0], t_ms: i * 500,
    fps: i === 1 ? { status: 'paused' } : rows[0].fps }));
  charts.frametime.options = [];
  window.PerfCharts.renderAll(charts, gapRows, { zoom: true });
  eq(charts.frametime.options[0].series[0].data[1] == null, true, '暂停帧时间不填值');
  eq(charts.frametime.options[0].series[0].data[2], 16.7, '恢复后保留真实帧时间');
  const longRows = Array.from({ length: 6001 }, (_, i) => ({ ...rows[0], t_ms: i * 500 }));
  longRows[1] = { ...longRows[1], fps: { status: 'paused' } };
  charts.frametime.options = [];
  window.PerfCharts.renderAll(charts, longRows, { zoom: true });
  const thinned = charts.frametime.options[0].series[0].data;
  eq(thinned.length <= 3000, true, '长报告仍限制显示点数');
  eq(thinned[1], null, '抽稀跨过的单点缺数仍断线');
  eq(thinned[2], 16.7, '抽稀断线后恢复数据');
  eq(longRows[2].fps.frame_p50_ms, 16.7, '显示断线不修改原始指标');
  longRows[5] = {...longRows[5], fps_window_summary:{window_count:1,frame_max_peak_ms:2778.26}};
  longRows[15] = {...longRows[15], net:{rx_kbps:17517.51,tx_kbps:1}};
  longRows[49] = {...longRows[49], net:{rx_kbps:1,tx_kbps:5}};
  charts.frametime.options = [];
  charts.net.options = [];
  window.PerfCharts.renderAll(charts, longRows, {zoom:true});
  const peakOption = charts.frametime.options[0], peakIndex = peakOption.xAxis.data.indexOf(2.5);
  eq(peakOption.yAxis.name,'ms · 保零对数','长报告以原始观测判断是否需要压缩');
  eq(peakIndex>=0 && peakOption.xAxis.data.length<=3000 &&
    peakOption.series[2].data[peakIndex]===Math.max(...peakOption.series[2].data),true,'抽稀仍保留峰值的真实时刻和原有点数上限');
  eq(peakOption.tooltip.formatter([{dataIndex:peakIndex}]).includes('2778.26 ms'),true,'长报告峰值悬停与原始短窗峰值对齐');
  eq(charts.frametime.__rangeSource.lines(2.5,2.5).some(line=>line.includes((2778.26).toLocaleString()+' ms')),true,'同一峰值区间统计仍以原始毫秒计算');
  const netOption=charts.net.options[0];
  for(const [i,seq] of [[0,1],[1,1],[2,2]]){
    longRows[i]={...longRows[i],net:{rx_kbps:976.5625,tx_kbps:0},metric_meta:{net:{seq:seq,sampled_at_ms:seq===1?0:1000,is_reused:i===1}}};
  }
  longRows[1].metric_meta.mem={is_reused:true};
  longRows[1].mem={pss_kb:1024,vmrss_kb:1024};
  longRows[2].mem={pss_kb:0,vmrss_kb:205824};
  longRows[2].target_generation=1;
  longRows[3]={...longRows[3],target_generation:2};
  window.PerfCharts.renderAll(charts,longRows,{zoom:true});
  const memory=charts.mem.__rangeSource.lines(0,1);
  eq(memory[1].direction,'down','PSS 负变化为减少色');
  eq(memory[3].direction,'up','RSS 正变化为增加色');
  eq(charts.mem.__rangeSource.lines(.5,1)[1].direction,'neutral','缺测保持中性色');
  eq(memory[0],'PSS　平均 50 MB　最高 100 MB　最低 0 MB','Android 内存按完整原始选区统计并跳过复用行');
  eq(memory[1].endpoints+memory[1].delta,'起始 100 MB　结束 0 MB　净变化 -100 MB','Android PSS 降至零保留符号和单位');
  eq(memory[3].endpoints+memory[3].delta,'起始 200 MB　结束 201 MB　净变化 +1 MB','Android RSS 独立计算');
  eq(charts.mem.__rangeSource.lines(.5,1)[1].endpoints+charts.mem.__rangeSource.lines(.5,1)[1].delta,'起始 0 MB　结束 —　净变化 —','单点不能推导零增量');
  eq(charts.mem.__rangeSource.lines(1,1.5)[1].delta.endsWith('净变化 —'),true,'Android 不跨目标代次计算内存变化');
  eq(charts.net.__rangeSource.lines(0,1).at(-1),'下行小计 约 1 MB　上行小计 约 0 MB　合计 约 1 MB','Android 选区按实际采样窗口去重并换算字节');
  eq(netOption.xAxis.data,peakOption.xAxis.data,'长报告的上下行与帧时间共用同一组抽稀时刻');
  eq(netOption.yAxis.map(axis=>axis.name).join('/'),'下行 KB/s/上行 KB/s','长报告两侧轴名仅展示方向与物理单位');
  eq(netOption.yAxis[0].max/netOption.yAxis[1].max,1000,'长报告网络纵轴在同一零线上保持标注的比例');
  eq(netOption.tooltip.formatter([{dataIndex:netOption.xAxis.data.indexOf(7.5)}]).includes('17517.51'),true,'抽稀前的独立下行峰保留正确时间和原值');
  eq(netOption.series[1].data[netOption.xAxis.data.indexOf(24.5)],5,'线性上行也保留其独立峰值');
  longRows[3]={...longRows[3],therm:{temp_c:-3,power_w:2}};
  longRows[47]={...longRows[47],therm:{temp_c:35,power_w:80}};
  window.PerfCharts.renderAll(charts,longRows,{zoom:true});
  const thermal=charts.temp.options.filter(o=>o.yAxis).at(-1);
  eq(thermal.yAxis.name,'°C','历史温度图只使用摄氏度轴');
  eq(thermal.yAxis.min<=-3 && thermal.series[0].data[thermal.xAxis.data.indexOf(1.5)]===-3,true,'温度抽稀保留原始负谷');
  eq(thermal.series.map(s=>s.name).join(','),'温度°C','旧报告带功率字段时也只绘制温度');
  eq(Object.entries(charts).every(([key,c])=>key==='frametime' ? window.PerfCharts.getAxisScale(c)?.mode==='auto' :
    window.PerfCharts.getAxisScale(c)===null && window.PerfCharts.setAxisScale(c,'symlog')===null),true,'Android 真实报告入口仅帧时间图开放自动和手动刻度');
  const previousThermalUpdates=charts.temp.options.length;
  window.PerfCharts.renderAll(charts,[{t_ms:1000,therm:{temp_c:null,power_w:-2}}],{zoom:true});
  eq(charts.temp.options.length,previousThermalUpdates,'旧报告仅含功率时不绘制温度卡');
  globalThis.document = oldDocument;
}

// ---------------- 跨图 tooltip 完整性（v92 / 前端 v73） ----------------
{
  const points = [
    {time:0,fps:59.75,jank:3,big:1},
    {time:1,fps:0,jank:0,big:0},
    {time:2,fps:60,jank:null,big:null},
    {time:3,fps:48.25,jank:2,big:null},
  ];
  const chart = {setOption(o){this.option=o;}};
  window.PerfCharts.renderFrameChart(chart,{points,zoom:true,xAxis:{type:'value',min:0,max:3}});
  const opt=chart.option, series=id=>opt.series.find(s=>s.id===id);
  const normal=series('frame-ordinary'), big=series('frame-big'), total=series('frame-total');
  function at(s,t) {
    const x=s.dimensions.indexOf(s.encode.x), y=s.dimensions.indexOf(s.encode.y);
    return s.data.find(p=>p[x]===t)?.[y];
  }
  eq(at(normal,0),2,'卡顿窗普通部分为 Jank 减 BigJank');
  eq(at(big,0),1,'BigJank 按次数进入同窗堆叠');
  eq(normal.stack===big.stack && [normal,big,total].every(s=>(s.xAxisIndex??0)===0 && s.yAxisIndex===1),true,
    '三种次数柱使用共同时间轴及右纵轴，分级次数纵向堆叠');
  eq((series('frame-fps').yAxisIndex??0)===0 && (series('frame-fps').xAxisIndex??0)===0,true,'FPS 折线在相同时间位置读取左轴');
  eq(normal.dimensions[0]===normal.encode.y && big.dimensions[0]===big.encode.y,true,'双数值轴首维指定为次数，ECharts 才能纵向相加');
  eq(at(total,3),2,'分级缺失的窗口保留真实总次数');
  eq((at(big,3)??null)===null,true,'分级缺失没有虚构 BigJank');
  eq(opt.dataZoom.some(z=>[].concat(z.xAxisIndex??0).join(',')==='0'),true,'缩放指向折线和次数柱共同的时间轴');
  eq([normal,big,total].every(s=>at(s,2)===null) && opt.series.every(s=>s.type!=='custom'),true,'缺少卡顿次数的窗口留白');
  eq([].concat(opt.xAxis).every(axis=>axis.axisPointer.triggerEmphasis===false),true,'帧率图时间指针保留读数并关闭高亮');
  const hover=t=>opt.tooltip.formatter([{axisValue:t}]);
  eq(hover(2).includes('Jank —，其中 BigJank —') && hover(1).includes('Jank 0 次，其中 BigJank 0 次'),true,'空白窗口的气泡区分缺测和有效零次');
  eq(series('frame-fps').data.find(([sec])=>sec===2)[1],60,'同窗卡顿计数缺失时保留独立有效的帧率观测');
  window.PerfCharts.setFramePin(chart,2);
  const pin=chart.option.series[0];
  eq(series(pin.id).data.length===0 && pin.markLine.data[0].xAxis===2,true,'缺测窗仍能锁线，锁线独立于各条指标的显示状态');
  window.PerfCharts.setFramePin(chart,null);
  eq(chart.option.series[0].markLine.data.length,0,'缺测窗能正常解除锁定');
}

{
  const render = window.PerfCharts.axisTooltipHtml;
  eq(typeof render, 'function', 'tooltip 完整性：纯函数已导出');
  const series = [
    { name: 'FPS', color: '#4fc3f7', data: [60, 48.97] },
    { name: 'Jank%(短窗合并)', color: '#ff8a65', data: [0, 2.08] },
  ];
  // 模拟 echarts.connect 只传回 Jank 一个 param；输出仍须从目标图数据重建两项。
  const html = render(series, [{ seriesIndex: 1, dataIndex: 1, axisValueLabel: '1041.7', value: 2.08 }]);
  eq(html.indexOf('1041.7') >= 0, true, 'tooltip 完整性：保留时间标题');
  eq(html.indexOf('FPS') >= 0 && html.indexOf('48.97') >= 0, true,
     'tooltip 完整性：单序列联动仍补齐 FPS');
  eq(html.indexOf('Jank%(短窗合并)') >= 0 && html.indexOf('2.08') >= 0, true,
     'tooltip 完整性：保留命中的 Jank');
  eq(html.indexOf('48.97') < html.indexOf('2.08'), true,
     'tooltip 完整性：维持按数值降序展示');
  eq(render(series, []).length, 0, 'tooltip 完整性：空参数安全返回');
}

// ---------------- 区间标注映射（v94 / 前端 v75） ----------------
{
  const areas = window.PerfCharts.annotationMarkAreas([
    { t_ms: 0 }, { t_ms: 1000 }, { t_ms: 2000 }, { t_ms: 3000 },
  ], [
    { start_ms: 900, end_ms: 2200, text: '战斗', color: '#ff7043' },
    { start_ms: -500, end_ms: 500, text: '开场', color: '#4fc3f7' },
    { start_ms: 5000, end_ms: 6000, text: '窗口外', color: '#ffffff' },
    { start_ms: 1000, end_ms: 1000, text: '空区间', color: '#ffffff' },
    { start_ms: 2500, end_ms: null, text: '进行中', color: '#66bb6a' },
  ], true);
  eq(areas.length, 3, '区间标注：过滤窗口外和空区间，保留进行中 Label');
  eq(areas[0][0].xAxis, 1, '区间标注：起点吸附最近采样点');
  eq(areas[0][1].xAxis, 2, '区间标注：终点吸附最近采样点');
  eq(areas[1][0].xAxis, 0, '区间标注：与窗口相交时裁剪到首点');
  eq(areas[0][0].label.formatter, '战斗', '区间标注：保留备注标签');
  eq(areas[0][0].itemStyle.color, 'rgba(255,112,67,0.18)',
     '区间标注：十六进制颜色转半透明色带');
  eq(areas[2][1].xAxis, 3, '区间标注：进行中 Label 自动延伸到最新采样点');
}

// v85：报告操作只认看板伺服的 /api/raw；离线文件不猜端口/路径。
const actionChecks = [];
{
  const source = fs.readFileSync(path.join(__dirname, '..', '..', 'web', 'assets',
                                           'history', 'report_actions.js'), 'utf8');
  new Function('document',source)({querySelectorAll:()=>[]});
  const actions = window.PerfReportActions;
  actionChecks.push((async function() {
    function load(hash,protocol='http:',reject=false) {
      const requests=[];
      const win={location:{protocol,hostname:'127.0.0.1',hash},PerfHistorySession:Promise.resolve(null),
        fetch(url){
          requests.push(url);
          if(reject && url.includes('/api/report?'))return Promise.reject(new Error('read failure'));
          return Promise.resolve({json:()=>Promise.resolve(url)});
        }};
      new Function('document','window',source)({currentScript:{hasAttribute:key=>key==='data-history-entry'}},win);
      return {requests,actions:win.PerfReportActions};
    }
    const name='android/一局 & #1.jsonl';
    const hash='#name='+encodeURIComponent(name);
    const page=load(hash);
    eq(page.requests.length,2,'指定报告预读与目录同步发起');
    eq(page.actions.linkedName(),name,'链接中的空格和特殊字符只解码一次');
    await page.actions.readRuns();
    const url=await page.actions.readRows(name);
    eq(page.requests.length,2,'消费首屏结果时不再请求数据');
    eq(new URL(url,'http://localhost').searchParams.get('name'),name,'预读保留报告名原文');
    await page.actions.readRuns();
    await page.actions.readRows(name);
    eq(page.requests.length,4,'轮询与重开不复用上次的响应');
    const changed=load(hash);
    eq((await changed.actions.readRows('other.jsonl')).includes('other.jsonl'),true,'新选择不会消费旧报告');
    eq(load('').requests.join(''),'/api/runs','无指定报告时只读目录');
    eq(load('#name=%').requests.length,1,'无效转义不发起报告读取');
    eq(load(hash,'file:').requests.length,0,'离线报告不预取本地服务');
    const failed=load(hash,'http:',true);
    const msg=await failed.actions.readRows(name).catch(error=>error.message);
    eq(msg,'read failure','保留提前读取报告时的错误');
  })());
  const loc = (protocol, hostname, pathname, search) =>
    ({protocol, hostname, pathname, search});
  eq(actions.reportNameFromLocation(
    loc('http:', '127.0.0.1', '/api/raw', '?name=%E5%A4%A7%E5%8E%85%2Fperfcollect_1.html')),
    '大厅/perfcollect_1.html', '在线报告取得准确相对路径');
  eq(actions.reportNameFromLocation(
    loc('http:', '127.0.0.1', '/api/raw', '?name=ios%2Fperfcollect_1.html&batch=1')),
    'ios/perfcollect_1.jsonl', '临时批次网页通过主报告定位目录和 ZIP');
  eq(actions.reportNameFromLocation(
    loc('file:', '', '/tmp/report.html', '')), null, '单独打开 HTML 不猜服务端路径');
  eq(actions.reportNameFromLocation(
    loc('http:', 'external.example', '/api/raw', '?name=report.html')), null,
    '非本机网页不开放报告操作');
  eq(actions.reportNameFromLocation(
    loc('http:', 'localhost', '/report.html', '?name=report.html')), null,
    '普通看板页不冒充自包含报告');
  let notice = '', calls = 0;
  actions.run('folder', null, (text) => { notice = text; },
              () => { calls++; });
  eq(notice.indexOf('需要在本工具看板中打开') >= 0, true,
     '离线点击显示可读提示');
  eq(calls, 0, '离线点击不请求未知服务器');
  actionChecks.push(actions.run('folder', 'run/report.jsonl',
                                (text) => { notice = text; },
                                () => Promise.reject(new Error('服务已关闭')))
    .then((ok) => {
      eq(ok, false, '看板服务关闭时操作失败但不抛出');
      eq(notice.indexOf('服务已关闭') >= 0, true, '服务不可达有可读提示');
    }));
  actionChecks.push((async function () {
    const requests=[], downloads=[], notes=[];
    const notify=text=>notes.push(text);
    const prepare=(url,opts)=>new Promise(resolve=>requests.push({url,opts,resolve}));
    const download=url=>downloads.push(url);
    const first=actions.run('zip','目录/a.html',notify,prepare,download);
    const again=actions.run('zip','目录/a.jsonl',notify,prepare,download);
    eq(again===first,true,'同报告两种入口共享准备 Promise');
    eq(notes.join(','),'正在准备 ZIP…','点击后立即提示，不等后端返回');
    const second=actions.run('zip','b.jsonl',notify,prepare,download);
    await Promise.resolve();
    eq(requests.length,2,'两份报告可分别准备，同份只发一次请求');
    eq([requests[0].opts.method,decodeURIComponent(requests[0].url)].join(' '),'POST /api/prepare-zip?name=目录/a.jsonl','ZIP 准备使用 JSONL 标识');
    requests[0].resolve({ok:true,json:()=>Promise.resolve({ok:true,token:'ready-a'})});
    eq(await first,true,'准备就绪后成功交接原生下载');
    eq(downloads.join(','),'/api/zip?token=ready-a','两次触发只消费一次返回凭据');
    requests[1].resolve({ok:false,json:()=>Promise.resolve({ok:false,error:'归档校验失败'})});
    eq(await second,false,'服务端归档校验失败不下载');
    eq(notes.at(-1).includes('归档校验失败'),true,'准备的失败原因可见');
    const retry=actions.run('zip','b.jsonl',notify,prepare,download);
    await Promise.resolve();
    requests[2].resolve({ok:true,json:()=>Promise.resolve({ok:true,token:'ready-b'})});
    eq(await retry,true,'失败后允许重试新的归档');
    eq(downloads.join(','),'/api/zip?token=ready-a,/api/zip?token=ready-b','重试只下载成功的归档');
  })());
}

// Deterministic live receive/paint batching, with no DOM or real timers.
{
  const timers = new Map();
  let nextTimer = 0, renders = [];
  const buffer = window.PerfCharts.createLiveBuffer(batch => renders.push(batch), {
    limit: 3, delay: 500,
    schedule: (fn, delay) => { eq(delay, 500, '实时绘制独立500ms调度'); timers.set(++nextTimer, fn); return nextTimer; },
    cancel: id => timers.delete(id),
  });
  const point = (seq, t) => ({ _seq: seq, t_ms: t, fps: { fps: seq } });
  buffer.accept([point(1, 12.5), point(2, 262.5)]);
  buffer.accept([point(1, 12.5), point(2, 262.5), point(3, 513.5)]);
  eq(timers.size, 1, '连续消息共用一个绘制任务');
  eq(renders.length, 0, '接收不立即绘图');
  buffer.flush();
  eq(renders.length, 1, '批次只绘制一次');
  eq(renders[0].map(r => r.t_ms).join(','), '12.5,262.5,513.5', '完整保留时间点与顺序');
  eq(buffer.stats().duplicates, 2, '初始化快照与SSE重放去重');
  buffer.accept([point(4, 763.5), point(5, 1013.5)]);
  buffer.flush();
  eq(buffer.snapshot().map(r => r._seq).join(','), '3,4,5', '实时窗口有界');
  eq(buffer.stats().trimmed, 2, '窗口淘汰可计数');
  buffer.accept([point(5, 1013.5)]);
  eq(timers.size, 0, '未变化的轮询不触发绘制');
  buffer.accept([point(6, 1263.5)]);
  buffer.clear();
  eq(timers.size, 0, '目标切换取消待绘制任务');
  buffer.accept([point(6, 1263.5)]);
  eq(buffer.snapshot().length, 0, '切换后拒收旧序号重放');
  buffer.accept([point(7, 1513.5), null, { _seq: 8, t_ms: NaN }]);
  buffer.flush();
  eq(buffer.snapshot().length, 1, '无效时间数据不进入窗口');
  const copy = buffer.snapshot(); copy.pop();
  eq(buffer.snapshot().length, 1, '快照数组不暴露内部缓冲');
  buffer.flush();
  eq(renders.length, 3, '空闲flush不重复绘制');
}

{
  const series = window.PerfCharts.sampleCpuSeries;
  const a = { t_ms: 250.25, cpu_proc_pct: 80, target_generation: 1, backend: 'probe', pid: 3 };
  const b = { ...a, t_ms: 500.5, cpu_proc_pct: null };
  eq(series([a], 'cpu_proc_pct')[0][0], 0.25025, '诊断保留真实亚秒时间');
  eq(series([a], 'cpu_proc_pct')[0][1], 80, '诊断保持单核进程CPU口径');
  eq(series([a, b], 'cpu_proc_pct')[1][1], null, '诊断缺数断线');
  for (const change of [{ target_generation: 2 }, { backend: 'query' }, { pid: 4 }, { t_ms: 7000 }, { t_ms: 100 }]) {
    eq(series([a, { ...b, ...change }], 'cpu_proc_pct').length, 3, '切换/间隔/回退断线');
  }
  eq(series([{ ...a, t_ms: null }], 'cpu_proc_pct')[0][1], null, '无时间基准不伪造时间');
  eq(a.t_ms, 250.25, '诊断不修改输入');
}

// Default real-time ring preserves about five minutes at two reports/second.
{
  const buffer = window.PerfCharts.createLiveBuffer(() => {}, {
    delay: 0, schedule: () => 1, cancel: () => {},
  });
  buffer.accept(Array.from({ length: 601 }, (_, i) => ({ _seq: i, t_ms: i * 500 })));
  eq(buffer.snapshot().length, 600, '2Hz默认窗口保留600点');
  eq(buffer.snapshot()[0].t_ms, 500, '默认窗口只淘汰最旧点');
  eq(buffer.snapshot()[599].t_ms, 300000, '默认窗口保留最新点');
}

{
  for (const legacy of [false, true]) {
    const row = { t_ms: 500 };
    for (const key of ['fps', 'cpu', 'mem', 'net', 'therm'])
      row[key] = legacy ? { error: 'experiment_' + key + '_disabled' } : { status: 'paused' };
    const comp = window.PerfCharts.computeCompleteness([row]);
    eq(Object.values(comp.metrics).every(m => m.reasons.paused === 1), true,
       '新旧暂停状态在所有完整度指标单独注明');
    eq(window.PerfCharts._reasonText('paused').includes('主动暂停采集'), true,
       'FPS统计栏区分主动暂停');
  }
  const comp = window.PerfCharts.computeCompleteness([{ t_ms: 500,
    fps: { status: 'paused', error: 'read_fail' } }]);
  eq(comp.metrics.fps.reasons.read_fail, 1, '暂停状态不掩盖真实错误码');
}

// Batch summaries use every raw numeric point, keep zeros/suspect flags, and reject mixed semantics.
{
  function raw(value,unit='kB',quality='ok') { return {metrics:{pss:{value,unit,scope:'process',source:'fixture',semantic_status:'unverified',quality:{status:quality}}}}; }
  const stats=window.PerfPlatformSummary.statistics([raw(0),raw(10,'kB','suspect'),raw(null),raw(20)])[0];
  eq(stats.numeric,3,'原始统计包含零值');
  eq(stats.zero,1,'零值单独计数');
  eq(stats.missing,1,'缺失不填零');
  eq(stats.suspect,1,'可疑值显式计数');
  eq(stats.mean,10,'可疑值保留在明确标注的原始均值');
  eq(window.PerfPlatformSummary.statistics([raw(1),raw(2,'bytes')])[0].comparable,false,'单位变化禁止混合统计展示');
  eq(stats.unverified,4,'语义未验证不被统计过程认证');
}

// Platform categories are separate from vendor OS branding.
{
  const html = fs.readFileSync(path.join(__dirname, '..', '..', 'web', 'report.html'), 'utf8');
  const filter = html.match(/<select id="filter-platform"[\s\S]*?<\/select>/)[0];
  const values = Array.from(filter.matchAll(/<option value="([^"]*)"/g), m => m[1]);
  eq(values.join(','), ',android,ios,harmonyos', '历史筛选只有全部与三种平台');
  const report = fs.readFileSync(path.join(__dirname, '..', '..', 'web', 'assets', 'history', 'report.js'), 'utf8');
  eq(report.includes("window.PerfSelect.mount(document.getElementById('filter-platform')"), true, '历史筛选复用共享动效控件');
  eq(report.includes('未知系统'), false, '元数据缺失不作为第四种系统展示');
}

// Live status uses arrival order for eviction and source time for presentation.
{
  const html = fs.readFileSync(path.join(__dirname, '../../web/index.html'), 'utf8');
  const merge = new Function(html.slice(html.indexOf('  function mergeLiveSeries('),
    html.indexOf('  function refreshStatus()')) + ';return mergeLiveSeries;')();
  const clocks = {frames:{}, network:{}};
  const state = (cursor, base, rows) => ({platform:'ios', run_id:'a', report_name:'a', platform_display_limit:3,
    platform_source_clocks:clocks, platform_series_cursor:cursor, platform_series_base:base,
    platform_series_arrivals:rows.map(([time,v])=>({time, values:{fps:v}}))});
  const initial = state('a.2', null, [[20,60],[10,null]]);
  eq(merge({},initial),true,'首屏恢复到达顺序窗口');
  const next = state('a.4','a.2',[[10,0],[5,90]]);
  eq(merge(initial,next),true,'同一基线追加');
  eq(JSON.stringify(next.platform_series.map(p=>[p.time,p.values.fps])),
    JSON.stringify([[5,90],[10,null],[10,0]]),'按到达顺序淘汰并稳定排列乱序与同时间样本');
  const idle = state('a.4','a.4',[]);
  merge(next,idle);
  eq(idle.platform_series===next.platform_series,true,'仅更新控制信息时复用绘图窗口');
  eq(merge(initial,state('a.5','a.4',[[1,7]])),false,'游标过期不可误追加');
  const swapped = state('a.5','a.2',[[1,7]]); swapped.run_id='b';
  eq(merge(initial,swapped),false,'同名但不同会话拒绝混合');
  const harmony = state('h.2',null,[[20,60],[10,30]]);
  harmony.platform_source_clocks = {};
  merge({},harmony);
  eq(harmony.platform_series[0].time,20,'单流鸿蒙保持原有批次顺序');
}

// Preparation controls: protect connection routing and manual process selection.
{
  const source = fs.readFileSync(path.join(__dirname, '..', '..', 'web', 'index.html'), 'utf8');
  eq(/<script\s+src=["'][^"']*echarts/.test(source), false, '进入准备页不阻塞于绘图库');
  const loader = source.slice(source.indexOf('  var chartScript ='), source.indexOf('  function renderPlatformLive('));
  const scripts = [], painted = [], clock = {now:() => elapsed};
  let elapsed = 0;
  const browser = {}, panel = {hidden:false};
  const fakeDocument = {head:{appendChild(s){scripts.push(s);}}, createElement(){return {remove(){}};},
    getElementById(){return {dataset:{chartsSrc:'/assets/echarts.js'}};}};
  const fixture = new Function('document','window','Date','wzEl','render','renderPlatformLive',
    'var androidPlotsVisible=false, latestStatus={};' + loader +
    'return {load:ensureChartLibrary,select:(android,s)=>{androidPlotsVisible=android;latestStatus=s;}};')(
      fakeDocument,browser,clock,()=>panel,()=>painted.push('android'),s=>painted.push(s.run));
  fixture.load(); fixture.load();
  eq(scripts.length,1,'预热与首个样本共用同一次图表加载');
  scripts[0].onerror(); fixture.load();
  eq(scripts.length,1,'加载失败时限制重试频率');
  elapsed=3000; fixture.load();
  eq(scripts.length,2,'图表库临时不可用后可恢复');
  fixture.select(false,{run:'A'});fixture.select(false,{run:'B'});
  browser.echarts={};scripts[1].onload();fixture.load();
  eq(painted.join(','),'B','图表就绪读取当前报告，不绘制过期批次');
  eq(scripts.length,2,'加载成功后复用同一版本');
  const selectDeviceApps=source.slice(source.indexOf('  function loadSelectedDeviceApps('),source.indexOf('  function updatePreparation('));
  const ordinary=new Function('rebuildSelect','loadApps','loadTarget',
    'var appDeviceKey="old",appListOld="old",appList=[1],currentTarget="old";'+selectDeviceApps+
    'loadSelectedDeviceApps("new");return [appDeviceKey,appList.length,appListOld,currentTarget];');
  const forces=[];
  eq(JSON.stringify(ordinary(()=>{},force=>forces.push(force),()=>{})),JSON.stringify(['new',0,null,null]),'换机先清空旧设备的应用列表和目标');
  eq(JSON.stringify(forces),'[false]','目标页普通进入读取所选设备目录缓存');
  eq(/getElementById\('tb-refresh'\)\.onclick = function \(\) \{ loadApps\(true\)/.test(source), true,'手动刷新仍强制读取设备');
  const selectionFunction = source.slice(source.indexOf('  function canSelectTarget('), source.indexOf('\n', source.indexOf('  function canSelectTarget(')));
  const allowSelection = new Function('targetCapabilities','phase','targetPending','startPending', selectionFunction + '; return canSelectTarget(phase);');
  eq(allowSelection(null,'waiting',false,false),false,'缺失目标能力禁止选择');
  eq(allowSelection({hot_switch:false},'waiting',false,false),true,'等待阶段允许选择应用');
  eq(allowSelection({hot_switch:false},'running',false,false),false,'未声明热切换则运行中禁止选择');
  eq(allowSelection({hot_switch:true},'running',false,false),true,'热切换声明允许运行中选择');

  function element(tag = 'div') {
    return { tagName: tag.toUpperCase(), children: [], hidden: false, disabled: false,
      attributes: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {} },
      contains() { return false; }, replaceChildren(...children) { this.children = children; },
      appendChild(child) { this.children.push(child); },
      removeChild(child) { this.children.splice(this.children.indexOf(child), 1); },
      querySelector(query) { return query==='option[value="process"]' ? this.children.find(c=>c.value==='process')||null : null; },
      setAttribute(key, value) { this.attributes[key] = value; },
      get firstChild() { return this.children[0]; } };
  }
  function dom() {
    const nodes = {};
    return { nodes, getElementById(id) { return nodes[id] ||= element(); }, createElement: element };
  }
  const sceneCode = source.slice(source.indexOf('  function sceneConfig('), source.indexOf("  wzEl('wz-scene-select').onchange"));
  const wizardCode = source.slice(source.indexOf('  function candidateIdentity('), source.indexOf('  function loadCandidates('));
  const render = new Function('document', 'selected', 'data', 'platform', `
    var currentPlatform = platform || 'android';
    var wzSel = selected, wzData, currentTarget = null, workspacePhase = 'waiting';
    var startPending = false, targetPending = false, candidatePending = false;
    var targetCapabilities = null, selectedCaptureScene = 'application';
    function canSelectTarget() { return true; }
    ${sceneCode}
    function wzEl(id) { return document.getElementById(id); }
    ${wizardCode}
    renderWizard(data);
    return wzSel;
  `);
  const sceneUI = new Function('document','kind','scene','phase','data', `
    var currentTarget = {package:'host.app',process_pattern:''}, selectedCaptureScene = scene, workspacePhase = phase;
    var targetPending = false, wzData = data;
    var targetCapabilities = {application_scenes:[{package:'host.app',label:'微信',process_pattern:'',kind:kind}]};
    function wzEl(id) { return document.getElementById(id); }
    function canSelectTarget(p) { return p === 'waiting'; }
    ${sceneCode}
    syncSceneSelector();
  `);
  const hostUI = dom(); sceneUI(hostUI,'host_scene','mini_program','waiting');
  eq(hostUI.nodes['wz-hosted'].hidden, false, '宿主场景只在明确选择小程序时显示备注');
  const ordinaryUI = dom(); sceneUI(ordinaryUI,'host_scene','application','waiting');
  eq(ordinaryUI.nodes['wz-hosted'].hidden, true, '应用本体不隐式开启小程序绑定');
  const iosUI = dom(); sceneUI(iosUI,'host_observation','mini_program','waiting');
  eq(iosUI.nodes['wz-hosted'].hidden, true, '仅宿主观测后端不暴露未实现的场景绑定');
  eq(iosUI.nodes['wz-scene-note'].textContent.includes('独立归属未确认'), true, '宿主观测明确归属边界');
  const runningUI = dom(); sceneUI(runningUI,'host_scene','mini_program','running');
  eq(runningUI.nodes['wz-scene-select'].disabled, true, '采集中禁止切换宿主场景');
  const processUI=dom();sceneUI(processUI,'process_candidates','mini_program','waiting',{capture_rounds:5});
  eq(processUI.nodes['wz-hosted'].hidden,false,'有限手选进程采集可填写小游戏备注');
  const iosDirect=dom();render(iosDirect,null,{ok:true,direct:true,target:'com.tencent.xin'},'ios');
  eq(iosDirect.nodes['wz-title'].textContent,'','iOS选择应用后不重复要求确认目标');
  eq(iosDirect.nodes['wz-list'].children.length,0,'iOS正式准备页没有候选和技术说明块');
  const presented = dom();
  render(presented, null, {ok:true,candidates:[{pid:7}],presentation:{title:'Backend target',candidates:{'7':{label:'Worker A',detail:'backend detail'}}}});
  eq(presented.nodes['wz-title'].textContent, 'Backend target', '候选标题来自后端');
  eq(presented.nodes['wz-list'].children[0].children[1].textContent, 'Worker A', '候选名称不由页面按Android规则生成');
  const opaqueDom = dom();
  eq(render(opaqueDom, null, {ok:true,candidates:[{selection_id:'worker:A',recommended:true,name:'A'}]}), 'worker:A', '不透明标识可被推荐选中');
  const autoDom=dom();
  const autoSelected=render(autoDom,null,{ok:true,candidates:[{pid:22,selection_id:'auto:22',recommended:true,detail:'CPU活动度参考',metrics:{cpu_process_pct:{value:0,unit:'%'},mem_pss_kb:{value:1024,unit:'kB'}}}]});
  eq(autoSelected,'auto:22','自动探测后直接选中推荐候选');
  eq(autoDom.nodes['wz-list'].children[0].children.length,4,'候选只有选择名称推荐和指标，不再要求逐个点击读取');
  eq(autoDom.nodes['wz-list'].children[0].children[3].textContent.includes('CPU 0 %'),true,'自动候选直接展示零值观测');
  eq(render(dom(), 'worker:B', {ok:true,candidates:[{selection_id:'worker:A'},{selection_id:'worker:B'}]}), 'worker:B', '不透明标识保留手选');
  const candidates = [{pid:101, recommended:true}, {pid:202}];
  let d = dom();
  eq(render(d, 202, {ok:true,candidates}), 202, '重新探测保留有效手选进程');
  eq(d.nodes['wz-list'].children[1].children[0].checked, true, '手选进程的单选框保持勾选');
  d = dom();
  eq(render(d, null, {ok:true,candidates}), 101, '首次探测仍选择推荐进程');
  d = dom(); render(d, null, {ok:true,candidates:[]});
  eq(d.nodes['wz-start'].disabled, true, '没有进程时不能开始');
  d = dom(); render(d, null, {ok:false,error:'设备已离线'});
  eq(d.nodes['wz-start'].disabled, true, '探测失败时不能开始');

  const connectionCode = source.slice(source.indexOf('  function selectedPreparationDevice('), source.indexOf("  wzEl('cp-mode-usb').onclick"));
  const instruction = new Function(connectionCode.slice(0,connectionCode.indexOf('  function updatePreparationGuide('))+';return preparationInstruction;')();
  const locked = {state:'unauthorized'};
  eq(instruction('android','USB',[locked]),'请解锁手机并允许 USB 调试。','发现未授权设备时直接提示授权');
  eq(instruction('harmonyos','HDC',[locked]),'请解锁设备并允许 HDC 调试。','鸿蒙提示对应权限');
  eq(instruction('android','USB',[locked,{state:'device'}]),'USB','多机并存保留可用连接选择');
  eq(instruction('ios','信任和开发者模式',[locked]),'信任和开发者模式','iOS 连接先决条件保留');
  const connect = new Function('document', 'device', 'mode', 'pending', 'platform', 'caps', `
    var currentPlatform = platform || 'android';
    var preparationCapabilities = caps === undefined ? {connection_modes: currentPlatform === 'harmonyos' ? ['usb','wifi','wifi_setup','wifi_endpoint'] : currentPlatform === 'ios' ? ['usb','wifi','wifi_setup'] : ['usb','wifi_setup']} : caps;
    var preparationPrompt = currentPlatform === 'harmonyos' ? '允许HDC调试' : '允许USB调试';
    var preparationDevices = device ? [device] : [], connectionMode = mode;
    var preparationAvailable = true, preparationBusy = false, preparePending = pending;
    function wzEl(id) { return document.getElementById(id); }
    function selectedPreparationGroup() { return null; }
    function syncSelects() {}
    ${connectionCode}
    renderConnectionChoices();
  `);
  function connection(transport, mode, pending = false, platform = 'android', caps = undefined) {
    const d = dom(); d.getElementById('cp-device').value = 'A';
    connect(d, transport ? {serial:'A',transport,state:'device'} : null, mode, pending, platform, caps);
    return d.nodes;
  }
  for (const [model, os_version, mode, blocked, hint] of [
    ['iPhone', '17.3.1', 'usb', false, 'USB'],
    ['iPhone', '17.4', 'usb', false, 'USB'],
    ['iPhone', '26.6.1', 'usb', false, 'USB'],
    ['iPhone', '27.0', 'usb', false, 'USB'],
    ['iPhone', '27.0', 'wifi', false, 'USB'],
    ['iPhone', '28.0', 'usb', true, '尚未支持'],
    ['iPhone', '15.7', 'usb', false, 'USB'],
    ['iPhone', '15.7', 'wifi', true, '不支持'],
    ['iPad', '15.7', 'usb', false, 'USB'],
    ['iPad', '15.7', 'wifi', true, '不支持'],
    ['iPad', '16.7.1', 'usb', false, 'USB'],
    ['iPad', '17.4', 'usb', false, 'USB'],
    ['iPad', '27.0', 'usb', false, 'USB'],
    ['iPad', '14.8', 'usb', true, '尚未支持'],
  ]) {
    const deviceDom = dom();
    deviceDom.getElementById('cp-device').value = 'A';
    connect(deviceDom, {serial:'A', transport:'usb', state:'device', model, os_version}, mode, false, 'ios');
    const action = deviceDom.nodes[mode === 'usb' ? 'cp-usb' : 'cp-wifi'];
    eq([action.disabled, deviceDom.nodes['cp-guide'].textContent.includes(hint)].join(), [blocked, true].join(),
      model + ' ' + os_version + ' ' + mode + ' 采集入口与提示一致');
  }
  const iosPlan = new Function(connectionCode.slice(connectionCode.indexOf('  function iosConnectionPlan('),
    connectionCode.indexOf('  function renderConnectionChoices(')) + ';return iosConnectionPlan;')();
  for (const [model, os_version, needsSetup] of [
    ['iPhone', '15.7', true], ['iPhone', '16.3', true], ['iPhone', '17.3.1', true],
    ['iPhone', '17.4', false], ['iPhone', '18.5', false], ['iPhone', '26.6.1', false],
    ['iPhone', '27.0', true], ['iPad11,3', '15.7', true], ['iPad11,3', '26.1', true]
  ]) eq(iosPlan({model, os_version}).prepareUsb, needsSetup, model + ' ' + os_version + ' 仅为需要准备的 USB 设备触发原生桥');
  let nodes = connection('usb','usb');
  eq(nodes['cp-usb'].disabled, false, 'USB可直接继续');
  eq(nodes['cp-wifi'].hidden, true, 'USB未选择无线时隐藏准备动作');
  nodes = connection('usb','wifi');
  eq(nodes['cp-wifi'].hidden, false, 'USB选择无线后提供准备动作');
  eq(nodes['cp-usb'].hidden, true, '无线准备不会误走USB继续按钮');
  nodes = connection('wifi','wifi');
  eq(nodes['cp-wifi'].hidden, true, '已有无线连接不再显示转无线');
  eq(nodes['cp-usb'].disabled, false, '已有无线可直接继续');
  nodes = connection('unknown','unknown');
  eq(nodes['cp-usb'].disabled, false, '未知ADB连接仍可继续');
  eq(nodes['cp-mode-wifi'].disabled, true, '未知连接不能执行USB引导无线');
  eq(connection('usb','wifi',true)['cp-wifi'].disabled, true, '无线准备中禁止重复提交');
  eq(connection(null,'')['cp-usb'].disabled, true, '无设备时禁止继续');
  eq(connection('usb','usb',false,'android',null)['cp-usb'].disabled, true, '缺少声明时禁止继续');
  eq(connection('usb','usb',false,'android',{connection_modes:['usb']})['cp-mode-wifi'].disabled, true, 'USB-only禁止无线配置');
  eq(connection('unknown','unknown',false,'android',{connection_modes:['existing']})['cp-connection-modes'].hidden, false, '已有连接也保留统一连接卡片');

  nodes = connection('unknown', 'wifi', false, 'harmonyos');
  eq(nodes['cp-usb'].disabled, false, 'HDC已有连接允许继续');
  eq(nodes['cp-mode-wifi'].disabled, true, 'Harmony不提供ADB无线准备');
  eq(nodes['cp-wifi'].hidden, true, 'Harmony隐藏无线准备动作');
  eq(nodes['cp-guide'].textContent.includes('当前已授权连接'), true, 'Harmony继续复用已有连接');
  eq(nodes['cp-device-hint'].hidden, true, 'Harmony不显示ADB提示');

  eq(nodes['cp-connection-modes'].hidden, false, 'Harmony保留统一USB和Wi-Fi卡片');
  eq(nodes['cp-guide'].textContent.includes('A'), false, '已有连接提示不显示设备标识');
  eq(connection('usb','usb')['cp-connection-modes'].hidden, false, '切回Android恢复连接方式选择');
  eq(connection(null,'',false,'harmonyos')['cp-usb'].disabled, true, 'Harmony无在线设备不能继续');
  eq(nodes['cp-mode-usb'].disabled, true, '未知HDC连接不冒充USB');
  eq(connection('usb','usb',false,'harmonyos')['cp-mode-usb'].disabled, false, 'HDC明确USB时可选有线卡片');
  eq(connection('usb','usb',false,'harmonyos')['cp-wifi-state'].textContent, '需准备连接', '鸿蒙有线设备可显式准备无线');
  eq(connection('usb','wifi',false,'harmonyos')['cp-wifi'].hidden, false, '鸿蒙 USB 可直接准备 Wi-Fi');
  eq(connection('usb','wifi',false,'ios')['cp-wifi-state'].textContent, '需准备连接', 'iOS USB 显示无线准备状态');
  eq(connection('usb','usb',false,'ios',{connection_modes:['usb']})['cp-connection-modes'].hidden, false, 'iOS同样保留两张连接卡片');

  eq(connection('wifi','wifi',false,'harmonyos')['cp-mode-wifi'].disabled,false,'鸿蒙已连通的无线可选');
  const appRefresh = new Function(source.slice(source.indexOf('  function refreshedAppList('),source.indexOf('  function loadApps('))+';return refreshedAppList')();
  const catalog = [{pkg:'game'}, {pkg:'chat'}];
  eq(appRefresh(catalog,{ok:false,apps:[]}),catalog,'查询失败保留当前设备目录');
  eq(appRefresh(catalog,{ok:true,listing_scope:'running_only',apps:[{pkg:'game'}]}).length,2,'运行快照不删除其他应用');
  eq(appRefresh(catalog,{ok:true,apps:[]}).length,0,'完整空目录可删除卸载项');
  const groupCode = source.slice(source.indexOf('  function groupPreparationDevices('),source.indexOf('  function selectedPreparationGroup('));
  const group = new Function('devices', `${groupCode}; return groupPreparationDevices(devices);`);
  const usb = {serial:'USB-A',transport:'usb',state:'device',model:'same',identity:'physical-A'};
  const wifi = {serial:'192.168.1.2:5555',transport:'wifi',state:'device',model:'same',identity:'physical-A'};
  eq(group([usb,wifi]).length,1,'确认同身份的有线无线合并为一个设备');
  eq(group([usb,{...wifi,identity:'physical-B'}]).length,2,'同型号不同身份不合并');
  eq(group([{...usb,identity:''},{...wifi,identity:''}]).length,2,'没有身份依据时不猜测合并');
  eq(group([usb,{...usb,serial:'USB-B'}]).length,2,'重复USB身份歧义时保持独立');
  eq(group([usb,{...wifi,identity:'physical-B'}]).map(g=>g.label).join('/'),'same（设备 1）/same（设备 2）','同型号只用本次设备编号区分');
  eq(group([{...usb,model:usb.serial}])[0].label,'型号未获取','型号字段误带序列号时仍隐藏');
  const modelCode = source.slice(source.indexOf('  function displayModel('),source.indexOf('  function groupPreparationDevices('));
  const stepTwo = new Function('status','prep', modelCode + groupCode + ';return displayModel(status,prep);');
  const prep = {platform:'android', devices:[{...usb,model:'Mi 10'},{...wifi,identity:'other',model:'Other'}],
    prepared_connection:{selected_serial:usb.serial,device:'new-wifi-endpoint'}};
  eq(stepTwo({platform:'android',device:'new-wifi-endpoint'},prep),'Mi 10','无线准备完成后沿用所选真机的名称');
  eq(stepTwo({platform:'android',device:'different'},prep),'型号未获取','连接已更换时不串用旧手机名称');
  const selectGroupCode = source.slice(source.indexOf('  function selectedPreparationGroup('),source.indexOf('  var workspaceSizeAnimation'));
  const selectDeviceCode = source.slice(source.indexOf('  function selectedPreparationDevice('),source.indexOf('  function renderConnectionChoices('));
  const route = new Function('groups','mode', `
    var preparationGroups=groups, preparationDevices=[], connectionMode=mode;
    function wzEl() { return {value:groups[0].key}; }
    ${selectGroupCode}
    ${selectDeviceCode}
    return selectedPreparationDevice().serial;
  `);
  eq(route(group([usb,wifi]),'usb'),'USB-A','合并设备选择有线时仍路由到USB序列号');
  eq(route(group([usb,wifi]),'wifi'),'192.168.1.2:5555','合并设备选择无线时路由到无线地址');

  eq(group([usb,{...wifi,state:'Offline',identity:''}]).length,1,'过期的离线端点不再额外列为手机');
  eq(group([{...usb,state:'Offline',model:null},{...wifi,state:'Offline',model:null}]).length,0,'仅离线端点时不生成编号设备');
  const appleUsb = {...usb, platform:'ios', model:'iPhone', identity:'udid-A'};
  const appleWifi = {...wifi, platform:'ios', model:'iPhone', identity:'udid-A'};
  eq(group([appleUsb,appleWifi]).length,1,'同一iPhone通过两种通道发现，只显示一部');
  eq(group([appleUsb,{...appleWifi,identity:'udid-B'}]).length,2,'两部同型号iPhone保持独立');
  eq(route(group([appleUsb,appleWifi]),'wifi'),appleWifi.serial,'iOS双通道契约按选择传递无线端点');

  // 首次准备由桌面确认和工作台扫描共同决定。执行实际快照处理和安装分流，只替换原生与 HTTP 边界。
  const bootPreparation = new Function('document','window','currentPlatform','fetch', `
    var workspacePhase='prepare', setupBusy=false, setupError='', usbDeviceSetup=false;
    function wzEl(id) { return document.getElementById(id); }
    function syncSelects() {}
    function refreshStatus() {}
    function loadApps() {}
    function canSelectTarget() { return false; }
    ${source.slice(source.indexOf('  var prepareSnapshot ='),source.indexOf('  function sceneConfig('))}
    ${source.slice(source.indexOf('  var preparationPrompt ='),source.indexOf('  var usbDeviceSetup ='))}
    ${source.slice(source.indexOf('  function updatePreparation('),source.indexOf("  document.getElementById('cp-device').onchange"))}
    return () => updatePreparation({phase:'prepare',workspace:true,platform:currentPlatform});
  `);
  actionChecks.push((async () => {
    const settle = () => new Promise(resolve=>setTimeout(resolve,0));
    function open(platform='android') {
      const doc = Object.assign(dom(),{body:element(),querySelector:()=>element()});
      const events = {}, installs = [], view = {
        matchMedia:()=>({matches:true}),addEventListener:(name,fn)=>{events[name]=fn;}
      };
      let snapshot, reads=0;
      const update = bootPreparation(doc,view,platform,async url=>{
        if (url!=='/api/preparation') return {json:()=>({ok:true})};
        if (!snapshot) throw new Error('扫描失败');
        return {json:()=>snapshot};
      });
      const missing = platform==='ios'?'prepare_ios_usb':'prepare_' + platform;
      return {installs,events,reads:()=>reads,
        async ready(intent) {
          view.pywebview = {api:{
            take_initial_setup(){reads++;return intent;},
            prepare_ios_usb(){installs.push('ios');return {ok:true};},
            prepare_device_tool(os,local){installs.push(local?'local':os);return {ok:true};}
          }};
          await events.pywebviewready();
          await settle();
        },
        scan(patch={}) {
          snapshot = patch && {platform,available:true,preparation_action:missing,...patch};
          update();
          return settle();
        },
        switchPlatform() {
          const select = doc.getElementById('cp-platform');
          select.value = 'ios'; select.onchange();
          return settle();
        }
      };
    }
    for (const platform of ['android','ios','harmonyos']) {
      const page = open(platform);
      await page.ready(platform);
      await page.scan({discovery_pending:true});
      eq(page.installs.length,0,platform+' 等待有效扫描结果');
      await page.scan();
      await page.events.pywebviewready();
      await page.scan();
      eq(page.reads(),1,platform+' 桌面确认只领取一次');
      eq(page.installs.join(),platform,platform+' 确认先到只准备一次所选环境');
    }
    const late = open('ios');
    await late.scan();
    await late.ready('ios');
    eq(late.installs.join(),'ios','扫描先到后收到确认，立即准备对应环境');
    await late.scan();
    eq(late.installs.length,1,'桌面确认迟到后重复扫描不重复准备');
    const recovered = open('android');
    await recovered.scan({preparation_action:''});
    await recovered.scan();
    await recovered.ready('android');
    eq(recovered.installs.length,0,'第一次扫描有环境，后续缺少工具不能复用迟到的一键确认');
    for (const [label,intent,first] of [
      ['默认打开',''], ['确认与平台不符','ios'],
      ['已有环境','android',p=>p.scan({preparation_action:''})],
      ['其他平台的准备动作','android',p=>p.scan({preparation_action:'prepare_ios_usb'})],
      ['扫描失败','android',p=>p.scan(null)],
      ['切换平台','android',p=>p.switchPlatform()],
      ['离开页面','android',p=>p.events.pagehide()]
    ]) {
      for (const lateBridge of [false,true]) {
        const page = open();
        if (!lateBridge) await page.ready(intent);
        if (first) await first(page);
        if (lateBridge) {
          if (!first) await page.scan();
          await page.ready(intent);
        }
        await page.scan();
        eq(page.installs.length,0,label + (lateBridge?'（桌面确认晚到）':'') + ' 后不自动安装');
      }
    }
  })());

  // 运行准备页本身的帮助和进度轮询。手动推进时钟，控制原生请求返回次序。
  actionChecks.push((async () => {
    const page = dom(), el = id => page.getElementById('cp-' + id), timers = new Set();
    const progressCode = source.slice(source.indexOf('  var setupLabels ='), source.indexOf('  async function prepareSelectedRuntime('));
    let now = 0, reply;
    const ui = new Function('document','window','performance','setInterval','clearInterval', `
      var workspacePhase = 'prepare', currentPlatform, preparationDevices, preparationGroups = [];
      var setupBusy = false, preparePending = false, connectionError = '';
      function wzEl(id) { return document.getElementById(id); }
      ${selectGroupCode}
      ${selectDeviceCode}
      ${progressCode}
      return { start:withPreparationProgress, scan(platform, devices, error) {
        currentPlatform = platform;
        connectionHelpContext = {platform,normalDiscovery:!error};
        preparationDevices = devices;
        wzEl('cp-device').value = devices.find(d=>d.state==='device')?.serial || '';
        wzEl('cp-message').textContent = connectionError = error;
        updateConnectionHelp();
      }};
    `)(page, {addEventListener(){},matchMedia:()=>({matches:true})}, {now:()=>now},
      fn=>{timers.add(fn);return fn;}, fn=>timers.delete(fn));
    const help = (platform, devices, error='') => {
      ui.scan(platform, devices, error);
      return el('connection-help').hidden ? '' : el('help-title').textContent;
    };
    for (const [platform, hint] of [['android','授权'],['harmonyos','调试'],['ios','信任']]) {
      eq(help(platform,[locked]).includes(hint),true,platform+' 未授权时显示对应帮助');
      el('connection-help').open = true;
      eq(help(platform,[locked,usb]),'',platform+' 已有可用设备时不被其他未授权设备干扰');
      eq(el('connection-help').open,false,platform+' 授权成功后收起帮助');
    }
    const developerHelp = (model,os_version) => help('ios',[{...appleUsb,model,os_version}],'请开启开发者模式');
    eq(developerHelp('iPad11,3','16.7').includes('开发者模式'),true,'iPadOS 16 明确要求开发者模式时提供步骤');
    for (const model of ['iPhone','iPad11,3'])
      eq(developerHelp(model,'15.7'),'',model+' 15.x 不引导开启不存在的开发者模式');
    eq(help('android',[],'无法连接设备服务'),'','连接服务异常时不重复引导手机调试');
    eq(help('android',[]).includes('USB'),true,'正常扫描无设备时提供 USB 调试步骤');
    function begin(message) {
      let finish;
      const done = ui.start({preparation_progress:()=>reply},'android','tool',message,
        ()=>new Promise(resolve=>{finish=resolve;}));
      return () => {finish();return done;};
    }
    function poll(data) { now += 1000; reply = data; return timers.values().next().value(); }
    const endFirst = begin('首次准备');
    eq(el('connection-help').hidden,true,'准备环境时不同时展示设备调试步骤');
    const download = {platform:'android',operation:'tool',stage:'download',received:524288,total:2097152};
    await poll({...download,platform:'harmonyos'});
    eq(el('message').textContent,'首次准备','相同工具任务的跨平台进度无效');
    await poll(download);
    eq([el('download-progress').hidden,el('download-meter').value,el('download-meter').max].join(),
      'false,524288,2097152','下载条显示原生实际接收字节和总量');
    eq(el('download-amount').textContent,'0.5 / 2.0 MB','下载量按 1024 进位显示');
    await poll({...download,total:null});
    eq(el('download-progress').hidden && !el('elapsed').hidden,true,'失去总量后收起下载条，保留耗时');
    let deliver;
    const oldPoll = poll(new Promise(resolve=>{deliver=resolve;}));
    const endSecond = begin('再次准备');
    deliver(download);
    await oldPoll;
    await endFirst();
    eq(el('message').textContent,'再次准备','同平台同操作的旧进度不能覆盖新任务');
    eq(timers.size,1,'旧任务结束不取消新任务轮询');
    await poll({...download,received:0});
    eq(!el('download-progress').hidden && el('download-meter').value===0,true,'新任务保留起始零字节');
    await endSecond();
    eq(timers.size===0 && el('download-progress').hidden && el('elapsed').hidden,true,'任务结束停止轮询并清理进度');
  })());

  const candidateCode = source.slice(source.indexOf('  function loadCandidates('), source.indexOf('  function startCapture('));
  const asyncCandidates = new Function('document', `
    var candidateRequest = 0, candidatePending = false, workspacePhase = 'waiting', wzSel = null, wzData;
    var pending = [], rendered = [];
    function wzEl(id) { return document.getElementById(id); }
    function syncStartButton() {}
    function renderWizard(data) { rendered.push(data.target); }
    function fetch() { return new Promise(function(resolve) { pending.push(resolve); }); }
    ${candidateCode}
    return {load:loadCandidates, rendered:rendered,
      reply:function(i, data) { pending[i]({json:function() { return data; }}); },
      leave:function() { workspacePhase = 'running'; candidateRequest++; }};
  `);
  actionChecks.push((async () => {
    const harness = asyncCandidates(dom());
    harness.load(false); harness.load(true);
    harness.reply(1, {ok:true,target:'new',candidates:[]});
    await new Promise(resolve => setTimeout(resolve, 0));
    harness.reply(0, {ok:true,target:'old',candidates:[]});
    await new Promise(resolve => setTimeout(resolve, 0));
    eq(harness.rendered.join(','), 'new', '晚到的旧探测结果不覆盖新结果');
    harness.load(false); harness.leave();
    harness.reply(2, {ok:true,target:'after-start',candidates:[]});
    await new Promise(resolve => setTimeout(resolve, 0));
    eq(harness.rendered.join(','), 'new', '进入采集后不再应用准备期探测结果');
  })());
}

// 历史锁点检视器复用节点，换点后直接更新读数，保留图表色。
{
  const source = fs.readFileSync(path.join(__dirname, '../../web/assets/history/report.js'), 'utf8');
  const code = source.slice(source.indexOf('  function showInspection('), source.indexOf('  window.PerfCharts.presentHistoryPin'));
  function node() {
    return {children:[], style:{}, textContent:'', animations:0,
      append(...items){items.forEach(item=>{item.parent=this;this.children.push(item);});},
      remove(){this.parent.children.pop();},
      get firstElementChild(){return this.children[0];}, get firstChild(){return this.children[0];},
      get lastChild(){return this.children.at(-1);}, getAnimations(){return [];}, animate(frames,options){this.animations++;this.options=options;return {cancel(){}};}};
  }
  const inspector={inert:true}, inspection=node(), classes=new Map();
  const doc={createElement:node,body:{classList:{toggle:(key,val)=>classes.set(key,val)}}};
  const hook=new Function('window','document','inspector','inspection','var unlock;'+code+';return showInspection;')(
    {matchMedia:()=>({matches:false})},doc,inspector,inspection);
  const snap=(t,text)=>({t,groups:[{name:'网络',text,items:text.split(' · ').map((text,i)=>({text,color:i?'pink':'cyan'}))}]});
  hook(snap('1 秒','下行 0 · 上行 4'),()=>{});
  eq(inspector.inert,false,'锁点打开可交互面板');
  eq(classes.get('history-inspecting'),true,'锁点启动主区过渡');
  const row=inspection.children[1], values=row.lastChild.children;
  eq(values[0].textContent,'下行 0','保留真实零值');
  eq(values[0].style.color,'cyan','读数复用所属曲线的颜色');
  eq(values[1].animations,0,'首次打开无需再播放读数切换');
  hook(snap('2 秒','下行 0 · 上行 8'),()=>{});
  eq(inspection.children[1]===row,true,'换点复用同一行');
  eq(inspection.firstChild.options.pseudoElement,'::after','换点动效仅作用于时间旁的标记');
  eq(values[0].animations,0,'相同读数保持稳定');
  eq(values[1].animations,0,'变化读数直接显示，不播放底色动画');
  eq(values[1].textContent,'上行 8','连续换点显示最新读数');
  const reading=window.PerfCharts.pinItem('网络下行','0 KB/s','cyan','（沿用上一窗）');
  hook({t:'2.5 秒',groups:[{name:'网络',items:[reading]}]},()=>{});
  eq(values[0].children[0].textContent.trim(),'网络下行','锁点指标名与数值分栏');
  eq(values[0].style.color,'','锁点整行不跟随曲线着色');
  eq(values[0].children[1].textContent,'0 KB/s','真实零值带单位');
  eq(values[0].children[1].style.color,'cyan','仅锁点数值跟随曲线颜色');
  eq(values[0].children[2].textContent,'（沿用上一窗）','来源提示另列且不丢失');
  hook(null);
  eq(inspector.inert,true,'收起立即撤销面板交互');
  eq(classes.get('history-inspecting'),false,'解锁恢复主区宽度');
  hook({t:'3 秒',groups:[]},()=>{});
  eq(inspection.children.length,1,'不同报告重新锁定清理多余分组');
  eq(inspection.firstChild.textContent,'T = 3 秒','检视器显示新锁点时间');
}

// 自绘选择器保留设备字符定位及搜索输入框的原生光标操作。
{
  const source = APP_SOURCE;
  const begin = source.indexOf('    function keydown(e) {');
  const code = source.slice(begin,source.indexOf('    button.onkeydown = keydown;',begin));
  const make = new Function('searchMode', `
    var button={}, search={hidden:!searchMode}, open=false, active=0, shown=[], typedPrefix='', typedAt=0;
    var select={options:[{textContent:'Alpha'},{textContent:'Beta'},{textContent:'Bravo'},{textContent:'Blocked',disabled:true}],selectedIndex:0};
    function close(){open=false;} function show(){open=true;shown=select.options;}
    function mark(i){active=i;} function choose(o){select.selectedIndex=select.options.indexOf(o);}
    ${code}
    return {key:function(key,extra){var e=Object.assign({key:key,target:searchMode?search:button,preventDefault:function(){this.prevented=true;}},extra||{});keydown(e);return !!e.prevented;},
      selected:function(){return select.options[select.selectedIndex].textContent;},isOpen:function(){return open;}};
  `);
  const search = make(true);
  eq(search.key('Home'),false,'应用搜索Home保留原生光标操作');
  eq(search.key('End'),false,'应用搜索End保留原生光标操作');
  search.key('ArrowDown',{altKey:true});
  eq(search.isOpen(),true,'Alt下方向键展开选项');
  search.key('ArrowUp',{altKey:true});
  eq(search.isOpen(),false,'Alt上方向键收起选项');
  const device = make(false);
  device.key('b'); eq(device.selected(),'Beta','设备下拉支持字符定位');
  device.key('b'); eq(device.selected(),'Bravo','重复字符循环匹配设备');
  const prefix = make(false);
  prefix.key('b'); prefix.key('r'); eq(prefix.selected(),'Bravo','连续字符匹配设备前缀');
  prefix.key('a',{isComposing:true}); eq(prefix.selected(),'Bravo','输入法组合事件不误切设备');
  prefix.key('a',{ctrlKey:true}); eq(prefix.selected(),'Bravo','控制组合键不误切设备');
}

eq(window.PerfFormats.live({platform:'ios',capture_format:'perfcollect-platform-v1'}),'perfcollect-platform-v1','iOS复用批次展示');
eq(window.PerfFormats.live({platform:'android',capture_format:'perfcollect-platform-v1'}),'perfcollect-platform-v1','格式优先于平台名');
eq(window.PerfFormats.live({platform:'ios'}),null,'不将未声明格式的iOS套入Android');
eq(window.PerfFormats.live({capture_format:'future'}),null,'拒绝未知实时格式');
eq(window.PerfFormats.report({platform:'harmonyos',format:'perfcollect-platform-v1'}),'perfcollect-platform-v1','Harmony批次报告');
eq(window.PerfFormats.report({event:'meta',schema_version:3}),'android-samples-v3','旧Android报告兼容');
eq(window.PerfFormats.report({platform:'ios'}),null,'iOS缺少格式不按PSS解析');
eq(window.PerfFormats.report({format:'future'}),null,'未知报告不套用旧统计');

eq(window.PerfFormats.executionLabel('synthetic'),'模拟数据（非真机）','模拟数据显著标识');
eq(window.PerfFormats.executionLabel(undefined),'数据来源未声明','未知来源不称为真机');

const cardRows = window.PerfPlatformCards.data([{time:1000,values:{fps:60}},{time:2000,values:{fps:null}},{time:3000,values:{fps:30}},{time:10000,values:{fps:50}}], 'fps', 1000, 'ms');
eq(cardRows[0][0],0,'图卡固定源时间原点');
eq(cardRows[1][0],1,'图卡毫秒换秒');
eq(cardRows[1][1],null,'图卡缺数不补零');
eq(cardRows.length,5,'图卡大间隔插入断线');
eq(cardRows[3][1],null,'大间隔不连接');
eq(cardRows[4][1],50,'保留间隙后原始值');

eq(window.PerfProcessObservation.detail(null).includes('未取得'),true,'候选缺失观测不显示成零');
eq(window.PerfProcessObservation.detail({metrics:{cpu_process_pct:{value:0,unit:'%'},mem_pss_kb:{value:null,reason_code:'denied'}}}).includes('CPU 0 %'),true,'候选CPU零值保留');
eq(window.PerfProcessObservation.detail({metrics:{mem_pss_kb:{value:null,reason_code:'denied'}}}).includes('denied'),true,'候选缺数保留原因');
eq(window.PerfProcessObservation.state({platform_capture_route:'finite_stream_probe',running:true,platform_samples:2}).includes('2/5'),true,'五轮验证显示当前进度');
eq(window.PerfProcessObservation.state({platform_capture_route:'finite_stream_probe',platform_terminal_status:'complete',platform_samples:5}).includes('自动结束'),true,'五轮完成显示自动结束');
eq(window.PerfProcessObservation.state({platform_capture_route:'finite_stream_probe',platform_terminal_status:'cancelled',platform_samples:2}).includes('已取消'),true,'取消不显示成功');
eq(window.PerfProcessObservation.state({platform_capture_route:'finite_stream_probe',platform_failure_reason:'bad PID'}).includes('bad PID'),true,'失败显示真实原因');
eq(window.PerfProcessObservation.state({platform:'android'}),null,'不影响普通Android状态文案');
eq(window.PerfProcessObservation.state({platform_capture_route:'ios_continuous',running:true,platform_samples:20,platform_capture_window:{mode:'duration',duration_s:60,rounds:30000}}).includes('多指标连续采集中'),true,'持续多源不是应用三轮短测');
eq(window.PerfProcessObservation.state({platform_capture_route:'ios_continuous',platform_terminal_status:'complete',platform_samples:20,platform_capture_window:{mode:'duration',duration_s:60,rounds:30000}}).includes('已结束'),true,'多源自然结束明确显示');
eq(window.PerfProcessObservation.state({platform_capture_route:'ios_continuous',platform_terminal_status:'failed',platform_failure_reason:'停止未确认',platform_capture_window:{mode:'duration',duration_s:60,rounds:30000}}).includes('失败'),true,'多源失败不显示完成');
eq(window.PerfProcessObservation.state({platform_capture_route:'ios_stream',platform_capture_window:{rounds:3,timeout_s:15},running:true,platform_samples:1}).includes('1/3'),true,'iOS持续模式显示逐点进度');
eq(window.PerfProcessObservation.state({platform_capture_route:'ordinary_app_window',platform_capture_window:{rounds:30,timeout_s:45},running:true,platform_samples:2}).includes('2/30'),true,'普通应用窗口按三十点显示实时进度');
eq(window.PerfProcessObservation.state({platform_capture_route:'ordinary_app_window',platform_capture_window:{rounds:30,timeout_s:45},platform_terminal_status:'complete',platform_samples:30}).includes('自动结束'),true,'普通应用完成明确显示自动结束');

// Exercise the actual generic card adapter through the same renderer used by Android.
{
  const oldDocument=globalThis.document, oldEcharts=globalThis.echarts, charts=[], nodes=[];
  const api=window.PerfCharts;
  const original={makeChart:api.makeChart,initSortable:api.initSortable,enableLink:api.enableLink};
  function element(tag) {
    const e={tag,style:{},classList:{add(){},remove(){},toggle(){}},children:[],textContent:'',setAttribute(){},replaceChildren(){this.children=[];},appendChild(child){this.children.push(child);child.parentNode=this;return child;}};
    nodes.push(e);return e;
  }
  globalThis.document={createElement:element,getElementById(){return null;}};
  globalThis.echarts={disconnect(){},registerPostUpdate(){}};
  api.makeChart=id=>{const c={id,options:[],setOption(o){this.options.push(o);},dispatchAction(){},resize(){},dispose(){},getZr(){return {on(){}};},on(event,fn){this[event]=fn;}};charts.push(c);return c;};
  api.initSortable=()=>{};api.enableLink=()=>{};
  const root=element('main');
  const descriptors={
    cpu_process_pct:{unit:'%',scope:'process'},
    'cpu.process_percent_of_core':{unit:'%',scope:'process',scale:'percent_of_one_core'},
    sys_mem_available_kb:{unit:'kB',scope:'device'},
    mem_gpu_kb:{unit:'kB',scope:'process'},
    therm_shell_front_c:{unit:'C',scope:'device'},
    'memory.virtual_bytes':{unit:'bytes',scope:'process'},
    'io.process_disk_read_bytes':{unit:'bytes',scope:'process',statistic:'source_counter'},
    'memory.phys_footprint_bytes':{unit:'bytes',scope:'process'}
  };
  const points=[{time:1000,values:{cpu_process_pct:0,'cpu.process_percent_of_core':null,'memory.phys_footprint_bytes':104857600,sys_mem_available_kb:3000000,mem_gpu_kb:120000,therm_shell_front_c:34.3}},
    {time:2000,values:{cpu_process_pct:155,'cpu.process_percent_of_core':175.25,'memory.phys_footprint_bytes':null}},
    {time:3000,values:{cpu_process_pct:25,'cpu.process_percent_of_core':55.7,'memory.phys_footprint_bytes':209715200}}];
  points[0].values['memory.virtual_bytes']=420997201920;
  points[0].values['io.process_disk_read_bytes']=104857600;
  points[1].values['io.process_disk_read_bytes']=94371840;
  const beforeDrawing=JSON.stringify({points,descriptors});
  try {
    window.PerfPlatformCards.render(root,descriptors,points,1000,'ms',[],false,'shared-render-test');
    eq(charts.length,7,'有有效观测的图卡全部默认展开');
    eq(charts.every(c=>api.getAxisScale(c)===null && api.setAxisScale(c,'symlog')===null),true,'公共入口 CPU、内存、温度和累计读数均使用固定线性');
    eq(nodes.some(n=>n.className==='platform-extra-metrics'),false,'图卡无需手动展开');
    eq(nodes.some(n=>n.className==='platform-chart-help'),true,'统一口径帮助');
    const option=key=>charts.findLast(c=>c.id.endsWith(key+'-plot')).options.findLast(o=>o.tooltip);
    const cpu=charts[0].options.find(o=>o.tooltip),mem=charts[1].options.find(o=>o.tooltip);
    eq(cpu.series[0].data[1][1],155,'实际图卡不钳制CPU超过100');
    eq(cpu.series[1].data[0][1],null,'iOS首点CPU预热不补零');
    eq(cpu.series[1].data[1][1],175.25,'iOS CPU使用单核百分比原值');
    eq(cpu.series[1].name,'进程 CPU（单核100%）','iOS CPU显示单核口径');
    eq(option('memory_virtual_bytes').series[0].data[0][1],420997201920/1048576,'虚拟内存不按物理内存裁剪');
    eq(option('io_process_disk_read_bytes').series[0].data[1][1],90,'磁盘计数下降保留原值而非生成负速率');
    eq(option('io_process_disk_read_bytes').series[0].name,'磁盘读原生字节计数','磁盘计数不冒称网络速率');
    eq(option('sys_mem_available_kb').series[0].name,'系统可用内存','系统内存不冒充进程内存');
    eq(option('mem_gpu_kb').series[0].name,'进程 GPU 内存','GPU内存不冒充GPU负载');
    eq(option('therm_shell_front_c').series[0].data[0][1],34.3,'设备正面温度已接公共图表');
    eq(mem.series[0].data[0][1],100,'实际图卡bytes转换MiB后交给公共绘图');
    eq(mem.series[0].data[1][1],100,'内存图可沿用上一窗的观测值');
    eq(charts[1].__rangeSource.lines(0,2)[1].endpoints+charts[1].__rangeSource.lines(0,2)[1].delta,'起始 100 MiB　结束 200 MiB　净变化 +100 MiB','iOS 复用内存图单位并跨过缺测');
    eq(charts[1].__rangeSource.lines(1,1).join(''),'进程物理占用　—','选区只有绘图沿用值时不填入内存端点');
    eq(charts[0].__rangeSource.lines(0,2).some(line=>line.includes('净变化')),false,'CPU 选区不追加内存行');
    eq(mem.yAxis.name,'MiB','实际图卡保持footprint显示单位');
    eq(mem.series[0].name,'进程物理占用','实际图卡不冒称PSS');
    eq(mem.series[0].sampling,'lttb','实际图卡使用共同系列默认值');
    eq(cpu.tooltip.formatter([{dataIndex:0,value:[0,0],axisValue:0}]).includes('0.00'),true,'实际图卡使用共同悬停函数');
    eq(nodes.some(n=>n.className==='stat-line'&&n.textContent.includes('平均 150.0 MiB')),true,'实际图卡使用共同统计栏并排除缺数');
    eq(JSON.stringify({points,descriptors}),beforeDrawing,'绘图不修改原始样本和口径描述');
    const diskChart=charts.find(c=>c.id.endsWith('io_process_disk_read_bytes-plot'));
    const latest=points.concat([{time:4000,values:{'io.process_disk_read_bytes':209715200}}]);
    window.PerfPlatformCards.render(root,descriptors,latest,1000,'ms',[],false,'shared-render-test');
    eq(charts.length,7,'新数据不会重复创建主图或细分图');
    eq(diskChart.options.filter(o=>o.tooltip).length,2,'细分图直接更新');
    const disk=diskChart.options.filter(o=>o.tooltip).at(-1);
    eq(disk.series[0].data.at(-1)[1],200,'重新展开细分图使用最新观测');
    eq(nodes.find(n=>n.className==='summary').innerHTML.includes('当前观测'),true,'实时图卡挂载当前观测概览，峰值保留在历史');

    window.PerfPlatformCards.dispose(root);
    window.PerfPlatformCards.render(root,{'network.process_rx_bytes':{unit:'bytes',scope:'process',statistic:'cumulative_counter'}},
      [{time:0,values:{'network.process_rx_bytes':512},observation_mode:'metric_update'}],0,'s',[],false,'network-counter');
    const network=option('network_process_rx_bytes');
    eq(network.yAxis.name,'bytes','小额网络累计量不缩为看似零的MiB');
    eq(network.series[0].data[0][1],512,'网络累计字节原值绘图不生成速率');

    for (const history of [false,true]) {
      window.PerfPlatformCards.dispose(root);
      const d={gpu_load:{unit:'%',scope:'device'},gpu_cur_freq:{unit:'Hz',source:'SP_daemon.gpuFrequency',scope:'device'}};
      const p=[{time:0,values:{cpu_process_pct:12,gpu_load:0,gpu_cur_freq:279000000}},{time:1,values:{cpu_process_pct:11,gpu_load:50,gpu_cur_freq:null}},{time:2,values:{cpu_process_pct:10,gpu_load:40,gpu_cur_freq:null}}];
      window.PerfPlatformCards.render(root,d,p,0,'s',[],history,'gpu-'+history,'harmonyos');
      const gpu=charts.at(-1).options.find(o=>o.tooltip);
      eq(gpu.legend.right >= gpu.grid.right+25,true,'GPU 图例避开右侧 MHz 单位');
      eq(gpu.series.map(s=>s.name).join(','),'GPU 负载,GPU 频率','鸿蒙实时及历史共用一张 GPU 图');
      eq(gpu.series[1].data[1][1],279,'有独立进程观测时允许沿用一窗');
      eq(gpu.series[1].data[2][1],null,'连续缺测不可再次沿用');
      eq(gpu.tooltip.formatter([{dataIndex:1,value:[1,50],axisValue:1}]).includes('沿用上一窗'),true,'沿用值的气泡可追溯');
      eq(gpu.yAxis[1].nameTextStyle.align,'center','右轴标题以轴线为中心');
      eq(gpu.series[1].data[0][1],279,'鸿蒙 GPU 频率 Hz 转 MHz');
      eq(gpu.yAxis.map(a=>a.position+':'+a.name).join(','),'left:%,right:MHz','鸿蒙 GPU 负载与频率双轴');
    }
    const totals={children:[{style:{}},{style:{}}]}, paintTotals=window.PerfCharts.updateNetworkTotals;
    paintTotals(totals,{up:0,down:1250000},true,'按有效速率窗估算');
    eq(totals.children.map(node=>node.textContent).join('|'),'上行总计 约 0 MB|下行总计 约 1.25 MB','网络标题从上到下独立显示双向整场估算，保留有效零');
    paintTotals(totals,{up:null,down:1},false,'同一进程计数差',{up:'#c04',down:'#0bc'});
    eq(totals.children.map(node=>[node.textContent,node.style.color].join('/')).join('|'),'上行总计 —/#c04|下行总计 <0.01 MB/#0bc','刷新沿用各曲线颜色，方向缺测与小额流量分开显示');

    const readKey='io.process_disk_read_bytes_per_second',writeKey='io.process_disk_write_bytes_per_second';
    const capacityKey='cpu.process_percent_of_device_capacity';
    for(const history of [false,true]){
      window.PerfPlatformCards.dispose(root);
      const cpuMetrics={cpu_process_pct:{unit:'%',scope:'process'},cpu_total_pct:{unit:'%',scope:'device'},
        [capacityKey]:{unit:'%',scope:'process',view:{version:1,label:'进程 CPU（占整机容量）',group:'CPU 占用',color:'#ba68c8',summary:[]}}};
      window.PerfPlatformCards.render(root,cpuMetrics,[
        {time:1,values:{cpu_process_pct:31,cpu_total_pct:55},observation_mode:'metric_update'},
        {time:2,values:{[capacityKey]:0},observation_mode:'metric_update'}],0,'s',[],history,'harmony-capacity','harmonyos');
      const series=option('cpu_process_pct').series;
      eq(series.length,3,'鸿蒙实时与历史将三种 CPU 口径放在同一图');
      eq(series[2].data.at(-1)[1],0,'鸿蒙独立窗口的进程占整机容量保留有效零');
    }
    window.PerfPlatformCards.dispose(root);
    const frameTimeKeys=['frame_time.p50_ms','frame_time.p95_ms','frame_time.max_ms'];
    const frameTimeMetrics=Object.fromEntries(frameTimeKeys.map((key,i)=>[key,{
      unit:'ms', scope:'game_render_layer',view:{version:1,label:['P50','P95','Max'][i],
        group:'帧时间',color:['#80deea','#ffab40','#ef5350'][i],summary:[]}}]));
    for (const history of [false,true]) {
      const points=[16,null,32].map((value,i)=>({time:i+1,
        values:Object.fromEntries(frameTimeKeys.map(key=>[key,value]))}));
      window.PerfPlatformCards.render(root,frameTimeMetrics,points,0,'s',[],history,'harmony-frame','harmonyos');
      const frame=option('frame_time_p50_ms');
      eq(frame.series.map(s=>s.name).join('/'),'P50/P95/Max','鸿蒙帧时间三条曲线共用一图');
      eq(frame.series[0].data[1][1],null,'无帧间隔的窗口保持缺口');
      window.PerfPlatformCards.dispose(root);
    }
    const resources={
      [readKey]:{unit:'bytes/s',scope:'process',statistic:'counter_rate'},
      [writeKey]:{unit:'bytes/s',scope:'process',statistic:'counter_rate'},
      'process.thread_count':{unit:'count',scope:'process',statistic:'gauge'},
      'cpu.system_total_pct':{unit:'%',scope:'device',statistic:'gauge'}
    };
    const resourcePoints=[{time:1,values:{[readKey]:null,[writeKey]:0}},
      {time:3,values:{[readKey]:4096,[writeKey]:2048,'process.thread_count':12,'cpu.system_total_pct':36}},
      {time:5,values:{[readKey]:null,[writeKey]:null}}];
    window.PerfPlatformCards.render(root,resources,Array.from({length:40},(_,i)=>({time:i,values:{'process.thread_count':i===39?400:10}})),1,'s',[],true,'thread-peaks','ios');
    const threadPlot=charts.findLast(c=>c.id.includes('process_thread_count'));
    eq(api.getAxisScale(threadPlot),null,'线程数即使出现稀疏尖峰也不创建切换状态');
    eq(api.setAxisScale(threadPlot,'capped')===null && threadPlot.options.findLast(o=>o.yAxis).series[0].data.at(-1)[1]===400,true,'线程数不接受限幅并保留峰值原读数');
    for(const platform of ['ios','harmonyos']){
      for(const history of [false,true]){
        window.PerfPlatformCards.dispose(root);
        const start=charts.length;
        window.PerfPlatformCards.render(root,resources,resourcePoints,1,'s',[],history,'process-resources',platform);
        eq(charts.slice(start).every(c=>api.getAxisScale(c)===null && api.setAxisScale(c,'symlog')===null),true,
          platform+(history?' 历史':' 实时')+'资源卡均不注册切换控件');
        const diskOption=option('io_process_disk_read_bytes_per_second');
        eq(diskOption.yAxis.name,'MB/s',platform+' 进程磁盘速率单位');
        eq(JSON.stringify(diskOption.series.map(s=>s.data.map(p=>p[1]))),'[[null,0.004096,null],[0,0.002048,null]]',platform+' 磁盘速率仅换算单位，保留缺口与真实零');
        eq(diskOption.series.map(s=>s.name).join('/'),'磁盘读取/磁盘写入',platform+' 磁盘速率标签');
      }
    }
    const smallDisk=option('io_process_disk_read_bytes_per_second');
    const sparseDisk=charts.findLast(c=>c.id.includes('io_process_disk_read_bytes_per_second'));
    const cpuSource=charts.findLast(c=>c.id.includes('cpu_system_total_pct'));
    const hoverEvent=(time,index)=>({dataIndex:index,axesInfo:[{axisDim:'x',axisIndex:0,value:time}]});
    // Give every currently mounted peer its own projection, like a zoomed grid.
    charts.forEach(c=>Object.assign(c,{
      isDisposed:()=>false, getDom:()=>({clientWidth:500,clientHeight:180}),
      getModel:()=>({getComponent:()=>({coordinateSystem:{getRect:()=>({y:10,height:100})}})}),
      convertToPixel:(_,time)=>20+time*(c===sparseDisk?100:90),
      dispatchAction(action){
        this.hoverAction=action;
        if(action.type==='updateAxisPointer') this.updateAxisPointer(action);
      }
    }));
    cpuSource.updateAxisPointer(hoverEvent(2,424));
    eq([sparseDisk.hoverAction.axesInfo[0].value,sparseDisk.hoverAction.x].join('/'),
      '2/220','稀疏磁盘按目标轴投影源图时间，不转发行号');
    sparseDisk.updateAxisPointer(hoverEvent(2,1));
    eq(cpuSource.hoverAction.x,200,'磁盘反向悬停按目标 CPU 轴投影');
    cpuSource.updateAxisPointer({axesInfo:[]});
    eq(sparseDisk.hoverAction.currTrigger,'leave','移出 CPU 时同步收起磁盘气泡');
    const mixed=smallDisk.tooltip.formatter([{dataIndex:0,value:[0,null],axisValue:0}]);
    eq(mixed.includes('—') && mixed.includes('0 MB/s'),true,'同一磁盘窗的缺测方向与有效零分别显示');
    const gap=smallDisk.tooltip.formatter([{dataIndex:2,value:[4,null],axisValue:4}]);
    eq((gap.match(/—/g)||[]).length,2,'读写同时缺测时气泡列出两项缺数');
    eq(smallDisk.tooltip.formatter([{seriesIndex:0,dataIndex:1,value:[2,0.004096],axisValue:2}]).includes('0.004096 MB/s'),true,'悬停保留小流量的有效数字与十进制单位');
    const lastDisk=charts.findLast(c=>c.id.endsWith('io_process_disk_read_bytes_per_second-plot'));
    eq(lastDisk.__rangeSource.lines(2,2)[0].includes('平均 0.004096 MB/s'),true,'区间统计保留小流量');
    eq(window.PerfPlatformCards.displayText(1,resources[readKey],readKey),'0.000001 MB/s','单字节每秒的锁定读数');
    eq(window.PerfPlatformCards.displayText(1000000,resources[readKey],readKey),'1 MB/s','百万字节每秒的锁定读数');
    eq(option('process_thread_count').yAxis.name,'个','线程数保留瞬时数量单位');
    eq(option('cpu_system_total_pct').series[0].name,'整机 CPU','整机占用独立于进程占整机容量');
    const heapDesc={};
    for(const key of ['mem_heap_alloc_kb','mem_heap_size_kb','mem_heap_free_kb','sys_mem_available_kb','mem_graphic_kb','mem_swap_kb']){
      heapDesc[key]={unit:'kB',scope:key.startsWith('sys_')?'device':'process',source:'SP_daemon.'+key};
    }
    const heapPoints=[0,1,2].map(i=>({time:i,instance:i===2?'other':'same',
      values:{mem_heap_alloc_kb:[2048,1024,0][i],mem_heap_size_kb:2048,mem_heap_free_kb:1024*i,
        sys_mem_available_kb:1024*i,mem_graphic_kb:i===0?null:i*1024,mem_swap_kb:i}}));
    window.PerfPlatformCards.render(root,heapDesc,heapPoints,0,'s',[],true,'memory-range','harmonyos',true);
    const span=(key,to)=>charts.findLast(c=>c.id.endsWith(key+'-plot')).__rangeSource.lines(0,to);
    const heapLines=span('mem_heap_size_kb',1);
    eq(heapLines[1].direction,'neutral','持平保持中性色');
    eq(span('mem_swap_kb',1)[1].direction,'neutral','四舍五入到零不高亮');
    eq(heapLines.length,6,'鸿蒙堆容量、分配、空闲三条曲线各有两行');
    eq(heapLines[1].endpoints+heapLines[1].delta,'起始 2 MB　结束 2 MB　净变化 0 MB','实测持平与单点不同');
    eq(heapLines[3].endpoints+heapLines[3].delta,'起始 2 MB　结束 1 MB　净变化 -1 MB','鸿蒙堆分配使用原始值换算 MB');
    eq(span('mem_heap_size_kb',2)[3].delta.endsWith('净变化 —'),true,'进程内存不能跨实例相减');
    eq(span('sys_mem_available_kb',2)[1].delta.endsWith('净变化 +2 MB'),true,'系统内存允许跨应用实例');
    eq(span('mem_graphic_kb',2)[1].endpoints.startsWith('起始 1 MB'),true,'图形内存跳过缺数端点');
    eq(span('mem_swap_kb',1)[1].delta.endsWith('净变化 0 MB'),true,'小于显示精度时不输出带符号的零');

    // A live source can temporarily lose all readings or gain a descriptor and
    // rebuild its cards. Restore the preference in the new chart's first draw.
    function latestDisk() { return charts.findLast(c=>c.id.endsWith('io_process_disk_read_bytes_per_second-plot')); }
    function renderResources(session, descriptors, points, history=false) {
      window.PerfPlatformCards.render(root,descriptors,points,1,'s',[],history,session,'ios',history);
    }
    const frameKey='frame_time.enqueue_p95_ms', frameMetrics={[frameKey]:{unit:'ms',scope:'process',
      view:{version:1,label:'入列帧时间 P95',group:'帧时间',color:'#abcdef',summary:[]}}};
    const frameRows=Array.from({length:40},(_,i)=>({time:i+1,values:{[frameKey]:i===39 ? 600 : 16}}));
    const latestFrame=()=>charts.findLast(c=>c.id.endsWith('frame_time_enqueue_p95_ms-plot'));
    renderResources('axis-live',frameMetrics,frameRows);
    eq(api.getAxisScale(latestFrame()).axes[0],'symlog','iOS 毫秒帧时间图按实际尖峰分布自动选轴');
    api.setAxisScale(latestFrame(),'linear');
    renderResources('axis-live',frameMetrics,[{time:3,values:{[frameKey]:null}}]);
    renderResources('axis-live',frameMetrics,frameRows);
    eq(api.getAxisScale(latestFrame()).mode,'linear','同一次采集帧时间短时无数后恢复手动选轴');
    eq(latestFrame().options.filter(o=>o.yAxis).length,1,'恢复时首次绘图直接应用所选尺度');
    const extended={...frameMetrics,'temperature.battery_c':{unit:'c',scope:'device'}};
    renderResources('axis-live',extended,frameRows);
    eq(api.getAxisScale(latestFrame()).mode,'linear','新来源出现后重建帧时间图仍保留手动选择');
    api.setAxisScale(latestFrame(),'auto');
    renderResources('axis-live',frameMetrics,frameRows);
    eq(api.getAxisScale(latestFrame()).mode,'auto','回到自动后不复活旧的手动选择');
    api.setAxisScale(latestFrame(),'linear');
    renderResources('other-run',frameMetrics,frameRows);
    eq(api.getAxisScale(latestFrame()).mode,'auto','新会话不继承上一次采集的选择');

    const oldObserver=globalThis.IntersectionObserver, makeTestChart=api.makeChart;
    let visibility;
    try {
      globalThis.IntersectionObserver=class {
        constructor(onChange){visibility=onChange;} observe(target){visibility([{target,isIntersecting:true}]);} disconnect(){}
      };
      api.makeChart=id=>{
        const chart=makeTestChart(id),handlers={};
        chart.getZr=()=>({on:(event,callback)=>{handlers[event]=callback;}});
        chart.containPixel=()=>true;
        chart.convertFromPixel=(_,x)=>x;
        chart.hasLock=()=>!!handlers.click;
        chart.clickAt=x=>handlers.click({offsetX:x,offsetY:0});
        return chart;
      };
      const writeOnly=resourcePoints.map(p=>({...p,values:{...p.values,[readKey]:null}}));
      renderResources('live-no-pin',resources,writeOnly);
      eq(latestDisk().hasLock(),false,'实时磁盘卡不注册锁点');
      renderResources('lazy-pin',resources,writeOnly,true);
      const disk=latestDisk(), card=nodes.findLast(el=>el.id===disk.id.slice(0,-5));
      const snapshot=nodes.findLast(el=>el.className==='pin-snapshot platform-pin-snapshot');
      snapshot.classList={toggle(){}};
      visibility([{target:card,isIntersecting:false}]);
      renderResources('lazy-pin',resources,resourcePoints,true);
      charts.findLast(c=>c.id.endsWith('cpu_system_total_pct-plot')).clickAt(2);
      eq(disk.options.at(-1).series.map(s=>s.id).join(','),writeKey,'屏外磁盘图未重绘时仅给已绘的写入序列锁线');
      visibility([{target:card,isIntersecting:true}]);
      eq(disk.options.at(-1).series.map(s=>s.id).join(','),[readKey,writeKey].join(','),'回到视口后读写均在当前卡上锁线');
      eq(disk.options.at(-1).series.every(s=>s.markLine.data[0].xAxis===2),true,'新绘出的曲线保持选中的同一秒');
      const sparse=[
        {time:1,values:{[readKey]:500000,[writeKey]:0}},
        {time:1.2,values:{'cpu.system_total_pct':21}},
        {time:2,values:{[readKey]:null,[writeKey]:1500000}},
        {time:2.1,values:{'cpu.system_total_pct':22}}
      ].map(p=>({...p,observation_mode:'metric_update'}));
      renderResources('lazy-pin',resources,sparse,true);
      const cpu=charts.findLast(c=>c.id.endsWith('cpu_system_total_pct-plot'));
      cpu.clickAt(.2);
      eq(snapshot.innerHTML.includes('0.5 MB/s')&&snapshot.innerHTML.includes('0 MB/s')&&snapshot.innerHTML.includes('（0 秒）'),true,'锁定异步 CPU 事件时磁盘使用气泡读数并注明观测时刻');
      cpu.clickAt(1.1);
      eq(snapshot.innerHTML.includes('沿用上一窗')&&snapshot.innerHTML.includes('1.5 MB/s')&&snapshot.innerHTML.includes('0.5 MB/s'),true,'iOS 锁点显示一次沿用值并标注，与同窗真实速率并列');
    } finally {
      api.makeChart=makeTestChart;
      if(oldObserver===undefined)delete globalThis.IntersectionObserver;
      else globalThis.IntersectionObserver=oldObserver;
    }

    const diskDescriptors=Object.fromEntries([readKey,writeKey].map(k=>[k,{...resources[k],
      reason_code:'permission_denied',reason:['no_independent_accuracy_or_ownership_confirmation'],
      quality:{status:'missing',reason:'permission_denied'},view:{version:1,label:k===readKey?'磁盘读取':'磁盘写入',group:'磁盘',color:'#abcdef',summary:[]}}]));
    const diskSamples=[null,1.5,1.7].map((duration,i)=>({source_timestamp:{value:i+1,unit:'s'},
      metrics:Object.fromEntries([readKey,writeKey].map(k=>[k,{...diskDescriptors[k],window:{value:duration,unit:'s',clock_domain:i?'device_proc_uptime':null,counter_source:[null,'proc_io','hidumper_storage'][i],...(i?{clock_validation:'device_monotonic'}:{})},value:i&&k===writeKey?2048:null}]))}));
    eq(window.PerfReportModel.fromSamples(diskSamples).changed.length,0,'磁盘速率实际窗口时长变化仍可比较');
    diskSamples[2].metrics[writeKey].window.unit='ms';
    eq(window.PerfReportModel.fromSamples(diskSamples).changed.join(','),writeKey,'磁盘窗口单位变化保留口径告警');
    window.PerfPlatformCards.dispose(root);
    window.PerfPlatformCards.render(root,diskDescriptors,[{time:1,values:{[readKey]:null,[writeKey]:null}}],1,'s',[],false,'disk-state','harmonyos');
    const emptyNote=nodes.findLast(n=>n.className==='platform-chart-note');
    eq(emptyNote.textContent,'读写均无数据 · 设备拒绝读取进程磁盘计数','两方向相同缺数原因合并展示');
    eq(emptyNote.parentNode.hidden,false,'全空保留磁盘图卡');
    eq(nodes.findLast(n=>n.className==='platform-unavailable').hidden,true,'缺数原因只在磁盘卡内显示');
    window.PerfPlatformCards.render(root,diskDescriptors,[{time:2,values:{[readKey]:0,[writeKey]:null}}],1,'s',[],false,'disk-state','harmonyos');
    eq(option('io_process_disk_read_bytes_per_second').series.length,1,'读计数恢复后在原图绘制真实零值');
    eq(emptyNote.textContent,'磁盘写入无数据 · 设备拒绝读取进程磁盘计数','单向缺数保留对应原因');
    window.PerfPlatformCards.render(root,diskDescriptors,[{time:3,values:{[readKey]:1,[writeKey]:2}}],1,'s',[],false,'disk-state','harmonyos');
    eq(emptyNote.hidden,true,'两方向恢复后移除缺数说明');

    window.PerfPlatformCards.dispose(root);
    const temperature={'temperature.battery_c':{unit:'c',scope:'device',source:'pymobiledevice3.diagnostics.get_battery'}};
    window.PerfPlatformCards.render(root,temperature,[
      {time:1,values:{'temperature.battery_c':32.5},observation_mode:'metric_update'},
      {time:11,values:{'temperature.battery_c':null},observation_mode:'metric_update'},
      {time:21,values:{'temperature.battery_c':33},observation_mode:'metric_update'}
    ],1,'s',[],false,'ios-temperature','ios');
    const tempChart=option('temperature_battery_c');
    eq(tempChart.series[0].name,'电池温度','iOS温度保留电池传感器身份');
    eq(tempChart.yAxis.name,'°C','iOS温度显示摄氏单位');
    eq(tempChart.series[0].data[0][1],32.5,'温度原值进入公共图表');
    eq(tempChart.series[0].data[1][1],null,'温度缺测不补零');
    eq(window.PerfPlatformCards.requestKeys(temperature,null).includes('temperature.battery_c'),true,'实时接口请求电池温度');
    window.PerfPlatformCards.dispose(root);
    const customMetric={unit:'ms',scope:'process',source:'synthetic',statistic:'gauge',view:{version:1,label:'自定义延迟',group:'延迟',color:'#123456',summary:['mean','max']}};
    const customSamples=[0,null,10].map((value,i)=>({source_timestamp:{value:i+1,unit:'s',clock_domain:'fixture'},metrics:{'custom.latency':{...customMetric,value}},observation_mode:'metric_update'}));
    const customRows=[{event:'sample_batch',payload:{samples:customSamples}},{event:'diagnostic',payload:{samples:[{bad:true}]}},{event:'session_end',payload:{status:'complete'}}];
    const historyModel=window.PerfReportModel.fromRows(customRows),offlineModel=window.PerfReportModel.fromSamples(customSamples);
    const liveModel=window.PerfReportModel.fromLive({platform_latest:historyModel.descriptors,platform_series:historyModel.points,platform_origin:1,platform_time_unit:'s'});
    eq(JSON.stringify(historyModel.points),JSON.stringify(offlineModel.points),'历史与离线HTML共享投影');
    eq(JSON.stringify(liveModel.points),JSON.stringify(offlineModel.points),'实时与历史保留相同原始值');
    eq(historyModel.samples.length,3,'无关诊断的samples不进入公共报告');
    const withTemp=window.PerfReportModel.fromRows([customRows[0],
      {event:'diagnostic',payload:{kind:'ios_temperature_point_v1',samples:[{...customSamples[0],metrics:temperature}]}}]);
    eq(withTemp.sampleCount,3,'未收尾报告也只统计主批次样本');
    eq(withTemp.samples.length,4,'温度观测仍交给曲线');
    eq(window.PerfPlatformCards.requestKeys(historyModel.descriptors,null).includes('custom.latency'),true,'注册指标自动进入实时请求');
    window.PerfPlatformCards.render(root,liveModel.descriptors,liveModel.points,1,'s',[],false,'custom');
    const customChart=option('custom_latency');
    eq(customChart.series[0].name,'自定义延迟','注册名称进入通用图例');
    eq(api.setAxisScale(charts.findLast(c=>c.id.endsWith('custom_latency-plot')),'symlog'),null,'单位同为 ms 的自定义延迟不进入帧时间切换');
    eq(customChart.yAxis.name,'ms','注册指标保持原单位');
    eq(customChart.series[0].data.map(p=>p[1]).join(','),'0,,10','注册指标保留零和缺测');
    eq(window.PerfPlatformCards.summaryItems(historyModel.descriptors,historyModel.points)[0].value,'5','注册汇总排除缺测');
    eq(window.PerfPlatformCards.summaryItems(historyModel.descriptors,historyModel.points)[1].value,'10','注册最大值汇总');
    eq(window.PerfPlatformCards.metricView('custom.latency',{view:{...customMetric.view,color:'url(evil)'}}),null,'不合法视图不执行');
    const modified=JSON.parse(JSON.stringify(customSamples));modified[2].metrics['custom.latency'].view.label='Changed';
    eq(window.PerfReportModel.fromSamples(modified).changed.includes('custom.latency'),true,'历史视图声明变化进入口径告警');
    eq(historyModel.end.status,'complete','统一报告模型保留终态');
    const weightedSamples=[{v:60,w:1},{v:null,w:0},{v:120,w:3}].map((p,i)=>({
      source_timestamp:{value:i+1,unit:'s'},observation_mode:'metric_update',metrics:{
        'custom.weighted':{...customMetric,value:p.v,aggregation:{weight:p.w},view:{...customMetric.view,summary:['weighted_mean','sum']}}
      }}));
    const weightedModel=window.PerfReportModel.fromSamples(weightedSamples);
    const weightedSummary=window.PerfPlatformCards.summaryItems(weightedModel.descriptors,weightedModel.points);
    eq(weightedSummary[0].value,'105','不等长窗口按时长加权，不取90');
    eq(weightedSummary[1].value,'180','通用计数汇总求和并排除缺测');
    eq(weightedModel.changed.length,0,'权重变化不是口径变化');
    eq(weightedModel.points[2].weights['custom.weighted'],3,'历史保留原始汇总权重');
    const absentWeight=JSON.parse(JSON.stringify(weightedModel.points));delete absentWeight[0].weights;
    eq(window.PerfPlatformCards.summaryItems(weightedModel.descriptors,absentWeight).length,1,'有效值缺权重时不冒充加权统计');
    const ratioDescriptor={'custom.ratio':{...customMetric,unit:'ratio',view:{...customMetric.view,summary:['weighted_mean']}}};
    const ratioSummary=window.PerfPlatformCards.summaryItems(ratioDescriptor,[{values:{'custom.ratio':.0945},weights:{'custom.ratio':1}}]);
    eq(ratioSummary[0].value,'9.45','Stutter小数比例显示百分比保留有效精度');
    eq(ratioSummary[0].unit,'%','比例显示单位与数值换算一致');
    window.PerfPlatformCards.dispose(root);
    const queueKey='fps.wechat_host_queue_sample';
    const queueMetric={unit:'fps',scope:'wechat_host_queue',source:'Activity.CAImageQueue.ImageQueueSample',semantic_status:'reference_not_presented_fps',view:{version:1,label:'微信宿主队列采样 FPS（参考）',group:'FPS',color:'#66bb6a',summary:['mean','min','max']}};
    const queueModel=window.PerfReportModel.fromSamples([60,null,59].map((value,i)=>({source_timestamp:{value:i+1,unit:'s'},observation_mode:'metric_update',metrics:{[queueKey]:{...queueMetric,value}}})));
    eq(window.PerfPlatformCards.requestKeys(queueModel.descriptors,null).includes(queueKey),true,'参考FPS自动进入实时请求');
    window.PerfPlatformCards.render(root,queueModel.descriptors,queueModel.points,1,'s',[],false,'queue-reference','ios');
    const queueChart=option('fps_wechat_host_queue_sample');
    eq(queueChart.series[0].name,queueMetric.view.label,'参考FPS沿用公共图例并明确口径');
    eq(queueChart.yAxis.name,'fps','参考FPS原单位');
    eq(queueChart.series[0].data.map(p=>p[1]).join(','),'60,,59','队列缺测保留断点');
    eq(queueModel.descriptors[queueKey].scope,'wechat_host_queue','不冒充所选进程FPS');
    eq(queueModel.descriptors[queueKey].semantic_status,'reference_not_presented_fps','统一投影保存参考语义');
    window.PerfPlatformCards.dispose(root);
    for(const history of [false,true]){
      const wxRoot=element('main'), metric={unit:'%',value:12,scope:'wechat_process_unattributed',scope_reason:'layer_owner_cpu_corroborated'};
      window.PerfPlatformCards.render(wxRoot,{cpu_process_pct:metric},[{time:1,values:{cpu_process_pct:12}}],1,'s',[],history,'wx-owner','harmonyos');
      eq(wxRoot.children.some(n=>n.textContent.includes('已核对 CPU 活动')),false,'实时与历史 Label 区省去进程归属说明');
      window.PerfPlatformCards.dispose(wxRoot);
    }
    const objects={'fps.object_aaaaaaaaaaaa':{unit:'fps',scope:'process',label:'对象A'},
      'fps.object_bbbbbbbbbbbb':{unit:'fps',scope:'process',label:'对象B'}};
    const objectPoints=[{time:1,values:{'fps.object_aaaaaaaaaaaa':60},observation_mode:'metric_update'},
      {time:1.1,values:{'fps.object_bbbbbbbbbbbb':30},observation_mode:'metric_update'},
      {time:2,values:{'fps.object_aaaaaaaaaaaa':59},observation_mode:'metric_update'}];
    const countBeforeObjects=charts.length;
    window.PerfPlatformCards.render(root,objects,objectPoints,1,'s',[],false,'app-objects');
    eq(charts.length-countBeforeObjects,2,'进程FPS多个对象分别创建公共主图');
    eq(charts.slice(countBeforeObjects).every(c=>api.getAxisScale(c)===null && api.setAxisScale(c,'symlog')===null),true,'旧报告的独立 FPS 图同样固定线性');
    eq(option('fps_object_aaaaaaaaaaaa').series[0].data.length,2,'另一对象的观测不制造本对象缺数');
    eq(option('fps_object_bbbbbbbbbbbb').series[0].data[0][1],30,'独立对象原值不相加');
    const objectChart=option('fps_object_bbbbbbbbbbbb');
    eq(objectChart.tooltip.formatter([{dataIndex:0,value:objectChart.series[0].data[0]}]).includes('>30.0<'),true,'iOS 对象悬浮帧率保留一位小数');
    eq(option('fps_object_aaaaaaaaaaaa').series[0].name,'对象A','对象标签进入共同图表');
    eq(option('fps_object_aaaaaaaaaaaa').series.length,1,'对象FPS不绘制全程P95水平线');
    eq(option('fps_object_aaaaaaaaaaaa').xAxis.splitLine.show,false,'公共图表关闭固定竖向网格');
    const tails=window.PerfCharts.frameTails([{frame_intervals_ns:[...Array(95).fill(10000000),...Array(4).fill(20000000),100000000]}]);
    eq(tails.p95_ms,10,'95个10ms间隔的最近秩边界');
    window.PerfPlatformCards.dispose(root);
    window.PerfPlatformCards.render(root,objects,objectPoints,1,'s',[],false,'ios-help-test','ios');
    eq(tails.low1,10,'最慢一个100ms间隔');
    eq(tails.low5,1e9*5/180000000,'最慢5个间隔按平均耗时折算');
    eq(window.PerfCharts.frameTails([{frame_intervals_ns:Array(99).fill(100)}]).low1,null,'低于100个有效间隔缺数');
    eq(option('fps_object_aaaaaaaaaaaa').series.length,1,'iOS对象FPS不虚构尾部序列');
    const objectSummary=window.PerfPlatformCards.summaryItems(objects,objectPoints);
    eq(objectSummary.length,4,'各对象分别生成平均和最低统计卡而非混合');
    eq(objectSummary[0].value,'59.5','对象A平均值不混入对象B');
    eq(objectSummary[2].value,'30.0','对象B独立平均值');
    const mixedSummary=window.PerfPlatformCards.summaryItems({...objects,fps:{unit:'fps',scope:'display'}},
      objectPoints.concat([{time:2.1,values:{fps:58}}]));
    eq(mixedSummary[0].label,'对象A · 平均','混合来源概览优先进程对象FPS');
    eq(mixedSummary[4].label,'平均帧率（全屏）','整屏FPS继续单独明确标注');
    const requested=window.PerfPlatformCards.requestKeys(objects,'fps');
    eq(requested.includes('fps.object_aaaaaaaaaaaa')&&requested.includes('fps.object_bbbbbbbbbbbb'),true,'实时请求包含全部动态对象');
    const manyObjects=Object.fromEntries(Array.from({length:64},(_,i)=>['fps.object_'+i.toString(16).padStart(12,'0'),{}]));
    const bounded=window.PerfPlatformCards.requestKeys(manyObjects,'fps.object_00000000003f');
    eq(bounded.length,64,'实时动态请求遵守64项上限');
    eq(bounded.filter(k=>k.startsWith('fps.object_')).length,64,'动态对象优先于未激活的固定指标');

    // Drive the public history slider with multiple input events during one display frame.
    window.PerfPlatformCards.dispose(root);
    const listeners=new Map(), frames=new Map(), ranges=[];
    let frameId=0;
    const oldRequest=window.requestAnimationFrame,oldCancel=window.cancelAnimationFrame;
    document.addEventListener=(type,fn)=>listeners.set(type,fn);
    document.removeEventListener=(type,fn)=>{if(listeners.get(type)===fn)listeners.delete(type);};
    window.requestAnimationFrame=fn=>{frames.set(++frameId,fn);return frameId;};
    window.cancelAnimationFrame=id=>frames.delete(id);
    try {
      window.PerfPlatformCards.render(root,descriptors,points,1000,'ms',[],true,'drag-test');
      const slider=nodes.findLast(n=>n.className==='pd-slider');
      const chart=charts.at(-1);
      chart.dispatchAction=r=>ranges.push([r.start,r.end]);
      slider.getBoundingClientRect=()=>({left:0,width:100});
      const pointer=(type,x)=>({type,clientX:x,button:0,pointerId:1,preventDefault(){}});
      slider.onpointerdown(pointer('pointerdown',0));
      for(let x=1;x<=10;x++)listeners.get('pointermove')(pointer('pointermove',x));
      eq(frames.size,1,'同一显示帧的十次拖动只预约一次绘制');
      const [id,callback]=frames.entries().next().value;
      frames.delete(id);callback();
      eq(JSON.stringify(ranges),JSON.stringify([[10,100]]),'时间条直接展示本帧最后位置');
      listeners.get('pointermove')(pointer('pointermove',15));
      listeners.get('pointerup')(pointer('pointerup',20));
      eq(JSON.stringify(ranges),JSON.stringify([[10,100],[20,100]]),'松手位置落到图表且不回跳到旧坐标');
      eq(frames.size+listeners.size,0,'松手清理待绘帧和拖动监听');
      slider.onpointerdown(pointer('pointerdown',20));
      listeners.get('pointermove')(pointer('pointermove',30));
      window.PerfPlatformCards.dispose(root);
      eq(frames.size+listeners.size,0,'切报告清理拖动，不向已销毁图表派发缩放');
    } finally {
      window.requestAnimationFrame=oldRequest;window.cancelAnimationFrame=oldCancel;
    }

  } finally {
    window.PerfPlatformCards.dispose(root);
    Object.assign(api,original);globalThis.document=oldDocument;globalThis.echarts=oldEcharts;
  }
}

// Simulate delayed observer callbacks and multiple real-time updates offscreen.
{
  const previous=globalThis.IntersectionObserver;
  let notify,drawn=0,batches=0,removed=0;
  globalThis.IntersectionObserver=class {
    constructor(fn){notify=fn;}
    observe(){}
    unobserve(){removed++;}
    disconnect(){}
  };
  try {
    const el={},entry={target:el,isIntersecting:false};
    const card={pendingDraw(){drawn=1;}};
    const viewport=window.PerfChartViewport({once:true,afterBatch(){batches++;}});
    viewport.observe(el,card);
    notify([entry]);
    eq(drawn,0,'不可见图卡延迟挂载');
    card.pendingDraw=()=>{drawn=2;};
    entry.isIntersecting=true;
    notify([entry,entry]);
    eq(drawn,2,'首次入场仅使用最后一批数据');
    eq(removed,1,'单次挂载取消观察');
    eq(batches,1,'重复观察只同步一次标注和锁点');
    viewport.observe(el,{pendingDraw(){drawn=3;}});
    viewport.disconnect();
    notify([entry]);
    eq(drawn,2,'切换报告后不再执行旧回调');
  } finally {
    if(previous===undefined)delete globalThis.IntersectionObserver;
    else globalThis.IntersectionObserver=previous;
  }
}

// Display contracts drive both old flat rows and independently sampled events.
{
  const {describe}=window.PerfMetricContract;
  const android=describe('pss_kb',null,'android');
  eq([android.source,android.sourceUnit,android.unit,android.divisor,android.hold].join('/'),
    'mem/KB/MB/1024/true','安卓 PSS 的取数块、转换和沿用资格保持一致');
  const disk=describe('io.process_disk_read_bytes_per_second',{unit:'bytes/s',source:'disk'},'harmonyos');
  eq([disk.source,disk.unit,disk.divisor,disk.periodSeconds,disk.hold].join('/'),
    'disk/MB/s/1000000/2/true','鸿蒙进程磁盘区分采样周期与单位');
  const ios=describe('temperature.battery_c',{unit:'c',sampling:{requested_interval_ms:800}},'ios');
  eq([ios.unit,ios.periodSeconds,ios.hold].join('/'),'°C/0.8/true','iOS 温度优先采用声明的观测周期');
  eq(describe('jank.game_frame_intervals',{unit:'count'},'harmonyos').hold,false,'卡顿事件不能沿用');
  eq(describe('network.process_rx_bytes',{unit:'bytes',statistic:'cumulative_counter'},'ios').hold,false,'累计字节不能沿用');
  eq(describe('unknown',{},'android').hold,false,'未知旧字段不能沿用');
}

// Shared renderer: platform parameters must preserve timing, units and gaps.
{
  const make = window.PerfCharts.metricOption;
  const ios = make({zoom:true,
    xAxis:{type:'value',name:'秒',min:0,max:2},
    yAxis:{type:'value',name:'MiB',min:0},
    series:[{id:'footprint',name:'进程物理占用',color:'#ffca28',data:[[0,657.61],[1,null],[2,657.63]]}]
  });
  eq(ios.xAxis.type,'value','统一绘图保留源时间数值轴');
  eq(ios.yAxis.name,'MiB','统一绘图不把footprint改名为PSS或MB');
  eq(ios.yAxis.max({max:NaN}),657.63,'全部图例关闭仍保留有效纵轴范围');
  eq(ios.yAxis.max({max:657.63}),null,'图例开启保持原自动刻度行为');
  eq(ios.series[0].data[1][1],null,'统一绘图不插值补齐缺数');
  eq(ios.series[0].lineStyle.color,ios.series[0].color,'统一曲线与图例颜色');
  eq(ios.series[0].lineStyle.width,1.6,'共享成熟曲线默认宽度');
  eq(ios.series[0].sampling,'lttb','各平台共享显示降采样策略');
  eq(ios.series.length,1,'局部晕染不注入额外图例或提示框系列');
  eq(ios.yAxis.splitLine.lineStyle.color,'rgba(151,174,194,0.115)','共享横向网格使用低对比颜色');
  eq(ios.yAxis.splitLine.lineStyle.width,1,'共享横向网格保持细线');
  eq(ios.series[0].emphasis.disabled,true,'各平台悬停不重画强调曲线');
  eq(ios.dataZoom[0].moveOnMouseWheel,false,'各平台不抢占页面滚轮');
  eq(ios.tooltip.formatter([{dataIndex:2,value:[2,657.63],axisValue:2}]).includes('657.63'),true,'数值轴使用公共悬停格式');
  const cpu=make({series:[{name:'单核CPU%',data:[null,0,155.7]}]});
  eq(cpu.series[0].data[2],155.7,'单核CPU超过100不被绘图钳制');
  eq(cpu.series[0].data[1],0,'绘图保留合法零值');
  eq(cpu.xAxis.type,'category','Android类目轴默认保持');
  eq(cpu.series[0].sampling,'none','共用类目坐标的曲线不会逐条抽掉气泡所在的点');
  eq(cpu.dataZoom,undefined,'实时绘图不额外开启历史缩放');
  const shifted=[
    {name:'CPU',data:[[0,10],[1,null],[1,20],[2,30]]},
    {name:'整机',data:[[0,0],[1,8],[2,9]]}
  ];
  const text=window.PerfCharts.axisTooltipHtml(shifted,[{dataIndex:3,value:[2,30],axisValue:2}]);
  eq(text.includes('30.00')&&text.includes('9.00'),true,'不同断线行数量按时间匹配跨图悬停');
  const zero=window.PerfCharts.axisTooltipHtml(shifted,[{dataIndex:0,value:[0,10],axisValue:0}]);
  eq(zero.includes('0.00'),true,'数值轴零值出现在悬停中');
  eq(window.PerfCharts.metricStatsText([0,null,10],' %',1),'平均 5.0 % · 最高 10.0 % · 最低 0.0 % · P95 10.0 %','共享逐点统计保留零值并排除缺数');
  let rendered;
  window.PerfCharts.renderMetric({setOption:(option,options)=>rendered={option,options}},
    {series:[{name:'PSS',data:[100,101],color:'#ba68c8',lineStyle:{width:2.2}}]}, {replaceMerge:['series']});
  eq(rendered.option.series[0].lineStyle.width,2.2,'参数可保留成熟曲线的特定线宽');
  eq(rendered.options.replaceMerge[0],'series','共享入口支持删除失效序列');
}

{
  const source=fs.readFileSync(path.join(__dirname,'../../web/index.html'),'utf8');
  const start=source.indexOf('  function optText(a) {');
  const fn=source.slice(start,source.indexOf('  function ensureInstalledGroup',start));
  const label=new Function('a',fn+'return optText(a);');
  eq(label({pkg:'com.app',label:'应用',running:false}),'应用 (com.app) · 未运行','目录明确标记未运行应用');
  eq(label({pkg:'com.app',label:'应用',running:true}),'应用 (com.app)','运行中应用原名称保持');
  eq(label({pkg:'com.atomic.123',label:'服务',capture_identity_supported:false}).includes('暂不支持采集'),true,'不把目录记录冒充可采集目标');
  eq(label({pkg:'com.app',label:'应用'}),'应用 (com.app)','Android等未声明状态的旧列表保持');
}

// Public presentation models: observations, source semantics and shared range bounds.
{
  const cards=window.PerfPlatformCards,api=window.PerfCharts;
  const d={fps:{unit:'fps'},cpu_process_pct:{unit:'%'},mem_pss_kb:{unit:'kB'}};
  const p=[{time:0,values:{fps:0,cpu_process_pct:10,mem_pss_kb:300}},
    {time:1,values:{fps:60,cpu_process_pct:null,mem_pss_kb:100}}];
  const items=cards.summaryItems(d,p,[]);
  eq(items.find(i=>i.label==='平均帧率').value,'30.0','概览使用平均而非最新FPS');
  eq(items.find(i=>i.label==='最低帧率（观测）').value,'0.0','零帧率保留在概览');
  eq(items.find(i=>i.label==='平均进程CPU').value,'10','概览不把缺数补零');
  eq(items.find(i=>i.label==='峰值内存（PSS）').value,'300','峰值内存不显示为最后一点');
  const wx={mem_pss_kb:{unit:'kB',scope:'wechat_host_process_unattributed'},
    cpu_process_pct:{unit:'%',scope:'wechat_render_subprocess'}};
  eq(cards.summaryItems(wx,p,[]).map(i=>i.label).join('|'),
    '平均进程CPU · 微信渲染子进程|峰值微信主进程内存（PSS）|平均微信主进程内存（PSS）','摘要沿用每项观测自己的进程归属');
  eq(cards.metricName('mem_pss_kb',{unit:'kB',scope:'wechat_host_process'}),'微信主进程内存（PSS）','历史微信指标保留主进程范围');
  eq(['wechat_host_process','wechat_render_subprocess'].map(scope=>cards.metricName('mem_pss_kb',{unit:'kB',scope,scope_reason:'render_service_producer_pid'})).join('|'),
    '小游戏进程内存（PSS）|小游戏进程内存（PSS）','已确认的小游戏主进程与子进程使用同一内存名称');
  const wxPoint=(t,instance,scope)=>({target:{recording_process_instance:instance},source_timestamp:{value:t,unit:'s'},
    metrics:{mem_pss_kb:{unit:'kB',scope:scope,value:t}}});
  const wxPoints=[wxPoint(1,'first','wechat_render_subprocess'),wxPoint(2,'first','wechat_process_unattributed')];
  const wxModel=window.PerfReportModel.fromSamples(wxPoints,{});
  const gamePolls=['observed','waiting_for_window','layer_not_observed','observed'].map((reason,i)=>({
    source_timestamp:{value:i,unit:'s'},metrics:{fps:{value:reason==='observed'?60:null,
      unit:'fps',source:'RenderService.wagame_buffer',reason_code:reason},mem_pss_kb:{unit:'kB',value:i}}
  }));
  const gameModel=window.PerfReportModel.fromSamples(gamePolls,{platform:'harmonyos'});
  eq(gameModel.points.map(p=>p.fps_reason||'').join(','),',,layer_not_observed,','图层缺测原因只属于本次实际观测');
  eq(JSON.stringify(cards.data(gameModel.points,'fps',0,'s')),JSON.stringify([[0,60],[2,null],[3,60]]),'旧小游戏报告跳过资源轮询，图层消失仍保留真实缺口');
  eq(cards.data(gameModel.points,'mem_pss_kb',0,'s').length,4,'FPS等待不删除同轮PSS');
  eq(wxModel.changed.length===0 && wxModel.descriptors.mem_pss_kb.attribution_varied,true,'同进程绑定失效保持曲线并提示归属变化');
  eq(window.PerfReportModel.fromSamples(wxPoints.concat(wxPoint(3,'second','wechat_process_unattributed')),{}).changed.includes('mem_pss_kb'),true,'不同微信进程实例禁止合并');
  eq(items.find(i=>i.label==='平均内存（PSS）').unit,'kB','kB未确认换算前保留原单位');
  eq(cards.summaryItems(d,p,['fps']).some(i=>i.unit==='fps'),false,'会话内口径变化不生成概览');
  eq(cards.summaryItems({fps:{unit:'unknown'}},p,[]).length,0,'未知单位不生成统计卡');
  const ios=cards.summaryItems({'cpu.process_percent_of_core':{unit:'%'},'memory.phys_footprint_bytes':{unit:'bytes'}},
    [{values:{'cpu.process_percent_of_core':160,'memory.phys_footprint_bytes':104857600}}],[]);
  eq(ios[0].label,'平均进程CPU（单核100%）','iOS CPU概览明确单核口径');
  eq(ios[0].value,'160','iOS CPU概览保留超过100');
  eq(ios[1].label,'峰值内存（物理占用）','物理占用不冒充PSS');
  eq(ios[1].value,'100','字节按明确单位显示MiB');
  eq(api.summaryCardHtml({label:'<script>',value:'<1',unit:'%'}).includes('&lt;script&gt;'),true,'公共概览转义标题');
  eq(api.pinSnapshotHtml({t:'1',groups:[{name:'<b>',text:'x&y'}]}).includes('x&amp;y'),true,'公共锁定快照转义数值文本');
  eq(api.pinSnapshotHtml(null),'','公共快照支持解锁');
  eq(JSON.stringify(api.moveTimeRange(20,40,'resizeL',100)),JSON.stringify({start:35,end:40}),'左柄保留5%最小范围');
  eq(JSON.stringify(api.moveTimeRange(20,40,'resizeR',-100)),JSON.stringify({start:20,end:25}),'右柄保留5%最小范围');
  eq(JSON.stringify(api.moveTimeRange(20,40,'move',90)),JSON.stringify({start:80,end:100}),'平移到右边界保持范围宽度');
  eq(JSON.stringify(api.centerTimeRange(20,40,0)),JSON.stringify({start:0,end:20}),'点击左边界保持范围宽度');
}

{
 const state=window.PerfProcessObservation.state;
 const timed={platform_capture_route:'ios_stream',platform_capture_window:{mode:'duration',duration_s:60,rounds:120},platform_samples:60,platform_terminal_status:'complete'};
 eq(state(timed).includes('已结束'),true,'60秒窗口到时结束不要求120点满额');
 eq(state(timed).includes('60/120'),false,'时间模式不冒充固定点数完成比例');
 eq(state({...timed,running:true}).includes('60秒采集窗口'),true,'运行期间显示时间窗口');
 eq(state({platform_capture_route:'controlled_app_owned_n60',running:true,platform_samples:35,platform_capture_window:{rounds:60,timeout_s:90}}).includes('35/60'),true,'鸿蒙受控N60显示逐点进度');
}

// Sparse metrics are independent observations, never artificial nulls or held values.
{
 const cards=window.PerfPlatformCards;
 const rows=[];
 for(let t=0;t<=2000;t+=100){
   rows.push({time:t,observation_mode:'metric_update',values:{cpu_process_pct:10}});
   if(t%1000===0)rows.push({time:t,observation_mode:'metric_update',values:{fps:t===1000?null:60}});
 }
 const fps=cards.data(rows,'fps',0,'ms');
 eq(fps.length,3,'快CPU事件不增加低频FPS采样点或缺数点');
 eq(fps[1][1],null,'显式FPS缺数仍断线');
 eq(fps[2][0],2,'稀疏曲线保留真实时间差');
 eq(cards.data([{time:0,values:{fps:60}},{time:1000,values:{}}],'fps',0,'ms')[1][1],null,'旧完整快照缺字段仍按缺数展示');
 const stats=window.PerfPlatformSummary.statistics([
   {observation_mode:'metric_update',metrics:{fps:{value:60,unit:'fps',scope:'display'}}},
   {observation_mode:'metric_update',metrics:{cpu:{value:10,unit:'%',scope:'process'}}},
   {observation_mode:'metric_update',metrics:{fps:{value:null,unit:'fps',scope:'display'}}}
 ]).find(r=>r.key==='fps');
 eq(stats.total,2,'原始审计按本指标实际观测事件作分母');
 eq(stats.missing,1,'其它来源事件不冒充本指标缺失');
 eq(cards.metricName('fps',{scope:'display'}),'FPS（全屏）','Graphics FPS标签明确全屏');
 eq(cards.metricName('fps',{scope:'display',source:'pymobiledevice3.graphics.CoreAnimationFramesPerSecond'}),'CoreAnimation FPS（参考）','旧图形FPS不能直接标成面板刷新率');
 eq(cards.summaryItems({fps:{unit:'fps',scope:'display'}},[{values:{fps:60}}],[])[0].label,'平均帧率（全屏）','概览不冒称App帧率');
 eq(cards.metricName('fps',{scope:'unknown'}),'FPS','未知归属说明移入帮助');
 eq(cards.keys.includes('gpu.renderer_utilization'),true,'登记独立GPU候选字段，不合并成通用gpu_load');
 eq(cards.metricName('gpu.device_utilization',{unit:'%',statistic:'source_utilization_percent'}),'GPU设备利用率（整机）','GPU百分比保留整机归属');
 eq(cards.metricName('gpu.renderer_utilization',{unit:'%',statistic:'source_utilization_percent'}),'GPU Renderer（整机引擎）','Renderer不冒称App负载');
 eq(cards.metricName('gpu.device_utilization',{unit:'unknown'}),'GPU设备利用率候选','单位不明仍为候选');
}

{
 const signature=window.PerfCharts.metricSignature;
 const base={unit:'fps',scope:'display',window:{value:null,unit:'s',reason:'warming up'}};
 eq(signature(base),signature({...base,window:{reason:'unknown exact interval',unit:'s',value:null}}),'预热说明变化不禁用全屏FPS曲线');
 eq(signature(base)===signature({...base,scale:'different'}),false,'比例定义变化仍阻止混合统计');
}

{
 const cards=window.PerfPlatformCards;
 eq(cards.keys.includes('network.process_rx_bytes'),true,'公共登记进程累计接收字段');
 eq(cards.keys.includes('network.process_tx_bytes'),true,'公共登记进程累计发送字段');
 eq(cards.metricName('network.process_rx_bytes',{}),'进程网络累计接收','网络累计量不标为速率');
 eq(cards.metricName('net_down_delta',{unit:'bytes',statistic:'delta'}),'网络接收增量','鸿蒙原始增量不冒充下行速率');
 eq(window.PerfMetricContract.androidRangeFields('net').map(item=>item[0]).join('/'),'下行/上行','Android 网络方向使用通用名称');
 for(const [system,keys,descriptor] of [
   ['iOS',['network.process_rx_bytes','network.process_tx_bytes'],{unit:'KB/s',statistic:'counter_rate'}],
   ['鸿蒙',['net_down_delta','net_up_delta'],{unit:'bytes/s',statistic:'native_rate'}]
 ]){
   eq(keys.map(key=>cards.metricName(key,descriptor)).join('/'),'下行/上行',system+' 网络速率使用通用方向名');
 }
 eq(JSON.stringify(cards.data([{time:0,values:{'network.process_rx_bytes':0},observation_mode:'metric_update'},
   {time:1,values:{fps:60},observation_mode:'metric_update'}],'network.process_rx_bytes',0,'s')),JSON.stringify([[0,0]]),'网络有效0保留且不被FPS事件插入缺失');
}

{
 const key='network.process_rx_bytes',desc={[key]:{unit:'bytes',statistic:'cumulative_counter'},'io.process_disk_read_bytes':{},'memory.resident_shared_bytes':{}};
 const raw=[0,1024,32,32,2048,null,3000,4024].map((v,i)=>({time:[0,1000,2000,3000,9000,10000,11000,12000][i],values:{[key]:v}}));
 const view=window.PerfPlatformCards.iosChartData(desc,raw,'ms');
 eq(JSON.stringify(view.points.map(p=>p.values[key])),JSON.stringify([null,1,null,0,null,null,null,1]),'进程速率对计数重置、空值及长间隔断线');
 eq(Object.keys(view.desc).join(),key,'iOS精简只影响展示');
 eq(raw[1].values[key],1024,'报告原始字节保持不变');
}
{
 const desc={fps:{scope:'display',source:'pymobiledevice3.graphics.CoreAnimationFramesPerSecond'},
   'fps.object_test':{scope:'process',unit:'fps'},'gpu.utilization':{scope:'device',unit:'%'},
   other:{scope:'display',source:'another_source'}};
 const view=window.PerfPlatformCards.iosChartData(desc,[],'s');
 eq(view.desc.fps,undefined,'常规iOS看板移除旧CoreAnimation FPS');
 eq(Object.keys(view.desc).length,3,'保留应用FPS、GPU和其他来源');
 eq(!!desc.fps,true,'原始描述不被展示过滤修改');
 eq(deviceInfoLines({ram_total_bytes:null,ram_nominal_gb:8},null)[0].value,'8G','设备栏简洁显示容量');
 eq(deviceInfoLines({ram_total_bytes:4*1073741824,ram_nominal_gb:8},null)[0].value,'8G','设备栏使用标称容量而非内核容量');
}
{
 const cards=window.PerfPlatformCards;
 const items=cards.summaryItems({'fps.object_fixture':{unit:'fps',scope:'process'}},[{time:0,values:{'fps.object_fixture':90}},{time:1,values:{'fps.object_fixture':120}}]);
 eq(items.some(x=>x.label.includes('P95')),false,'窗口FPS不能生成窗内P95');
}
{
 const click=window.PerfCharts.pinClickTarget;
 eq(click(null,0),0,'首个观测点也可锁定');
 eq(click(0,12),12,'锁定后点击另一个观测点直接换点');
 eq(click(12,12),null,'再次点击同一观测点解除锁定');
}
// Platform labels share the plot origin; retained windows never rebase labels.
{
 const f=window.PerfPlatformCards.labelRows;
 eq(f([{time:8000000000},{time:9000000000}],7000000000,'ns').map(p=>p.t_ms).join(','),'1000,2000','纳秒时间轴转换为标签毫秒');
 eq(f([{time:9000},{time:8000}],7000,'ms').map(p=>p.t_ms).join(','),'1000,2000','乱序指标点按时间排序');
 eq(f([{time:120}],0,'s')[0].t_ms,120000,'实时截窗保留原始时间原点');
 eq(f([{time:5}],0,'ticks').length,0,'未知时钟单位不制造标签时间');
}
{
 const html=window.PerfCharts.axisTooltipHtml([{name:'FPS P95（逐窗）',missingLabel:'缺测：未取得窗内帧分布',color:'#ffab40',data:[[101,null]]}],[{dataIndex:0,value:[101,90],axisValue:101}]);
 eq(html.includes('缺测：未取得窗内帧分布'),true,'缺少窗内输入时P95预览明确缺测');
 eq(html.includes('0.00'),false,'缺测P95不绘制为零或复制FPS');
}
{
  const handlers=new Map();
  const doc={documentElement:{clientHeight:600},
    addEventListener(k,fn){handlers.set(k,fn);},
    removeEventListener(k,fn){if(handlers.get(k)===fn)handlers.delete(k);},
    createElement(){return {attrs:{},setAttribute(k,v){this.attrs[k]=v;},contains(t){return t===this;},
      getBoundingClientRect(){return {top:300,bottom:316};},style:{setProperty(){}},classList:{toggle(){}},
      focus(){doc.activeElement=this;}};}};
  const root={ownerDocument:doc,children:[],appendChild(e){this.children.push(e);}};
  const close=window.PerfMetricHelp.mount(root,'android','history');
  const [button,card]=root.children;
  eq(card.innerHTML.includes('严格超过 125 ms') && card.innerHTML.includes('全部有效呈现间隔'),true,'Android 帮助说明 BigJank 阈值及 Stutter 分母');
  eq(button.type,'button','问号支持原生 Enter 和空格激活');
  eq(card.inert,true,'关闭的问号说明不参与焦点导航');
  button.onclick();handlers.get('pointerdown')({target:card});
  eq(button.attrs['aria-expanded'],'true','问号说明内点击不收起');
  button.onclick();button.onclick();
  eq(handlers.size,3,'快速开关后每种关闭事件仅注册一次');
  handlers.get('pointerdown')({target:{}});
  eq(button.attrs['aria-expanded'],'false','问号说明点击空白处收起');
  button.onclick();handlers.get('keydown')({key:'Escape',preventDefault(){},stopPropagation(){}});
  eq(doc.activeElement,button,'Escape 收起问号说明并将键盘焦点还给按钮');
  button.onclick();close();
  eq(handlers.size,0,'退出图表时释放浮层监听');
  eq(card.innerHTML.includes('SurfaceFlinger')&&card.innerHTML.includes('新鲜度'),true,'Android 帮助保留来源和新旧报告统计差异');
}
{
  const state={platform_capture_route:'ios_continuous',platform_capture_window:{mode:'manual'},platform_samples:120,running:true};
  eq(window.PerfProcessObservation.state(state).includes('点击停止结束采集'),true,'手动采集状态不显示定时结束');
  eq(window.PerfProcessObservation.state({...state,phase:'saving',running:false}),'正在停止并保存 · 已保存 120 个样本','手动停止等待归档');
  eq(window.PerfProcessObservation.state({...state,running:false,platform_terminal_status:'cancelled'}),'多指标连续采集已停止 · 已保存 120 个样本','手动停止保留样本计数');
}
{
  const key='jank.coreprofile_system_graphics', big='jank.coreprofile_system_graphics_big', ratio='stutter.coreprofile_system_graphics';
  const descriptor=(unit,label,summary)=>({value:0,unit,view:{version:1,label,group:'帧指标',color:'#55c9ed',summary}});
  const d={[key]:descriptor('count','Jank',['sum']),[big]:descriptor('count','BigJank',['sum']),[ratio]:descriptor('ratio','Stutter',['weighted_mean'])};
  const totals={[key]:{count:20,sum:12},[big]:{count:20,sum:3},[ratio]:{count:20,weighted_sum:2,weight:100,positive_count:7,missing_weights:false}};
  const cards=window.PerfPlatformCards, view=cards.overviewItems(d,[{values:{[key]:0}}],[],false,totals);
  eq(view[0].value,'12','实时累计不受绘图窗口只剩0影响');
  eq(view[1].value,'3','BigJank独立显示，不与Jank相加');
  eq(view[2].value,'2','累计Stutter按总权重显示百分比');
  eq(view[2].eventCount,7,'卡顿高亮按新正值窗口，不要求累计比例上升');
  eq(cards.overviewItems(d,[],[],false)[0].value,'—','缺少会话累计不伪装为0');
  eq(cards.overviewItems(d,[],[],false,{...totals,[ratio]:{...totals[ratio],missing_weights:true}})[2].value,'—','缺权重不伪造累计比例');
  eq(window.PerfCharts.eventDelta(undefined,12),0,'初始加载或刷新不闪烁旧卡顿');
  eq(window.PerfCharts.eventDelta(12,12),0,'重复状态不高亮或重复累计');
  eq(window.PerfCharts.eventDelta(12,13),1,'新增卡顿触发一次高亮');
  eq(window.PerfCharts.eventDelta(12,0),0,'重置不当作新卡顿');
}
{
  const summarize=window.PerfCharts.rangeStatsLine;
  const traffic=window.PerfCharts.networkSelectionLine;
  const packets=[{time:12,network_windows:{down:[10,4000000],up:[10,0]}}];
  eq(traffic(packets,10,1,0,2,false),'下行小计 4 MB　上行小计 0 MB　合计 4 MB','完整计数窗按原始字节累计');
  eq(traffic(packets,10,1,0.5,1.5,false),'下行小计 约 2 MB　上行小计 约 0 MB　合计 约 2 MB','选区切在窗内按重叠时长估算');
  eq(traffic(packets,10,1,2,3,false),'下行小计 —　上行小计 —　合计 —','仅接触边界不会将缺测当零');
  eq(summarize('Jank',[null,0,2,1],'次','sum'),'Jank　合计 3 次','区间事件累计忽略缺测');
  eq(summarize('Jank',[null],'次','sum'),'Jank　—','全缺区间不计作零');
  eq(summarize('FPS',[30,60],'fps','weighted_mean',[3,1]),'FPS　时长加权平均 37.5 fps　最高 60.0 fps　最低 30.0 fps','区间 FPS 遵循时长权重');
  eq(summarize('FPS',[0,60],'fps'),'FPS　平均 30.0 fps　最高 60.0 fps　最低 0.0 fps','合法零帧参与观测极值');
  eq(summarize('FPS',[30,60],'fps','weighted_mean',[1,null]),'FPS　时长加权平均 —　最高 60.0 fps　最低 30.0 fps','缺权重保留有效极值');
  eq(window.PerfPlatformCards.displayText(59.783,{unit:'fps'},'fps'),'59.8 fps','锁定帧率四舍五入到一位小数');
}
{
  function networkOption(down,up) {
    return window.PerfCharts.metricOption({series:[
      {name:'上行',rateDirection:'上行',color:'#f62',data:up},
      {name:'下行',rateDirection:'下行',color:'#4cd',data:down}]});
  }
  const network=networkOption([0,7000],[0,3]);
  eq(JSON.stringify(network.yAxis.map(a=>[a.name,a.position,a.axisLabel.color])),JSON.stringify([['下行 KB/s','left','#4cd'],['上行 KB/s','right','#f62']]),'双轴颜色和方向固定，轴名保持简洁');
  eq(JSON.stringify(network.grid), JSON.stringify(window.PerfCharts.metricOption({series:[]}).grid), '网络双轴与单轴图共用绘图区');
  eq(network.series.map(s=>s.yAxisIndex).join(','),'1,0','按方向绑定左右轴，不依赖图例顺序');
  for (const [down,up,ratio] of [[79,10,1],[80,10,2],[150,10,5],[299,10,5],[300,10,10],[3,7000,1/500]]) {
    const [left,right]=networkOption([0,down],[null,up]).yAxis;
    eq(left.max/right.max,ratio,'上下行峰值 '+down+'/'+up+' 的实际轴倍率');
    eq(left.min===0 && right.min===0 && left.max>=down && right.max>=up &&
      Math.abs(left.max/left.interval-right.max/right.interval)<1e-8,true,'零线和网格对齐且不裁掉任何方向的峰');
    const strongStep=down>=up ? left.interval : right.interval;
    eq([1,2,5].some(n=>Math.abs(Math.log10(strongStep/n)-Math.round(Math.log10(strongStep/n)))<1e-8),true,'主轴采用 1/2/5 × 10 的整数次方，弱侧间隔按倍率折算');
  }
  const inactive=networkOption([0,null],[null,0]);
  eq(inactive.yAxis.every(a=>a.min===0 && a.max===1 && a.interval===.2),true,'双向只有零或缺测时共用有效的 0–1 刻度');
  eq(JSON.stringify(inactive.series.map(s=>s.data)),'[[null,0],[0,null]]','线性刻度不填补缺测、不修改真实零值');
}
{
  const cards=window.PerfPlatformCards;
  const gameFps={unit:'fps',scope:'game_render_layer',source:'RenderService.wagame_buffer',
    statistic:'new_records_per_host_second',view:{version:1,label:'游戏图层观测 FPS',group:'帧率',color:'#4fc3f7',summary:[]}};
  const samples=[[0,3],[null,null],[60,1]].map(([value,seconds],index)=>({
    source_timestamp:{value:index+1,unit:'s'},metrics:{fps:{...gameFps,value,
      aggregation:seconds===null?undefined:{weight:seconds}}}
  }));
  const model=window.PerfReportModel.fromSamples(samples,{platform:'harmonyos'});
  const history=cards.overviewItems(model.descriptors,model.points,[],true);
  const means=history.filter(item=>item.key==='fps' && item.field==='weighted_mean');
  eq(means.length,1,'旧小游戏帧率视图只出一张时长加权均值卡');
  eq(means[0]?.label,'平均帧率（游戏图层）','顶部小游戏均值标明游戏图层归属');
  eq(means[0]?.value,'15.0','游戏图层有效零持续三秒、60帧一秒，缺测窗不计入分母');
  const noWeight=[{...model.points[0],weights:{}},...model.points.slice(1)];
  eq(cards.overviewItems(model.descriptors,noWeight,[],true).some(i=>i.key==='fps' &&
    (i.field==='mean'||i.field==='weighted_mean') && i.value!=='—'),false,'有效零帧缺时长时不能生成伪均值');
  const session={fps:{count:2,sum:60,weight:4,weighted_sum:60,missing_weights:false}};
  const latest=model.points.slice(-1);
  const live=cards.overviewItems(model.descriptors,latest,[],false,session);
  eq(live.some(i=>i.unit==='fps' && i.value==='60.0'),true,'实时顶部保留游戏图层的当前帧率');
  eq(live.filter(i=>i.label==='平均帧率（游戏图层）' && i.value==='15.0').length,1,'实时均值来自全会话累计，滚动窗口仅剩末尾60帧');
  eq(cards.overviewItems(model.descriptors,latest,[],false,{fps:{...session.fps,missing_weights:true}})
    .some(i=>i.label==='平均帧率（游戏图层）' && i.value!=='—'),false,'会话累计缺权重不能改用滚动均值');
  const ordinary={fps:{unit:'fps',scope:'unknown',source:'SP_daemon.fps',value:60}};
  eq(cards.overviewItems(ordinary,model.points,[],true).find(i=>i.key==='fps' && i.field==='mean')?.value,
    '30.0','普通鸿蒙 SmartPerf 帧率继续使用原有观测均值');
}
{
  const cards=window.PerfPlatformCards;
  const counts={'jank.game_frame_intervals':2,'jank.game_frame_intervals_big':0};
  const descriptors={},aggregates={};
  Object.keys(counts).forEach(function(key){
    descriptors[key]={unit:'count',scope:'game_render_layer',source:'perfcollect.harmony.game_frame_intervals',
      value:null,view:{version:1,label:key.endsWith('_big')?'BigJank':'Jank',group:'卡顿',color:'#cc6231',summary:['sum']}};
    aggregates[key]={sum:counts[key],count:1};
  });
  const live=cards.overviewItems(descriptors,[],[],false,aggregates);
  eq(JSON.stringify(live.map(i=>[i.key,i.value])),JSON.stringify(Object.entries(counts).map(([k,v])=>[k,String(v)])),
    '鸿蒙游戏层累计卡顿复用会话计数，保留真实零次');
  eq(cards.overviewItems(descriptors,[],[],false,{}).every(i=>i.value==='—'),true,'未收到可靠游戏帧间隔不显示为零次');
  for(const [source,scope,prefix] of [
    ['RenderService.wagame_buffer','game_render_layer','jank.game_frame_intervals'],
    ['SP_daemon.fps','unknown','jank.sp_frame_intervals']
  ]){
    const fps={unit:'fps',source,scope,value:60};
    const keys=[prefix,prefix+'_big'];
    const desc={fps,[prefix]:{...descriptors['jank.game_frame_intervals'],value:0}};
    const points=[{values:{fps:60,[prefix]:0},weights:{fps:1}}];
    const totals={[prefix]:{sum:0,count:1}};
    for(const history of [false,true]){
      const items=cards.overviewItems(desc,points,[],history,totals,'harmonyos');
      eq(JSON.stringify(items.filter(i=>keys.includes(i.key)).map(i=>[i.key,i.value,i.unit])),
        JSON.stringify(history?[[prefix,'0','次']]:[[prefix,'0','次'],[prefix+'_big','—','次']]),'鸿蒙 '+source+' 有效零保留，历史跳过缺失的 BigJank');
      const archived=cards.overviewItems({fps},points,[],history,{},'harmonyos').filter(i=>keys.includes(i.key));
      eq(archived.length=== (history?0:2) && archived.every(i=>i.value==='—'&&i.note==='无有效计数'),true,
        '旧鸿蒙 '+source+' 历史省略无有效计数的两项，实时可继续等数');
    }
  }
}
{
  const cards=window.PerfPlatformCards;
  for(const [platform,process,system,battery] of [
    ['harmonyos','cpu_process_pct','cpu_total_pct','therm_battery_c'],
    ['ios','cpu.process_percent_of_core','cpu.system_total_pct','temperature.battery_c']
  ]) {
    const other={[system]:{unit:'%',scope:'device',value:80},therm_soc_c:{unit:'C',value:70},
      therm_shell_front_c:{unit:'C',value:45},therm_shell_back_c:{unit:'C',value:43}};
    const chosen={[process]:{unit:'%',scope:platform==='harmonyos'?'wechat_host_process_unattributed':'process',value:12},
      [battery]:{unit:'C',scope:'device',value:32}};
    const descriptors={...other,...chosen};
    const points=[{time:0,values:Object.fromEntries(Object.entries(descriptors).map(([k,m])=>[k,m.value]))}];
    for(const history of [false,true]) {
      const mode=platform+(history?'历史':'实时');
      const items=cards.overviewItems(descriptors,points,[],history);
      const cpu=items.find(i=>i.key===process);
      eq(cpu?.value,'12',mode+'顶部CPU读取进程');
      if(platform==='harmonyos')eq(cpu?.label.includes('微信主进程'),true,mode+'顶部进程CPU保留微信宿主范围');
      eq(items.some(i=>i.key===battery && i.value==='32'),true,mode+'顶部温度读取电池');
      eq(JSON.stringify(items.filter(i=>i.key===battery).map(i=>i.label)),
        JSON.stringify([history?'平均温度':'温度']),mode+'只显示一个温度项目，电池名称保留给明细');
      const onlyOthers=cards.overviewItems(other,points,[],history);
      eq([...items,...onlyOthers].some(i=>Object.hasOwn(other,i.key)),false,mode+'整机CPU、SoC、机身不会进入顶部或充当替代源');
    }
    for(const key of Object.keys(other))eq(cards.data(points,key,0,'s')[0]?.[1],other[key].value,
      platform+' '+key+' 仍有独立可绘制的观测');
  }
}
// Three report adapters order by metric identity and keep genuine zeros.
{
  const pc=window.PerfCharts, previous=globalThis.document, el={};
  const single={target:'game',t_ms:1000,fps_windows:[{seq:1,data:{layer:'Surface#1',jank_total:1,jank_count:1}}],
    frame_intervals_ns:[160000000],fps_window_summary:{jank_count:1,jank_total:1}};
  const switched=pc.prepareRows([single,{event:'target_switch',to:'game',process_pattern:'second'}]);
  eq(pc.computeStats(switched.rows,switched.targetSwitched).big_jank_count,null,'同一包名切换进程时历史总览跳过 BigJank');
  eq(pc.computeStats(switched.rows,switched.targetSwitched).stutter_pct,null,'同一包名切换进程时历史总览跳过 Stutter');
  eq(pc.computeStats([single]).big_jank_count,1,'同一有效目标通过正式总览统计获得 BigJank');
  globalThis.document={getElementById:()=>el};
  try {
    const summaryKeys=()=>Array.from(el.innerHTML.matchAll(/data-metric="([^"]+)"/g),m=>m[1]).join(',');
    const all={fps_avg:58,fps_min_active:12,jank_count:0,big_jank_count:0,jank_avg:0,stutter_pct:0,frame_tails:{p95_ms:20,low1:10,low5:14},
      cpu_avg:4,pss_peak:200,pss_avg:120,temp_avg:35};
    pc.renderSummary('summary',all);
    eq(summaryKeys(),'fps,fps,jank,big_jank,stutter,frame_p95_ms,low1,low5,cpu_process_pct,mem_pss_kb,mem_pss_kb,therm_temp_c','Android 总览卡顿百分比只显示 Stutter');
    eq(el.innerHTML.includes('class="k">Stutter</div>'),true,'Android 总览 Stutter 只显示指标名');
    eq(el.innerHTML.includes('data-overview-resource'),false,'独立 HTML 不启用历史定格分组');
    const attrs=new Map();
    Object.assign(el,{closest:selector=>selector==='.history-ui'?{}:null,
      style:{setProperty:(name,value)=>attrs.set(name,value)},
      setAttribute:(name,value)=>attrs.set(name,value),removeAttribute:name=>attrs.delete(name)});
    pc.renderSummary('summary',all,{key:'fps',count:15,value:0,estimated:true});
    eq(attrs.get('data-overview-split'),'9','Android 完整历史总览第九项后分组');
    eq(attrs.get('--overview-resources'),'4','CPU、内存和温度按实际资源项计数');
    eq((el.innerHTML.match(/data-overview-resource/g)||[]).length,4,'历史总览标记资源项，不复制数据卡');
    eq(summaryKeys().split(',').slice(0,4).join(','),'fps,fps_cv,fps,jank','Android 历史波动率紧跟平均帧率，位于最低帧率前');
    eq(el.innerHTML.includes('帧率波动率</div><div class="v ">0.00<small> %</small>'),true,'稳定零波动保留两位小数');
    eq(el.innerHTML.includes('15 个有效秒窗 · 含按观测时长估算的窗口 · 样本较少'),true,'波动率悬停说明统计覆盖与短样本');
    pc.renderSummary('summary',{fps_avg:0,jank_count:0,frame_tails:{}});
    eq(summaryKeys(),'fps,jank','Android 跳过无有效观测的指标，保留零帧与零次卡顿');
    eq(attrs.has('data-overview-split'),false,'切到没有资源指标的报告时清除分行状态');
    pc.renderSummary('summary',{frame_tails:{},cpu_avg:23,temp_avg:0});
    eq(attrs.has('data-overview-split'),false,'没有帧率的报告不产生空的第一排');
    eq(attrs.get('--overview-frames'),'0','卡片数相同时也重新核对分组');
    pc.renderSummary('summary',{frame_tails:{}});
    eq(el.hidden && el.innerHTML==='',true,'Android 总览全缺不展示空条');
  } finally { globalThis.document=previous; }
  for(const [platform,jank,cpu,mem,temp] of [
    ['ios','jank.coreprofile_system_graphics','cpu.process_percent_of_core','memory.phys_footprint_bytes','temperature.battery_c'],
    ['harmonyos','jank.game_frame_intervals','cpu_process_pct','mem_pss_kb','therm_battery_c']
  ]) {
    const registered=(unit,label,summary)=>({unit,view:{version:1,label,group:'图表',color:'#33aacc',summary}});
    const fps=platform==='ios'?'fps.coreprofile_system_graphics':'fps';
    const descriptors={[temp]:{unit:'C'},[mem]:{unit:'bytes'},[cpu]:{unit:'%'},[jank+'_big']:registered('count','任意旧标签',['sum']),
      [jank]:registered('count','卡顿',['sum']),[fps]:registered('fps','平均帧率',['weighted_mean'])};
    const points=[{values:Object.fromEntries(Object.keys(descriptors).map(key=>[key,0])),weights:{[fps]:1},frame_intervals_ns:Array(100).fill(16666667)}];
    const ordered=[fps,jank,jank+'_big','frame_p95_ms','low1','low5',cpu,mem,mem,temp];
    for(const entries of [Object.entries(descriptors),Object.entries(descriptors).reverse()]) {
      const items=window.PerfPlatformCards.overviewItems(Object.fromEntries(entries),points,[],true,null,platform);
      eq(items.map(i=>i.key).join(','),ordered.join(','),platform+' 旧报告字段顺序与名称不影响总览排序');
      eq(items.filter(i=>i.key===mem).map(i=>i.field).join(','),'max,mean',platform+' 内存峰值优先');
    }
    eq(window.PerfPlatformCards.overviewItems(descriptors,[],[],true,null,platform).length,0,platform+' 总览全缺时不补空项');
    const withCv=history=>window.PerfPlatformCards.overviewItems(descriptors,points,[],history,null,platform,null,
      {key:fps,value:3.456,count:31});
    eq(withCv(true)[1]?.key,'fps_cv',platform+' 历史总览第二项为帧率波动率');
    eq(withCv(false).some(item=>item.key==='fps_cv'),false,platform+' 实时总览不加波动率');
    const recorded={};
    const box={closest:()=>true,children:[],style:{setProperty:(key,value)=>recorded[key]=value},
      setAttribute:(key,value)=>recorded[key]=value};
    pc.renderSummaryCards(box,withCv(true),platform);
    eq(recorded['data-overview-split'],String(withCv(true).length-4),platform+' 仅使用实际存在的帧指标分组');
    eq(recorded['--overview-resources'],'4',platform+' 各端资源字段遵循相同布局');
  }
}
// CV uses raw observations. Grouping, source clocks and zero-frame semantics
// must not depend on display carry, drawing resolution or number of polls.
{
  const {androidFpsCv,platformFpsCv}=window.PerfReportModel;
  const core='fps.coreprofile_system_graphics';
  const point=(time,fps,weight=1)=>({time,values:{fps},weights:{fps:weight}});
  const cv=points=>platformFpsCv(points,'fps','s',[]);
  const values=(...rates)=>rates.map((v,i)=>point(i,v));
  const android=(...rates)=>androidFpsCv({rows:rates.map((fps,i)=>({t_ms:i*500,fps:{fps}}))});
  eq(cv(values(60,30)).value.toFixed(2),'33.33','CV 用总体标准差，与逐秒分布一致');
  eq(cv(values(120,60)).value,cv(values(60,30)).value,'CV 与硬件帧率档位无关');
  eq(cv(values(60,60)).value,0,'整场平稳保留 0%');
  eq(cv(values(0,0)),null,'均值为零时不展示 CV');
  eq(cv(values(60)),null,'不足两个有效秒窗不记完美稳定');
  eq(cv(values(60,0)).value,100,'加载等确认零帧计入波动');
  eq(cv(values(60,null,60)).value,0,'缺帧读数不补零');
  eq(cv([point(0,60),{...point(1,0),held:new Set(['fps'])},point(2,60)]).value,0,'绘图沿用的零值不参与 CV');
  eq(cv([point(0,60),{...point(1,0),fps_reason:'target_background'},point(2,60)]).value,0,'明确切后台且无有效观测时不计零');
  eq(cv([point(0,60),point(0,0),point(1,60)]).count,2,'同一时刻不重复计数');
  eq(cv([point(0,30,.5),{time:.1,values:{cpu:60}},point(.5,90,.5),point(1,60)]).value,0,'异步 CPU 不切断 FPS，半秒窗合为一秒');
  eq(cv([point(0,60,.5),point(1,null),point(2,0,.5),point(3,60)]),null,'缺口两侧的半秒不拼接');
  eq(cv([point(0,60,.5),{...point(2,0,.5),round_gap:{}},point(3,60)]),null,'链路断档重建秒窗');
  eq(cv([point(0,60,.5),point(.5,0,1.5)]).value,100,'原生观测按覆盖时长拆分到不重叠秒窗');
  eq(cv([point(0,60,3),point(3,30,3)]).value.toFixed(2),'33.33','多秒原生窗口按时长合入总体方差');
  const resumed=cv([{...point(1,60),frame_intervals_ns:Array(60).fill(16666667)},
    {...point(4,1/3),frame_intervals_ns:[3e9]}]);
  eq(resumed.count,4,'长帧覆盖的完整静止秒不会被当成缺测');
  const ios=[1,2].map(time=>({time,values:{fps:30,[core]:time*30},weights:{[core]:1e9}}));
  eq(platformFpsCv(ios,core,'s',[]).value.toFixed(2),'33.33','CoreProfile 纳秒窗不与 CoreAnimation 参考值混算');
  eq(platformFpsCv(ios,core,'s',[core]),null,'帧源口径发生变化不混算');
  eq(android(60,60,60,30,30).value,cv(values(60,30)).value,'Android 2 Hz 与 1 Hz 的同一秒级分布结果相同');
  eq(android(60,60,60,0,0).value,100,'Android 零帧有实测时长，参与统计');
  const row=(seq,fps,ns=[],extra={})=>({fps_windows:[{seq,sampled_t_ms:seq*500,
    data:{fps,layer:'game#1',jank_total:ns.length,...extra}}],frame_intervals_ns:ns});
  const fast=Array(30).fill(16666666);fast[29]+=20;
  const slow=Array(15).fill(33333333);slow[14]+=5;
  const start=row(1,60,[...slow,...slow,...slow,...slow]),a=row(2,60,fast),b=row(3,60,fast);
  const packed={fps_windows:[...row(4,60,slow).fps_windows,...row(5,60,slow).fps_windows],
    frame_intervals_ns:[...slow,...slow]};
  const mix=[start,a,b,{fps:{fps:0},metric_meta:{fps:{is_reused:true}},t_ms:1650},b,packed];
  const exact=androidFpsCv({rows:mix});
  eq(exact.count,2,'Android 首轮旧环、复用快照和重复序号排除');
  eq(exact.value.toFixed(2),'33.33','滚动 FPS 恒定时仍可从同批新增帧还原 60 / 30');
  eq(exact.estimated,false,'逐帧可用时无需回退');
  eq(androidFpsCv({rows:mix,targetSwitched:true}),null,'切换采集目标不出混合波动率');
  const stop=androidFpsCv({rows:[start,a,b,row(4,0),row(5,0),row(6,60,[1500000000])]});
  eq(stop.count,2,'恢复后的第一条长间隔不重复计算静止时间');
  eq(stop.value,100,'上一秒停顿仅记一次零帧');
  eq(androidFpsCv({rows:[start,a,b,row(4,0,[],{error:'layer_changed_during_query'}),row(5,0)]}),
    null,'图层变化未观测到帧时不构造第二个有效秒窗');
}
// 同口径的对比表必须跟随总览实际项增减。用正式选源和排序函数构造两侧输入。
{
  const source=fs.readFileSync(path.join(__dirname,'../../web/assets/history/report.js'),'utf8');
  const compare=new Function('window',source.slice(source.indexOf('  function comparisonMetrics('),
    source.indexOf('  function createComparison('))+';return comparisonMetrics;')(window);
  const metrics=(a,b)=>compare(a,b).slice(0,2).flatMap(group=>group[1]);
  const cv=(a,b)=>metrics(a,b).find(row=>row.key==='fps_cv');
  const tails={p95_ms:20,low1:15,low5:23};
  const stats={fps_avg:55,fps_min_active:20,jank_count:2,big_jank_count:0,stutter_pct:1.23,
    frame_tails:tails,cpu_avg:12,pss_peak:510,pss_avg:456.78,temp_avg:36};
  const android={platform:'android',androidSamples:true,
    items:window.PerfCharts.androidReportItems(stats,{key:'fps',value:0,count:120})};
  function sample(platform) {
    const ios=platform==='ios', key=ios?'fps.coreprofile_system_graphics':'fps';
    const metric={unit:'fps',view:{version:1,label:'帧率',group:'帧',color:'#cc6231',summary:['weighted_mean']}};
    const descriptors={[key]:metric, [ios?'memory.phys_footprint_bytes':'mem_pss_kb']:{unit:ios?'bytes':'KB'}};
    const points=[30,60].map((fps,time)=>({time,values:{[key]:fps,[Object.keys(descriptors)[1]]:2048},
      weights:{[key]:ios?1e9:1}}));
    return {platform,items:window.PerfPlatformCards.historyItems(platform,{descriptors,points,unit:'s',changed:[]},tails)};
  }
  const ios=sample('ios'), harmony=sample('harmonyos');
  for(const a of [android,ios,harmony]){
    const b={...a,items:[...a.items]};
    const rows=metrics(a,b);
    const id=item=>item.key==='fps_cv'?item.key:item.key+':'+item.field;
    eq(rows.map(row=>row.key).join(','),a.items.map(id).join(','),a.platform+' 同口径对比项和总览逐项同序');
    eq(rows[1].values[0],a===android?0:33.33,a.platform+' 波动率与总览读数一致，保留有效零值');
    eq(rows[1].unit+'|'+rows[1].digits+'|'+rows[1].better,'%|2|-1',a.platform+' 百分比保留两位且越低越稳');
    const noCv={...a,items:a.items.filter(item=>item.key!=='fps_cv')};
    eq(cv(noCv,a).values[0],null,a.platform+' 对比单侧没有波动率不填零');
    eq(cv(noCv,noCv),undefined,a.platform+' 两侧都没有波动率时不留空行');
    const extra={key:'memory.test',label:'新增总览项',field:'mean',unit:'MB',numericValue:98};
    const expanded={...a,items:[...a.items,extra]};
    eq(metrics(expanded,expanded).length,rows.length+1,a.platform+' 新增总览项直接进入对比');
    eq(metrics(a,b).some(row=>row.label===extra.label),false,a.platform+' 移除总览项不残留对比行');
  }
  eq(metrics(android,android).find(m=>m.key==='mem_pss_kb:mean').values[0],456.8,'安卓平均内存与峰值分别对比');
  eq(metrics(android,ios).map(row=>row.key).join(','),'fps_cv,frame_p95_ms:p95,low1:low1,low5:low5','跨端只比较统一秒窗与帧尾统计');
  eq(cv(ios,harmony).values.join(','),'33.33,33.33','iOS 和鸿蒙按相同秒窗比较');
  const other={...ios,items:ios.items.map(i=>i.key==='fps_cv'?{...i,signature:'other source'}:i)};
  eq(cv(ios,other),undefined,'同系统不同帧源不强行对比');
}
// Report cards and legends name the same statistics at different levels of detail.
{
  const cards=window.PerfPlatformCards, key='stutter.coreprofile_system_graphics', fps='fps.coreprofile_system_graphics';
  const metric=(unit,label)=>({unit,view:{version:1,label,group:'帧',color:'#cc6231',summary:['weighted_mean']}});
  const descriptors={[key]:metric('ratio','旧标签'),[fps]:metric('fps','帧率')};
  const points=[{values:{[key]:0.1,[fps]:60},weights:{[key]:1,[fps]:1}},{values:{[key]:0,[fps]:30},weights:{[key]:3,[fps]:3}}];
  const items=cards.reportSummaryItems(descriptors,points,[]);
  eq(items.find(i=>i.key===key)?.label,'Stutter','iOS 总览使用简洁 Stutter 标题');
  eq(items.find(i=>i.key===key)?.value,'2.50','iOS 总览保留未取整的原生时长权重');
  eq(items.find(i=>i.key===fps)?.label,'平均帧率','iOS 帧率总览与其他端同名，不重复加权说明');
  eq(cards.summaryItems(descriptors,points,[]).find(i=>i.key===key)?.label,'Stutter · 时长加权平均','iOS 图表统计说明保留时长加权平均');
  const harmony=cards.reportSummaryItems({},[],[],{harmonyStutter:{source:'smartperf',jankCount:3,bigJankCount:1,stutterPct:2.184}});
  eq(harmony.map(i=>i.label).join(','),'Jank · 合计,BigJank · 合计,Stutter','鸿蒙旧原档完整间隔能够生成三项总览');
  eq(harmony.at(-1).value,'2.18','鸿蒙卡片以百分比显示两位且比较保留原精度');
  eq(cards.reportSummaryItems({},[],[],{harmonyStutter:null}).length,0,'鸿蒙缺乏证据时省略时长占比');
}
{
  // The capture timeline uses elapsed time independently of platform cadence.
  const android = [0, 895999, 896000, 1196000].map(t_ms => ({t_ms}));
  eq(window.PerfCharts.recentLivePoints(android,'t_ms','ms')[0].t_ms,896000,'Android 实时窗口左边界包含等时采样');
  for (const [platform,unit,scale] of [['ios','ns',1e9],['harmonyos','ms',1000]]) {
    const origin=27*3600*scale;
    const points=[0,895,896,1196].map(t=>({time:origin+t*scale}));
    const status={platform,platform_series:points,platform_origin:origin,platform_time_unit:unit};
    const model=window.PerfReportModel.fromLive(status);
    eq(model.points.length,2,platform+' 停止和采集中使用同一最近窗口');
    eq(model.points[0].time-model.origin,896*scale,platform+' 窗口裁剪仍沿用会话时间原点');
    eq(points.length,4,platform+' 实时裁剪保留原数据');
  }
}
Promise.all(actionChecks).then(() => {
  if (failures.length) {
    console.error(`[x] 断言失败 ${failures.length} 条（通过 ${passed}）：`);
    failures.forEach((f) => console.error('    - ' + f));
    process.exit(1);
  }
  console.log(`[+] 全部断言通过（${passed} 条）`);
});

// SmartPerf display conversion preserves raw report values and other platforms.
{
  const cards=window.PerfPlatformCards;
  const d={mem_pss_kb:{unit:'kB',source:'SP_daemon.pss',value:2048}};
  const points=[{values:{mem_pss_kb:2048}},{values:{mem_pss_kb:4096}}];
  const items=cards.summaryItems(d,points,[]);
  eq(items.find(x=>x.label==='平均内存（PSS）').value,'3','SmartPerf内存按1024显示MB');
  eq(items.find(x=>x.label==='平均内存（PSS）').unit,'MB','SmartPerf历史与实时共用MB');
  eq(cards.overviewItems(d,points,[],false)[0].value,'2','SmartPerf实时内存转换MB');
  eq(points[0].values.mem_pss_kb,2048,'显示换算不修改原始导出值');
}

{
 const state=window.PerfProcessObservation.state;
 eq(state({platform_capture_route:'app_recording',running:true,platform_samples:65,platform_capture_window:{mode:'manual'}}).includes('点击停止'),true,'鸿蒙手动录制超过60点仍显示手动停止');
 eq(state({platform_capture_route:'app_recording',running:false,platform_terminal_status:'cancelled',platform_samples:65,platform_capture_window:{mode:'manual'}}).includes('已停止'),true,'鸿蒙手动停止不显示短测自动结束');
}

{
 const c=window.PerfPlatformCards;
 const mem={unit:'kB',source:'SP_daemon.memAvailable'};
 eq(c.displayText(512*1024,mem),'512 MB','系统内存小于1GB保留MB');
 eq(c.displayText(1024*1024,mem),'1 GB','系统内存到1GB转换');
 eq(c.displayText(null,mem),'—','系统内存缺数不补零');
 eq(c.displayText(2048,{unit:'bytes/s',statistic:'native_rate',source:'SP_daemon.networkDown'}),'2 KB/s','网络原生速率只换算单位');
 const down={unit:'bytes/s',statistic:'native_rate',source:'SP_daemon.networkDown',value:0};
 const up={...down,source:'SP_daemon.networkUp',value:2048};
 const network={net_down_delta:down,net_up_delta:up};
 eq(c.overviewItems(network,[],[],false)[0].label,'网络下行','独立实时总览保留网络上下文');
 eq(c.overviewItems(network,[],[],false).map(item=>item.key+'='+item.value).join(','),'net_down_delta=0','实时总览只列下行，保留有效零');
 const view={version:1,label:'上行',group:'网络流量',color:'#fc6790',summary:['mean']};
 eq(c.overviewItems({net_up_delta:{...up,view}},[{values:{net_up_delta:2048}}],[],false).length,0,'只有上行的旧描述也不回填实时总览');
 eq(c.displayText(897000000,{unit:'Hz',source:'SP_daemon.gpuFrequency'}),'897 MHz','GPU频率换算MHz');
 eq(c.displayText(60,{unit:'Hz',source:'SP_daemon.refreshrate'}),'60 Hz','不改变刷新率单位');
 eq(c.metricName('fps',{scope:'unknown'}),'FPS','FPS口径移入帮助说明');
}

{
 const info=window.PerfCharts.deviceInfoLines;
 const d={ram_total_bytes:null};
 const m={sys_mem_total_kb:{unit:'kB',scope:'device',source:'SP_daemon.memTotal',value:8*1024*1024}};
 eq(info(d,null,m).some(x=>x.label==='运行内存'),false,'内核总内存不能冒充厂商标称');
 eq(d.ram_total_bytes,null,'内存展示不修改原始设备证据');
 eq(info({ram_total_bytes:7978528768}).some(x=>x.label==='运行内存'),false,'仅凭系统可见字节数不推算物理运存');
 eq(info(d,null,{sys_mem_total_kb:{...m.sys_mem_total_kb,source:'unknown'}}).some(x=>x.label==='运行内存'),false,'未知来源不冒充设备运存');
}


// Android BigJank and Stutter use only the projected SurfaceFlinger windows.
{
  const summarize = window.PerfCharts.androidJankDurations;
  const layer = 'SurfaceView[com.tencent.mm/com.tencent.mm.plugin.appbrand.ui.AppBrandUI1](BLAST)#42';
  const ns = ms => ms * 1000000;
  const short = (seq, total, count, extra = {}) => ({
    seq, data: {layer, jank_total: total, jank_count: count, ...extra},
  });
  const sample = (windows, intervals, extra = {}) => ({
    target: 'com.tencent.mm', fps_windows: windows,
    ...(intervals === undefined ? {} : {frame_intervals_ns: intervals}), ...extra,
  });
  function expected(rows, big, pct, name) {
    const result = summarize(rows);
    eq(result.bigJankCount, big, name + ' BigJank');
    eq(result.stutterPct === null || pct === null ? result.stutterPct : Math.abs(result.stutterPct - pct) < 1e-9,
       pct === null ? null : true, name + ' Stutter');
  }

  const weighted = [sample(
    [short(1, 3, 2), short(2, 2, 0), short(3, 1, 1), short(4, 0, 0, {fps: 0})],
    [50, 125, 130, 150, 140, 25].map(ns),
  )];
  const initial = JSON.stringify(weighted);
  expected(weighted, 1, 280 / 620 * 100, '按窗选取原 Jank 并累计时长，125ms 不进 BigJank');
  eq(JSON.stringify(weighted), initial, 'Android 卡顿统计保留原始间隔顺序');
  const timeline = window.PerfCharts.androidFrameWindows;
  const observed = sample([
    {...short(1, 3, 2, {fps:50}), sampled_t_ms:500},
    {...short(2, 2, 0, {fps:60}), sampled_t_ms:1000},
    {...short(4, 1, 1, {fps:40}), sampled_t_ms:2000},
  ], [16, 125, 156, 16, 16, 200].map(ns), {t_ms:2100});
  const summarizePoints = rows => timeline(rows).map(p=>[p.time,p.fps,p.jank,p.big]);
  eq(JSON.stringify(summarizePoints([observed,observed])),JSON.stringify([
    [0.5,50,2,1],[1,60,0,0],[1.5,null,null,null],[2,40,1,1],
  ]),'Android 图按短窗时钟计数；同窗重投仅一次，丢窗保留单独缺口');
  eq(JSON.stringify(summarizePoints([{t_ms:1000,fps:{fps:0,jank_rate:0}}])),
    '[[1,0,null,null]]','Android 旧报告的零帧率与缺少事件计数分别保留');
  eq(JSON.stringify(summarizePoints([sample([
    {...short(1,3,2,{fps:36,source:'gfxinfo'}),sampled_t_ms:1000},
  ],[16,110,140].map(ns),{t_ms:1100})])), '[[1,36,2,null]]',
    'Android gfxinfo 提供的总数可用，BigJank 分级仍然未知');
  expected([sample([short(1, 2, 0)], [ns(12), ns(16)])], 0, 0, '有效间隔没有卡顿');
  expected([sample([short(1, 1, 1, {source: 'surfaceflinger_latency'})], [ns(126)]),
    sample([{seq: 3, data: {error: 'no_layer', fps: null}}], undefined, {fps_windows_dropped: 1})],
    1, 100, '无观测和序号缺口不拼接虚构时长');
  expected([sample([short(1, 0, 0, {fps: 0})])], null, null, '纯静止不提供分母');
  expected([], null, null, '空报告缺数');

  const healthy = sample([short(1, 2, 1)], [ns(16), ns(140)]);
  const badRows = [
    ['原计数有值但间隔缺失', [healthy, sample([short(2, 1, 1)])]],
    ['间隔数量过多', [sample([short(1, 1, 1)], [ns(16), ns(140)])]],
    ['间隔含非正或非安全整数', [sample([short(1, 2, 1)], [0, Number.MAX_SAFE_INTEGER + 1])]],
    ['间隔边界等时长使计数不可判定', [sample([short(1, 2, 1)], [ns(130), ns(130)])]],
    ['卡顿计数超出窗口', [sample([short(1, 1, 2)], [ns(160)])]],
    ['非整数计数', [sample([short(1, 1, 0.5)], [ns(160)])]],
    ['gfxinfo 帧数不能参与 SF 总览', [healthy, sample([short(2, 1, 0, {source: 'gfxinfo'})])]],
    ['旧 GFXINFO 层不能作为 SF', [healthy, sample([short(2, 0, 0, {layer: 'GFXINFO:game#42', fps: 60})])]],
    ['其它帧源活跃不能汇混', [healthy, sample([short(2, 0, 0, {source: 'other', fps: 60})])]],
    ['坏的活动值不能视为无观测', [healthy, sample([short(2, 0, 0, {fps: NaN})])]],
    ['无完整图层的间隔不可验证', [sample([short(1, 1, 1, {layer: 'SurfaceView[game]'})], [ns(140)])]],
    ['重复短窗序号', [healthy, healthy]],
    ['同一行出现其它目标代次', [sample([{...short(1, 1, 1), target_generation: 3}],
      [ns(140)], {target_generation: 2})]],
    ['多个采集目标', [healthy, sample([short(2, 1, 1)], [ns(140)], {target: 'other.app'})]],
    ['原始事件提供切换证据', [healthy, {event: 'target_switch', to: 'com.tencent.mm'}]],
    ['旧汇总禁止反推', [healthy, {fps_window_summary: {jank_total: 3, jank_count: 1}}]],
  ];
  for (const [label, rows] of badRows) expected(rows, null, null, label);
  expected([healthy, {
    fps: {jank_total: 2, jank_count: 1, fps: 60}, metric_meta: {fps: {is_reused: true}},
  }], 1, 140 / 156 * 100, '无短窗的复用 FPS 不重复计数');
}

// Harmony Stutter measures verified frame time across the full report.
{
  const summarize=window.PerfPlatformCards.harmonyReportStutter;
  const gameKeys=['jank.game_frame_intervals','jank.game_frame_intervals_big'];
  const smartKeys=['jank.sp_frame_intervals','jank.sp_frame_intervals_big'];
  const ns=ms=>ms*1000000;
  function sample(kind,time,values,counts=[],target={app_id:'example.game',process_id:12}) {
    const game=kind==='game';
    const metrics={fps:{unit:'fps',scope:game?'game_render_layer':'unknown',
      source:game?'RenderService.wagame_buffer':'SP_daemon.fps',value:60}};
    counts.forEach((value,i)=>{metrics[(game?gameKeys:smartKeys)[i]]={value};});
    const row={metrics,target,source_timestamp:{value:time,unit:'ms',clock_domain:'SP_daemon_timestamp_epoch_unverified'}};
    if(values!==undefined){
      row.frame_intervals_ns=values;
      if(game)row.frame_interval_observation={source:'RenderService.wagame_buffer.presentTime',scope:'game_render_layer',
        source_timestamp:{value:ns(time+1000),unit:'ns',clock_domain:'RenderService_present'},
        window_duration_ns:ns(100),window_end_host_monotonic_ns:ns(time+5000),
        layer:{name:'exampleSurface',node_id:1,layer_id:2},buffer_queue_id:'17'};
      else metrics.frame_intervals_ns={value:values,raw:values.join(';;'),unit:'ns',source:'SP_daemon.fpsJitters'};
    }
    return row;
  }
  const report=(rows,changed=[])=>summarize(rows,rows.map(row=>({
    time:row.source_timestamp.value,frame_intervals_ns:row.frame_intervals_ns,
  })),changed);
  function expected(rows,kind,janks,big,pct,label,changed=[]) {
    const got=report(rows,changed);
    eq(got?.source,kind,label+' 来源');
    eq(got?.jankCount,janks,label+' Jank');
    eq(got?.bigJankCount,big,label+' BigJank');
    eq(typeof got?.stutterPct==='number'&&Math.abs(got.stutterPct-pct)<1e-9,true,label+' Stutter');
  }
  const first=sample('game',100,[99.999999,100,299.999999,300].map(ns),[3,1]);
  const second=sample('game',200,[ns(16)]);
  const inputs=[first,second];
  const before=JSON.stringify(inputs);
  expected(inputs,'game',3,1,(100+299.999999+300)/(99.999999+100+299.999999+300+16)*100,'固定阈值含等值，以真实间隔时长加权');
  eq(JSON.stringify(inputs),before,'鸿蒙卡顿统计保留输入');
  const ordinary=sample('smartperf',100,[ns(16),ns(14)]);
  expected([ordinary],'smartperf',0,0,0,'旧 SmartPerf 可回算有效零');
  const missingSmartFps=sample('smartperf',110,[ns(100)],[1,0]);
  delete missingSmartFps.metrics.fps;
  const zeroSmartFps=sample('smartperf',120,[ns(300)],[1,1]);
  zeroSmartFps.metrics.fps.value=0;
  expected([missingSmartFps,zeroSmartFps],'smartperf',2,1,100,
    'SmartPerf 独立帧间隔保留缺失或零 FPS 的有效计数',['fps']);
  const unusableSmart=sample('smartperf',180);
  unusableSmart.metrics.frame_intervals_ns={source:'SP_daemon.fpsJitters',unit:'ns',value:null,reason_code:'unknown_na'};
  expected([ordinary,unusableSmart],'smartperf',0,0,0,'缺少有效间隔和计数的 SmartPerf 窗跳过');
  const resources={metrics:{mem_pss_kb:{value:1}},target:{app_id:'other.app'},source_timestamp:{value:120}};
  const waiting=sample('game',150);
  waiting.metrics.fps={...waiting.metrics.fps,value:null,reason_code:'waiting_for_window'};
  const staticWindow=sample('game',180);
  staticWindow.metrics.fps.value=0;
  const recoveredWithoutTail=sample('game',190);
  const movedResources={...second,target:{...second.target,process_id:99,recording_process_instance:'other'}};
  expected([first,resources,waiting,staticWindow,recoveredWithoutTail,movedResources,first],
    'game',3,1,(100+299.999999+300)/(99.999999+100+299.999999+300+16)*100,
    '排除静止和资源轮，按真实帧目标并去重',['mem_pss_kb']);
  const withFrame=(row,patch)=>({...row,frame_interval_observation:{...row.frame_interval_observation,...patch}});
  const withFps=(row,patch)=>({...row,metrics:{...row.metrics,fps:{...row.metrics.fps,...patch}}});
  const nativeWindow={duration_ns:second.frame_interval_observation.window_duration_ns,
    end_host_monotonic_ns:second.frame_interval_observation.window_end_host_monotonic_ns};
  expected([withFps(second,{native_window:nativeWindow})],'game',0,0,0,'游戏原生 FPS 窗与帧观察一致');
  for(const [label,rows,changed] of [
    ['全静止和缺测',[waiting,staticWindow,resources]],
    ['来源混用',[first,ordinary]],
    ['帧目标切换',[first,withFrame(second,{buffer_queue_id:'18'})]],
    ['明确图层切换使前后帧窗不可合并',[first,withFps(waiting,{reason_code:'layer_changed'}),second]],
    ['普通应用进程切换',[ordinary,sample('smartperf',200,[ns(16)],[],{app_id:'example.game',process_id:13})]],
    ['游戏应用切换',[first,{...second,target:{app_id:'other.app'}}]],
    ['游戏帧时钟错误',[first,withFrame(second,{source_timestamp:{value:2,unit:'ms',clock_domain:'host'}})]],
    ['缺少原生帧窗',[first,{...second,frame_interval_observation:undefined}]],
    ['游戏原生窗时长不符',[withFps(second,{native_window:{...nativeWindow,duration_ns:1}})]],
    ['游戏原生窗末时刻不符',[withFps(second,{native_window:{...nativeWindow,end_host_monotonic_ns:1}})]],
    ['普通帧间隔混入活跃其它 FPS',[withFps(ordinary,{source:'other.fps'})]],
    ['有计数却没有间隔',[first,sample('game',220,undefined,[0,0])]],
    ['计数与间隔不符',[sample('game',100,[ns(100),ns(300)],[1,0])]],
    ['间隔非安全整数或非正',[first,sample('game',200,[0,Number.MAX_SAFE_INTEGER+1])]],
    ['同一设备帧窗给出冲突内容',[first,sample('game',100,[ns(20)])]],
    ['关键指标签名变化',[first],['fps']],
  ])eq(report(rows,changed),null,'鸿蒙 Stutter '+label);
  const legacy={...ordinary,frame_intervals_ns:undefined};
  const model=window.PerfReportModel.fromSamples([legacy],{platform:'harmonyos',execution:'device_capture'});
  eq(summarize(model.samples,model.points,model.changed)?.stutterPct,0,'鸿蒙 Stutter 使用旧档原文验证投影');
}
