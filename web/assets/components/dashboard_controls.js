// Shared animated select for workspace and history filters.
(function () {
  var selectControls = [];
  function syncSelects() { selectControls.forEach(function(c) { c.sync(); }); }
  function mountSelect(select, label) {
    var root = document.createElement('div'); root.className = 'perf-select';
    var button = document.createElement('button'); button.type = 'button'; button.className = 'perf-select-trigger';
    button.setAttribute('role','combobox'); button.setAttribute('aria-label',label);
    button.setAttribute('aria-haspopup','listbox'); button.setAttribute('aria-expanded','false');
    var menu = document.createElement('div'); menu.className = 'perf-select-menu'; menu.hidden = true;
    menu.id = select.id + '-menu'; button.setAttribute('aria-controls',menu.id);
    var search = document.createElement('input'); search.type = 'search'; search.placeholder = '搜索应用名称或包名';
    search.setAttribute('aria-label','筛选应用'); search.hidden = select.id !== 'tb-select';
    var list = document.createElement('div'); list.className = 'perf-select-options'; list.setAttribute('role','listbox'); list.setAttribute('aria-label',label);
    list.id = select.id + '-options'; button.setAttribute('aria-controls',list.id);
    menu.appendChild(search); menu.appendChild(list);
    select.parentNode.insertBefore(root,select); root.appendChild(select); root.appendChild(button); root.appendChild(menu);
    select.classList.add('perf-select-native'); select.tabIndex = -1; select.setAttribute('aria-hidden','true');
    var open = false, active = -1, shown = [], closeTimer = null, signature = '';
    var typedPrefix = '', typedAt = 0;
    function close(focus) {
      if (!open) return;
      open = false; root.classList.remove('is-open'); menu.inert = true;
      button.setAttribute('aria-expanded','false'); button.removeAttribute('aria-activedescendant');
      clearTimeout(closeTimer); closeTimer = setTimeout(function() { menu.hidden = true; },140);
      if (focus) button.focus();
    }
    function mark(index, direction) {
      if (!shown.length) return;
      if (!shown.some(function(o) { return !o.disabled; })) { active = -1; return; }
      active = (index + shown.length) % shown.length;
      while (shown[active].disabled) active = (active + (direction || 1) + shown.length) % shown.length;
      Array.from(list.querySelectorAll('[role="option"]')).forEach(function(el,i) { el.classList.toggle('is-active',i === active); });
      var el = list.querySelectorAll('[role="option"]')[active];
      if (el) { button.setAttribute('aria-activedescendant',el.id); el.scrollIntoView({block:'nearest'}); }
    }
    function choose(option) {
      option = Array.from(select.options).find(function(current) { return current.value === option.value; });
      if (!option) return;
      if (select.disabled || option.disabled) return;
      select.value = option.value;
      close(true); sync();
      select.dispatchEvent(new Event('change',{bubbles:true}));
    }
    function renderOptions() {
      var previousActive = shown[active] && shown[active].value;
      var term = search.value.trim().toLowerCase();
      shown = Array.from(select.options).filter(function(o) { return o.textContent.toLowerCase().indexOf(term) >= 0; });
      list.replaceChildren();
      shown.forEach(function(o,i) {
        var row = document.createElement('div'); row.className = 'perf-select-option'; row.id = select.id + '-option-' + i;
        row.setAttribute('role','option'); row.setAttribute('aria-selected',String(o.selected));
        row.setAttribute('aria-disabled',String(o.disabled));
        row.textContent = o.textContent; row.title = o.title || o.textContent;
        row.onclick = function() { choose(o); };
        row.onpointermove = function() { if (!o.disabled && active !== i) mark(i); };
        list.appendChild(row);
      });
      if (!shown.length) { var empty = document.createElement('p'); empty.textContent = '没有匹配选项'; empty.className = 'perf-select-empty'; list.appendChild(empty); }
      var retained = shown.findIndex(function(o) { return o.value === previousActive; });
      active = retained >= 0 ? retained : Math.max(0,shown.findIndex(function(o) { return o.selected; }));
      mark(active);
    }
    function sync() {
      var selected = select.options[select.selectedIndex];
      var text = selected ? (selected.dataset.shortLabel || selected.textContent) : '正在加载…';
      if (button.textContent !== text) button.textContent = text;
      button.title = selected ? selected.title || selected.textContent : text;
      button.disabled = select.disabled;
      if (select.disabled) close(false);
      var nextSignature = Array.from(select.options).map(function(o) { return [o.value,o.textContent,o.disabled,o.selected].join('|'); }).join('\n');
      if (open && signature !== nextSignature) renderOptions();
      signature = nextSignature;
    }
    function show() {
      if (button.disabled) return;
      selectControls.forEach(function(c) { if (c.root !== root) c.close(false); });
      clearTimeout(closeTimer); search.value = ''; menu.hidden = false; menu.inert = false; open = true;
      var bounds = root.getBoundingClientRect();
      root.classList.toggle('opens-up', innerHeight - bounds.bottom < 220 && bounds.top > 240);
      root.classList.add('is-open'); button.setAttribute('aria-expanded','true'); renderOptions();
      if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) menu.animate([{opacity:0,transform:'translateY(-5px) scale(.99)'},{opacity:1,transform:'translateY(0) scale(1)'}],{duration:180,easing:'cubic-bezier(.2,.7,.2,1)'});
    }
    button.onclick = function() { if (open) close(false); else show(); };
    function keydown(e) {
      if (e.isComposing) return;
      if (e.key === 'Escape') { close(true); e.preventDefault(); return; }
      if (e.key === 'Tab') { close(false); return; }
      if (e.altKey && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
        e.preventDefault(); if (e.key === 'ArrowUp') close(true); else if (!open) show(); return;
      }
      if (e.target === search && ['Home','End','ArrowLeft','ArrowRight'].indexOf(e.key) >= 0) return;
      if (e.ctrlKey || e.metaKey) return;
      if (['ArrowDown','ArrowUp','Home','End'].indexOf(e.key) >= 0) {
        e.preventDefault(); if (!open) show(); else mark(e.key === 'Home' ? 0 : e.key === 'End' ? shown.length-1 : active + (e.key === 'ArrowUp' ? -1 : 1), e.key === 'ArrowUp' || e.key === 'End' ? -1 : 1);
      } else if (e.key === 'Enter' || (e.key === ' ' && e.target === button)) {
        e.preventDefault(); if (!open) show(); else if (shown[active]) choose(shown[active]);
      } else if (e.target === button && e.key.length === 1 && !e.altKey) {
        if (!search.hidden) {
          if (!open) show(); search.focus(); search.value = e.key; renderOptions(); e.preventDefault();
        } else {
          var now = Date.now();
          typedPrefix = now - typedAt > 700 ? e.key : typedPrefix + e.key;
          typedAt = now;
          if (typedPrefix.split('').every(function(c) { return c.toLowerCase() === e.key.toLowerCase(); })) typedPrefix = e.key;
          var options = Array.from(select.options);
          var selectedIndex = open && shown[active] ? options.indexOf(shown[active]) : select.selectedIndex;
          var start = typedPrefix.length === 1 ? selectedIndex + 1 : selectedIndex;
          var matched = null;
          for (var i = 0; i < options.length; i++) {
            var option = options[(Math.max(0,start) + i) % options.length];
            if (!option.disabled && option.textContent.trim().toLowerCase().indexOf(typedPrefix.toLowerCase()) === 0) { matched = option; break; }
          }
          if (matched) {
            if (open) mark(shown.indexOf(matched)); else choose(matched);
          }
          e.preventDefault();
        }
      }
    }
    button.onkeydown = keydown; search.onkeydown = keydown; search.oninput = renderOptions;
    document.addEventListener('pointerdown',function(e) { if (!root.contains(e.target)) close(false); });
    root.addEventListener('focusout',function(e) { if (e.relatedTarget && !root.contains(e.relatedTarget)) close(false); });
    new MutationObserver(sync).observe(select,{attributes:true,childList:true,subtree:true,characterData:true});
    select.addEventListener('change',sync);
    selectControls.push({root:root,sync:sync,close:close}); sync();
  }
  window.PerfSelect = {mount:mountSelect, sync:syncSelects};
})();

// Format routing is independent of device transport and platform branding.
(function () {
  'use strict';
  var LEGACY = 'android-samples-v3', BATCH = 'perfcollect-platform-v1';
  function known(format) { return format === LEGACY || format === BATCH; }
  function live(status) {
    if (status.capture_format) return known(status.capture_format) ? status.capture_format : null;
    return !status.platform || status.platform === 'android' ? LEGACY : null;
  }
  function report(meta) {
    if (meta.format) return known(meta.format) ? meta.format : null;
    return !meta.platform || meta.platform === 'android' ? LEGACY : null;
  }
  window.PerfFormats = { live: live, report: report, executionLabel: function (value) {
    return {synthetic:'模拟数据（非真机）', offline_replay:'离线回放', device_capture:'设备采集'}[value] || '数据来源未声明';
  } };
})();


// One disclosure for live, historical and standalone dashboards.
(function () {
  var openHelp=null, sequence=0;
  function content(platform, mode, descriptors) {
    var rows=[];
    function row(label,description){rows.push('<p><b>'+label+'</b> '+description+'</p>');}
    if(platform==='android'){
      row('FPS','SurfaceFlinger 使用目标图层的呈现时间戳，连续读取确认没有新增帧时记 0。滚动缓冲按超过 0.5 秒的间隔切段，在帧数最多的一段用间隔数除以时长。gfxinfo 通道使用应用系统帧计数增量除以查询时长。');
      row('Jank','SurfaceFlinger 统计新增间隔，超过正常帧节奏的 2 × 1.1 倍计一次。节奏取新增间隔中位数并匹配标准刷新档，新增帧不足 8 帧时采用刷新周期的 2 倍阈值。gfxinfo 通道使用系统卡顿帧增量。');
      row('BigJank / Stutter','已判为 Jank 且严格超过 125 ms 的呈现间隔计为 BigJank。报告总览的 Stutter 是所有卡顿间隔时长之和除以全部有效呈现间隔时长之和。只有逐帧间隔与短窗计数可核对时才计算 BigJank 和 Stutter。');
      row('CPU 与内存','进程 CPU 以单核满载为 100%，进程占整机容量再除以核数。整机 CPU 统计所有核的忙碌比例。PSS 按比例分摊共享内存，RSS 为目标进程的驻留内存。微信小游戏跟随选定的 appbrand 进程。');
      row('温度与网络','温度总览显示电池传感器读数。网络速率汇总设备可见的非回环接口，包含其他应用流量及经这些接口传输的无线调试流量。');
      row('报告统计','新报告按各指标的新样本计算均值，排除重复引用。旧报告缺少新鲜度或计数字段时按已有报告点统计。帧时间趋势使用新增帧的短窗分位数。');
    }else if(platform==='ios'){
      row('FPS','CoreProfile 使用系统图形事件的设备时间戳，窗口 FPS 为间隔数除以总时长，全程按有效窗长加权。Activity 对象 FPS 按对应进程、图形对象分别计算。旧 CoreAnimation 读数属于整屏，微信宿主队列读数是队列采样参考。');
      row('Jank / BigJank / Stutter','CoreProfile 当前间隔同时超过前三个间隔均值的 2 倍和 83⅓ ms 时计 Jank，同时超过 3 倍和 125 ms 时计 BigJank。Jank 次数已包含 BigJank。Stutter 是卡顿间隔时长占有效观测总时长的百分比。');
      row('CPU 与内存','进程 CPU 以单核满载为 100%。占整机容量的进程百分比再除以设备逻辑核数。整机 CPU 按设备时间匹配系统窗和进程窗，核对逐核负载后显示系统忙碌比例。首窗预热，缺少匹配或校验失败时留空。内存主项为目标进程的物理占用（physFootprint），驻留、私有及共享内存分别统计。线程数为同一目标进程的瞬时计数。');
      row('温度与网络','温度来自独立的电池温度观测。进程网络速率用上下行累计字节的增量除以实际间隔；微信网络计数跟随已核验的宿主进程。GPU 和系统图形节奏各有自己的设备范围。');
      row('进程磁盘','同一进程实例的累计读、写字节分别按设备进程年龄的时间差换算。首次取数、实例变化或计数回退时重新建立基线。图表以 MB/s 显示（1 MB = 1,000,000 字节），CSV 保留 bytes/s。');
    }else{
      var game=descriptors && descriptors.fps && descriptors.fps.source==='RenderService.wagame_buffer';
      row(game?'游戏图层 FPS':'FPS',game?'使用同一可见小游戏图层及缓冲队列，相邻读取间新增帧数除以实测时长。平均帧率按有效窗长加权，确认的零帧窗计入，缺少窗长时均值显示缺测。':'普通应用使用 SmartPerf 的 fps 字段，历史均值按有效观测计算。');
      row('Jank / BigJank',game?'游戏图层使用同一图层和队列相邻读取中可核验的连续呈现时间戳。新增间隔达到 100 ms 计 Jank，达到 300 ms 同时计 BigJank。缺少连续间隔时保留缺测。旧报告的计数以指标声明的来源为准。':'普通应用使用 SmartPerf 每轮 fpsJitters 的有效间隔。达到 100 ms 计 Jank，达到 300 ms 同时计 BigJank。无可靠间隔的窗口保留缺测。');
      if(mode!=='live')row('Stutter','将达到 100 ms 的有效帧间隔时长相加，除以同一帧源全部有效间隔的总时长。BigJank 的时长只计一次。没有新帧间隔的静止窗、缺测窗均不进入分母。缺少可核对的逐帧依据时，总览跳过这一项。');
      row('CPU 与内存','SmartPerf 上报被测进程 CPU 百分比。进程占整机% 单独按同一窗口内目标进程增加的用户态、内核态 CPU tick 除以所有逻辑核增加的总 tick 计算。整机 CPU 表示所有进程合计的忙碌比例。进程 PSS 包含按比例分摊的共享内存。微信根据实例证据标明宿主或子进程；同一宿主可能承载其他工作。SmartPerf 内存原始 kB 除以 1024 后显示为 MB。');
      row('温度与网络','温度总览使用电池读数；SoC 与机身传感器在明细图中分别显示。网络为整机上下行速率，设备原生 bytes/s 除以 1024 显示为 KB/s。GPU 频率和 GPU 负载分别读数。');
      row('进程磁盘','跟随已核验的进程实例，读、写分别以累计字节差除以设备实际采样间隔，并核验主机到达间隔。权限不足、实例变化或时钟不可信时留空。图表以 MB/s 显示（1 MB = 1,000,000 字节），CSV 保留 bytes/s。');
    }
    row('帧率与卡顿','沿左轴读蓝色 FPS 折线，沿右轴读同一时间窗的卡顿次数。柱高为 Jank 总数，红色部分是其中的 BigJank。柱宽随时间轴缩放，仅用于区分采样窗口；卡顿持续时间须查看逐帧间隔。零次和缺测都留白，读数分别显示 0 次和 —。FPS 独立显示。只有总数的窗口标为未分级。');
    if(mode==='history')row('帧率波动率（FPS CV）','每秒帧率的总体标准差除以秒均帧率，越低越稳定。优先按新增帧间隔统计，缺少间隔时按有效观测时长估算。确认的零帧计入，缺测、重复观测和曲线补点跳过。有效秒窗不足 2 个或均值为 0 时不显示，少于 30 个仅供参考。');
    if(platform==='android')row('整机 GPU','负载表示整机 GPU 的忙碌占比，范围为 0–100%。');
    if(platform==='harmonyos')row('整机 GPU','左轴为负载（0–100%），右轴为频率（MHz），按观测频率峰值定标。');
    if(platform==='harmonyos')row('帧时间趋势','每个有效窗口按实际帧间隔计算 P50、P95 和 Max，单位 ms。没有新增间隔时留空。');
    row('帧时间 P95 / 1% Low / 5% Low','顶部 P95 取全程有效逐帧间隔的第 95 百分位；Low 将最慢对应比例间隔的平均耗时折算为 FPS。少于 100 个间隔显示缺测，100～999 个标低置信，跨断档不拼接。');
    row('纵轴刻度','仅帧时间图提供三箭头，少量长帧压低常规波动时可用保零对数。缩放或平移时，刻度随可见帧时间收放。网络下行读左轴，上行读右轴；双向量级相近时同尺，差距较大时按各自一侧的刻度读取。两侧数字和悬停值都是实际 KB/s。其他指标使用线性刻度。');
    row('读数与缺测',mode==='live'?'当前观测随各数据源独立更新。会话累计覆盖开始以来的有效窗口；曲线只绘制最近一段。— 表示缺少有效观测，数值 0 表示实际测得零。':'顶部统计整份报告的有效观测，缩放只改变绘图区间。— 表示缺少有效观测，数值 0 表示实际测得零。');
    row('图表操作',(mode==='live'?'悬停查看当前图表的读数。':'悬停联动，点击锁定读数；再次点击同一时刻、双击或按 Esc 解锁。拖动顶部时间条两端缩放，拖动中间平移。')+'点击图例切换曲线，拖动卡片调整顺序。');
    if(platform==='android' && mode!=='offline'){
      row('报告文件','JSONL 保存原始采样与事件，HTML 可独立查看，CSV 用于表格分析。annotations.json 保存分段，events.jsonl 保存日志与进程事件，crash.log 保存崩溃、ANR 与系统回收诊断。报告备注兼容旧版 remark.txt。');
      if(mode==='history')row('历史操作','列表中的报告图标可打开离线报告，报告信息区可打开目录或下载 ZIP。图中蓝色标记表示日志或进程重启，橙色表示退出，红色表示崩溃、ANR 或回收。');
    }
    return rows.join('');
  }
  function mount(root,platform,mode,descriptors) {
    var doc=root.ownerDocument||document,button=doc.createElement('button'),panel=doc.createElement('div');
    button.className='hint-btn';button.type='button';button.textContent='?';
    panel.className='hint-card';panel.id='metric-help-'+(++sequence);panel.tabIndex=0;panel.inert=true;
    panel.innerHTML=content(platform,mode,descriptors);
    panel.setAttribute('role','region');panel.setAttribute('aria-label','图表操作与指标口径');
    button.setAttribute('aria-label','图表操作与指标口径');button.setAttribute('aria-controls',panel.id);button.setAttribute('aria-expanded','false');
    root.appendChild(button);root.appendChild(panel);
    function outside(e){if(!button.contains(e.target)&&!panel.contains(e.target))close();}
    function escape(e){if(e.key==='Escape'){e.preventDefault();e.stopPropagation();close();button.focus();}}
    function close(){
      if(openHelp!==close)return;
      openHelp=null;button.setAttribute('aria-expanded','false');panel.inert=true;
      doc.removeEventListener('pointerdown',outside,true);doc.removeEventListener('focusin',outside,true);doc.removeEventListener('keydown',escape,true);
    }
    button.onclick=function(){
      if(openHelp===close){close();return;}
      if(openHelp)openHelp();
      var rect=button.getBoundingClientRect(),below=doc.documentElement.clientHeight-rect.bottom,above=rect.top;
      var up=below<240 && above>below;
      panel.style.setProperty('--help-space',Math.max(0,(up?above:below)-12)+'px');
      panel.classList.toggle('hint-above',up);panel.inert=false;
      openHelp=close;button.setAttribute('aria-expanded','true');
      doc.addEventListener('pointerdown',outside,true);doc.addEventListener('focusin',outside,true);doc.addEventListener('keydown',escape,true);
    };
    return close;
  }
  window.PerfMetricHelp={mount:mount};
})();
