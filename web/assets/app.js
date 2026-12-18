/**
 * app.js — 自研 PerfCollect Web 看板共享逻辑
 * 提供 window.PerfCharts：图表创建 / 渲染 / 统计 / 无数据自动隐藏
 * V0.2：新增帧时间 / 网络 / 电池温度图表
 */
(function () {
  'use strict';

  var {diskRate,metricSignature,metricIsFresh,heldLabel,gaugeWindowReader,androidDisplayRows}=window.PerfMetricContract;
  var downLabel = window.PerfMetricContract.networkDirection('rx_kbps');
  var upLabel = window.PerfMetricContract.networkDirection('tx_kbps');

  window.PerfDesktopToast = function (message, error) {
    var box = document.getElementById('desktop-notices');
    if (!box) {
      box = document.createElement('div'); box.id = 'desktop-notices';
      box.setAttribute('role', 'status'); box.setAttribute('aria-live', 'polite');
      document.body.appendChild(box);
    }
    var item = document.createElement('div');
    item.className = 'desktop-notice' + (error ? ' is-error' : '');
    item.textContent = message; box.appendChild(item);
    while (box.children.length > 3) box.removeChild(box.firstChild);
    setTimeout(function () { item.remove(); }, error ? 10000 : 4500);
  };
  if (typeof document !== 'undefined') document.addEventListener('click', function (event) {
    var link = event.target.closest && event.target.closest('a[href]');
    if (!link) return;
    var bridge = window.pywebview && window.pywebview.api;
    if (!bridge && new URLSearchParams(location.search).get('desktop') !== '1') return;
    var url = new URL(link.href, location.href);
    if (url.origin !== location.origin || url.pathname !== '/report.html') return;
    event.preventDefault();
    if (!bridge) { window.PerfDesktopToast('窗口连接准备中，请稍后再打开历史报告。'); return; }
    bridge.open_history(url.pathname + url.hash).then(function (result) {
      if (!result.ok) window.PerfDesktopToast(result.error || '历史看板打开失败', true);
    }).catch(function () { window.PerfDesktopToast('历史看板打开失败，请重试。', true); });
  });

  var _resizeBound = false;

  function makeChart(elId, group) {
    var el = document.getElementById(elId);
    if (!el) return null;
    // v98：ECharts/zrender 会在 canvas 上接管 wheel。即使 dataZoom 禁用了滚轮，
    // 事件仍可能被消费，导致鼠标停在图表时页面无法上下滚动。捕获阶段只阻断
    // 图表自己的 wheel 监听，不 preventDefault，因此浏览器默认页面滚动继续生效。
    if (!el.__pageWheelBound) {
      el.__pageWheelBound = true;
      el.addEventListener('wheel', function (e) {
        if (!e.ctrlKey) e.stopImmediatePropagation();
      }, { capture: true, passive: true });
    }
    var chart = echarts.init(el);
    // 同一 group 的图表可联动（历史看板：鼠标悬停/点击时垂直线贯穿各模块）
    if (group) chart.group = group;
    // 容器初始宽度可能未就绪：立即按实际宽度重绘，防止曲线挤在左半边
    bindChartRange(chart);
    chart.resize();
    // 窗口缩放时统一重绘所有图表（只注册一次监听）
    if (!_resizeBound) {
      _resizeBound = true;
      window.addEventListener('resize', function () {
        document.querySelectorAll('.chart').forEach(function (c) {
          var inst = echarts.getInstanceByDom(c);
          if (inst) resizeChart(inst);
        });
        // v99：图表 resize 后 grid 像素边界会变化；Pin 与历史 Label 必须在
        // 同一帧重新定位，避免窗口宽度变化后再次出现视觉漂移。
        if (_pinIdx !== null) _refreshPinAfterZoom();
        if (_zoomLabelTimeline) {
          renderLabelTimeline(_zoomLabelTimeline.elId, _zoomLabelTimeline.rows,
                              _zoomLabelTimeline.annotations, _zoomLabelTimeline.options);
        }
      });
    }
    return chart;
  }

  // Shared by category-axis Android charts and the two value-axis platform views.
  // Resolve raw samples on release. Pointer moves only resize the selection band.
  var activeRange = null;
  function clearChartRange() {
    if (activeRange) activeRange.close();
  }
  function plotLocalX(dom, clientX) {
    var x = clientX - dom.getBoundingClientRect().left;
    var motion = dom.__historyGridMotion;
    return motion ? motion.left + (x - motion.left) / motion.scale : x;
  }
  function bindChartRange(chart) {
    var dom = chart.getDom(), suppressClick = false;
    function down(e) {
      suppressClick = false;
      if (e.button !== 0 || !e.isPrimary || chart.isDisposed() || !chart.__rangeSource) return;
      var rect = dom.getBoundingClientRect();
      var x = plotLocalX(dom, e.clientX), y = e.clientY - rect.top;
      if (!chart.containPixel({gridIndex:0}, [x,y])) return;
      clearChartRange();
      var grid = chart.getModel().getComponent('grid').coordinateSystem.getRect();
      var card = dom.closest('.chart-card'), draggable = card && card.draggable;
      var band, tip, start = x, end = x, dragging = false;
      var axis = chart.__rangeSource, anchor = axis.seconds(x,y), left, right;
      var anchorOrigin = axis.origin || 0;
      if (card) card.draggable = false;
      var released = false;
      function release() {
        if (released) return;
        released = true;
        if (card) card.draggable = draggable;
        window.removeEventListener('pointermove', move, true);
        window.removeEventListener('pointerup', up, true);
        window.removeEventListener('pointercancel', cancel, true);
      }
      function close() {
        release();
        if (band) band.remove();
        chart.off('rendered', reposition);
        if (tip) tip.remove();
        dom.classList.remove('range-selected');
        document.removeEventListener('pointerdown', outside, true);
        document.removeEventListener('keydown', key);
        window.removeEventListener('blur', close);
        window.removeEventListener('resize', close);
        activeRange = null;
      }
      function reposition() {
        if (!tip) return;
        var source=chart.__rangeSource, offset=anchorOrigin-(source.origin||0);
        var p=source.pixel(left+offset), q=source.pixel(right+offset);
        if (!Number.isFinite(p) || !Number.isFinite(q) || q<grid.x || p>grid.x+grid.width) { close(); return; }
        p=Math.max(grid.x,p); q=Math.min(grid.x+grid.width,q);
        band.style.left=p+'px';
        band.style.width=Math.max(0,q-p)+'px';
        tip.style.left=Math.max(0,Math.min(q+10,dom.clientWidth-tip.offsetWidth))+'px';
      }
      function key(ev) { if (ev.key === 'Escape') close(); }
      function outside() { close(); }
      function cancel(ev) { if (ev.pointerId === e.pointerId) close(); }
      function update(ev) {
        end = Math.max(grid.x, Math.min(grid.x + grid.width, plotLocalX(dom, ev.clientX)));
        if (!dragging && Math.abs(end-start) < 5) return;
        if (!band) {
          dragging = true;
          band = document.createElement('div');
          band.className = 'chart-range-band';
          dom.appendChild(band);
          dom.classList.add('range-selected');
          band.style.top = grid.y + 'px';
          band.style.height = grid.height + 'px';
        }
        band.style.left = Math.min(start,end) + 'px';
        band.style.width = Math.abs(end-start) + 'px';
      }
      function move(ev) { if (ev.pointerId === e.pointerId) update(ev); }
      function up(ev) {
        if (ev.pointerId !== e.pointerId) return;
        update(ev);
        release();
        if (!dragging) { close(); return; }
        suppressClick = true;
        var source = chart.__rangeSource;
        var last = source.seconds(end,y);
        anchor += anchorOrigin-(source.origin||0);
        anchorOrigin=source.origin||0;
        left=Math.min(anchor,last); right=Math.max(anchor,last);
        if (!Number.isFinite(left) || !Number.isFinite(right)) { close(); return; }
        tip = document.createElement('div');
        tip.className = 'chart-range-tip';
        tip.textContent = left.toFixed(2) + '–' + right.toFixed(2) + ' 秒';
        source.lines(left,right).forEach(function(line) {
          var row = document.createElement('div');
          if (typeof line === 'string') row.textContent = line;
          else {
            row.textContent = line.endpoints;
            var delta = document.createElement('span');
            delta.className = 'chart-range-delta';
            delta.dataset.direction = line.direction;
            delta.textContent = line.delta;
            row.appendChild(delta);
          }
          tip.appendChild(row);
        });
        dom.appendChild(tip);
        chart.on('rendered', reposition);
        tip.style.left = Math.max(0,Math.min(end + 10,dom.clientWidth-tip.offsetWidth)) + 'px';
        tip.style.top = Math.max(0,Math.min(y + 8,dom.clientHeight-tip.offsetHeight)) + 'px';
      }
      activeRange = {close:close, chart:chart};
      document.addEventListener('pointerdown', outside, true);
      document.addEventListener('keydown', key);
      window.addEventListener('blur', close);
      window.addEventListener('resize', close);
      window.addEventListener('pointermove', move, true);
      window.addEventListener('pointerup', up, true);
      window.addEventListener('pointercancel', cancel, true);
    }
    dom.addEventListener('pointerdown', down, true);
    dom.addEventListener('click', function(e) {
      if (suppressClick) { e.stopImmediatePropagation(); suppressClick = false; }
    }, true);
    chart.on('datazoom', function() {
      if (activeRange && activeRange.chart === chart) clearChartRange();
    });
  }

  function formatFps(value) {
    return Number.isFinite(value) ? value.toFixed(1) : '—';
  }
  function isFpsUnit(unit) { return unit==='fps' || unit==='FPS'; }

  function rangeStatsLine(label, values, unit, mode, weights, formatValue) {
    var count=0, total=0, mass=0, lo=Infinity, hi=-Infinity, incomplete=false;
    values.forEach(function(v,i) {
      if (!Number.isFinite(v)) return;
      count++;
      lo=Math.min(lo,v); hi=Math.max(hi,v);
      var w=mode==='weighted_mean'?weights[i]:1;
      if (!(Number.isFinite(w) && w>0)) { incomplete=true; return; }
      total+=v*w; mass+=w;
    });
    if (isFpsUnit(unit)) formatValue=formatFps;
    function number(v) { return (formatValue?formatValue(v):Number(v.toFixed(2)).toLocaleString()) + (unit?' '+unit:''); }
    if (!count) return label+'　—';
    if (mode==='sum') return label+'　合计 '+number(total);
    return label+(mode==='weighted_mean'?'　时长加权平均 ':'　平均 ')+(incomplete?'—':number(total/mass))+
      '　最高 '+number(hi)+'　最低 '+number(lo);
  }

  // Only run on selection. Keep the original time order and use the same
  // unthinned, unheld readings and units as the existing range statistics.
  function memoryRangeLines(label, values, unit, points, key) {
    var lines=[rangeStatsLine(label,values,unit)];
    var first=-1,last=-1,changed=false;
    var android=key==='mem',system=key.startsWith('sys_mem_');
    var instance,generation;
    values.forEach(function(value,i){
      if(!Number.isFinite(value))return;
      var p=points[i];
      if(!system){
        var id=android?(p.mem?.pid??p.cpu?.pid):p.instance;
        if(id!=null && instance!=null && id!==instance)changed=true;
        if(id!=null)instance=id;
        if(android && p.target_generation!=null){
          if(generation!=null && generation!==p.target_generation)changed=true;
          generation=p.target_generation;
        }
      }
      if(first<0)first=i;
      last=i;
    });
    if(first<0)return lines;
    function time(i){return android?points[i].t_ms:points[i].time;}
    function number(v){return (Number(v.toFixed(2))||0).toLocaleString()+' '+unit;}
    var paired=time(last)>time(first);
    // Direction follows the displayed value even when rounding to zero.
    var delta=paired && !changed?Number((values[last]-values[first]).toFixed(2)):null;
    lines.push({
      endpoints:'起始 '+number(values[first])+'　结束 '+(paired?number(values[last]):'—')+'　',
      delta:'净变化 '+(delta===null?'—':(delta>0?'+':'')+number(delta)),
      direction:delta>0?'up':delta<0?'down':'neutral'
    });
    return lines;
  }

  // ---------------- 卡片拖拽排序（2026-08-14 优化项①） ----------------
  function initSortable(containerSel, storageSuffix, adjacentNewCard) {
    var container = typeof containerSel === 'string'
      ? document.querySelector(containerSel) : containerSel;
    if (!container) return;
    var cards = container.querySelectorAll('.chart-card');
    if (!cards.length) return;
    var storeKey = 'perfcollect_order_' + (location.pathname.replace(/[^a-z0-9]/gi, '_') || 'root');
    if (storageSuffix) storeKey += '_' + storageSuffix;

    // 应用上次保存的顺序
    try {
      var order = JSON.parse(localStorage.getItem(storeKey));
      if (order && order.length) {
        var byId = {};
        cards.forEach(function (c) { byId[c.id] = c; });
        order.forEach(function (id) { if (byId[id]) container.appendChild(byId[id]); });
        if (adjacentNewCard && !order.includes(adjacentNewCard.card.id)) {
          adjacentNewCard.predecessor.after(adjacentNewCard.card);
        }
      }
    } catch (e) {}

    var dragCard = null;
    function saveOrder() {
      var ids = [];
      container.querySelectorAll('.chart-card').forEach(function (c) { ids.push(c.id); });
      try { localStorage.setItem(storeKey, JSON.stringify(ids)); } catch (e) {}
    }
    function clearTargets() {
      container.querySelectorAll('.chart-card').forEach(function (c) { c.classList.remove('drop-target'); });
    }

    cards.forEach(function (card) {
      card.draggable = true;
      card.classList.add('sortable');
      card.addEventListener('dragstart', function () {
        dragCard = card;
        card.classList.add('dragging');
      });
      card.addEventListener('dragend', function () {
        dragCard = null;
        card.classList.remove('dragging');
        clearTargets();
        saveOrder();
      });
      card.addEventListener('dragover', function (e) { e.preventDefault(); });
      card.addEventListener('dragenter', function () { card.classList.add('drop-target'); });
      card.addEventListener('dragleave', function () { card.classList.remove('drop-target'); });
      card.addEventListener('drop', function (e) {
        e.preventDefault();
        if (!dragCard || dragCard === card) return;
        container.insertBefore(dragCard, card.nextSibling);
        clearTargets();
      });
    });
  }

  // ---------------- 图表联动（2026-08-14 优化项②） ----------------
  // 同一 group 的图表在鼠标悬停/点击时同步显示垂直线与 tooltip，便于纵向对比
  function enableLink(group) {
    var el=document.getElementById('chart-fps');
    var frame=el && echarts.getInstanceByDom(el);
    if (frame && frame.group===group) {
      if(frame.__androidLinks) return;
      var linked=[];
      document.querySelectorAll('.chart').forEach(function(node){
        var instance=echarts.getInstanceByDom(node);
        if(instance && instance.group===group) linked.push(instance);
      });
      frame.__androidLinks=true;
      linkAndroidPointers(linked);
      return;
    }
    try { echarts.connect(group); } catch (e) {}
  }

  function projectAxisPointer(target, value) {
    if (!Number.isFinite(value)) {
      target.dispatchAction({type:'updateAxisPointer',currTrigger:'leave',escapeConnect:true});
      return;
    }
    var dom=target.getDom(), model=target.getModel();
    var gridModel=model && model.getComponent('grid');
    if (!dom.clientWidth || !dom.clientHeight || !gridModel || !gridModel.coordinateSystem) return;
    var grid=gridModel.coordinateSystem.getRect(), px=target.convertToPixel({xAxisIndex:0},value);
    if (!Number.isFinite(px)) return;
    target.dispatchAction({type:'updateAxisPointer',x:px,y:grid.y+grid.height/2,
      axesInfo:[{axisDim:'x',axisIndex:0,value:value}],escapeConnect:true});
  }

  // Platform cards share elapsed time. Their independently sampled series do not
  // share row indices. Bind as each chart mounts, including after a deferred draw.
  function linkPlatformPointer(state, source) {
    source.on('updateAxisPointer',function(event){
      if (state.disposed || state.linkingPointer) return;
      var axis=(event.axesInfo||[]).find(a => a.axisDim==='x' && !a.axisIndex);
      var time=axis ? axis.value : NaN;
      state.linkingPointer=true;
      try {
        state.cards.forEach(function(card){
          // Leave also clears a mounted card that just scrolled out of view.
          if (card.chart && card.chart!==source && (card.inView!==false || !Number.isFinite(time)) && !card.chart.isDisposed())
            projectAxisPointer(card.chart,time);
        });
      } finally {state.linkingPointer=false;}
    });
  }

  // Relate frame windows between report ticks to the nearest resource sample,
  // including on a decimated Android report.
  function linkAndroidPointers(charts) {
    var updating=false;
    function bind(source) {
      source.on('updateAxisPointer',function(event){
        if(updating || !_catTimes.length) return;
        var axis=(event.axesInfo||[]).find(function(a){return a.axisDim==='x' && !a.axisIndex;});
        var framePoint=axis && source.__framePoints && nearestFramePoint(source.__framePoints,source.__frameTime(Number(axis.value)));
        source.__frameHoverPoint=framePoint||null;
        var sec=axis ? framePoint ? framePoint.time : Number(_catTimes[axis.value]) : NaN;
        updating=true;
        try {
          charts.forEach(function(target){
            if(target===source || target.isDisposed() || !target.__rangeSource) return;
            if(!Number.isFinite(sec)){
              projectAxisPointer(target,NaN);
              return;
            }
            var point=target.__framePoints && nearestFramePoint(target.__framePoints,sec);
            var value=point ? target.__frameX(point.time) : Math.round(timeToCategoryIndex(_catTimes,sec));
            projectAxisPointer(target,value);
          });
        } finally {updating=false;}
      });
    }
    charts.forEach(bind);
    return function add(chart) {
      charts.push(chart);
      bind(chart);
    };
  }

  // ---------------- 点击锁定贯穿线（2026-08-14 优化项④，v18 DOM 覆盖层方案） ----------------
  // 悬停看贯穿（跟随）；点击任意位置 → 像素坐标换算最近类目下标 → 在每张图上放一条
  // 绝对定位的 DOM 竖线（.pin-line）。DOM 线不依赖 ECharts markLine/tooltip 渲染，
  // 必然可见、不会被刷新/鼠标移动覆盖，双击解锁。
  // v18 修复：markLine 可能被 ECharts 内部渲染干扰、convertFromPixel 需兜底——
  // 线用 DOM 元素画（独立于 ECharts），坐标换算失败时按像素比例兜底。
  var _pinCharts = [];
  var _pinIdx = null;
  var _pinFramePoint = null;
  if(window.addEventListener)window.addEventListener('keydown',function(e){
    if(e.key==='Escape' && _pinIdx!==null)_pinUnlockAll();
  });
  // v58（性能/所见=所报）：降采样与缓存状态
  //   _dispIdx：降采样显示索引（null=全量）——renderAll 对长报告抽稀后置入，pin/缩放按显示索引换算
  //   _catTimes：缓存类目轴数据，替代点击/定位时的 chart.getOption() 全量深拷贝
  //   _totalDurSec/_zoomWindowSec：缩放窗口时长（秒），替代 axisLabel formatter 里的 getOption().dataZoom
  var _dispIdx = null;
  var _catTimes = [];
  var _totalDurSec = 0;
  var _zoomWindowSec = null;   // null=全范围
  // 长报告降采样阈值：超过此点数的报告，显示类目/系列数据等距抽稀到该点数（统计仍全量）
  var DISP_MAX_POINTS = 3000;
  // v66：像素 ↔ 类目索引换算必须使用与 ECharts grid 相同的左右边距。
  // 单一来源避免 baseOption 与 pin 兜底公式分别写死后再次漂移。
  var GRID_PAD = { left: 60, right: 60 };
  var _probeWarned = false;   // convertFromPixel 失效告警只打印一次，避免每次点击刷屏

  // v43：判断容器内坐标 (x,y) 是否落在 legend（右上角"自选数据"）区域。
  //
  // 前两轮失败的根因（bun + echarts.min.js 5.5.0 SSR 实证，非臆测）：
  //   v41：LegendModel 是 ComponentModel，无 coordinateSystem → rect 恒 null → 拦截恒 false。
  //   v42：`group.transformCoordToGlobal(x, y)` 真实签名是 2 参返回数组（源码：
  //        `transformCoordToGlobal=function(t,e){var n=[t,e];...;return n}`），v42 传 3 参
  //        再读 out → 恒空数组 → gx=NaN → 拦截恒 false；且即便签名对，该方法**只对
  //        transform 矩阵（旋转/缩放）生效**——而 legend group 的位置走 `group.x/y`
  //        （实测 782,9）、`group.transform === undefined` → 原样返回局部坐标(≈-5,-5)。
  //
  // v43 方案：几何包围盒判定，但用**正确公式**——legend 无 transform 时，
  //   全局包围盒 = (group.x + rect.x, group.y + rect.y, rect.width, rect.height)
  // 实证（_diag12）：该公式算出 (777.4, 4, 114.6, 23.2)，与右上角布局精确吻合。
  // 有 transform（旋转/缩放，legend 实际不会发生）时用 2 参签名转 4 个角点兜底。
  //
  // 为何不用"元素树命中判定"（也实证过）：legend 项之间的空隙点击时
  // zrender target 为 null（_diag12：包围盒内 findHover 仅命中 3/15），
  // 元素树判定会漏掉空隙 → 蓝线仍锁到 legend 空隙像素（正是用户报障场景）。
  // 几何包围盒覆盖整个 legend 区域（含空隙），是唯一不漏的判据。
  function _hitLegendBox(chart, x, y) {
    try {
      var lm = chart.getModel().getComponent('legend');
      if (!lm) return false;
      var view = chart.getViewOfComponentModel(lm);
      var group = view && view.group;
      if (!group) return false;
      var rect = group.getBoundingRect();
      if (!rect) return false;
      var gx, gy, gw, gh;
      if (group.transform) {
        // 仅旋转/缩放时走此分支（正确 2 参签名，返回 [gx,gy]）；转 4 角点取外接矩形
        var xs = [], ys = [];
        [[rect.x, rect.y], [rect.x + rect.width, rect.y],
         [rect.x, rect.y + rect.height], [rect.x + rect.width, rect.y + rect.height]]
          .forEach(function (pt) {
            var g = group.transformCoordToGlobal(pt[0], pt[1]);
            if (g && isFinite(g[0]) && isFinite(g[1])) { xs.push(g[0]); ys.push(g[1]); }
          });
        if (!xs.length) return false;
        // 循环归约取极值（不用 Math.min/max.apply：大数组展开参数会抛 RangeError）
        var xMin = xs[0], xMax = xs[0], yMin = ys[0], yMax = ys[0];
        for (var i = 1; i < xs.length; i++) {
          if (xs[i] < xMin) xMin = xs[i]; if (xs[i] > xMax) xMax = xs[i];
          if (ys[i] < yMin) yMin = ys[i]; if (ys[i] > yMax) yMax = ys[i];
        }
        gx = xMin; gy = yMin;
        gw = xMax - gx; gh = yMax - gy;
      } else {
        // 常见情形：legend 仅平移（位置在 group.x/y，无 transform 矩阵）→ 直接相加
        gx = group.x + rect.x; gy = group.y + rect.y;
        gw = rect.width; gh = rect.height;
      }
      // 4px 容差：覆盖 legend 贴边/换行的紧邻空白
      var pad = 4;
      return x >= gx - pad && x <= gx + gw + pad &&
             y >= gy - pad && y <= gy + gh + pad;
    } catch (e) {}
    return false;
  }

  function enableClickPin(groupSel) {
    _pinCharts = [];
    try {
      var g = echarts.getGroup(groupSel) || [];
      _pinCharts = _pinCharts.concat(g);
    } catch (e) {}
    document.querySelectorAll('.chart').forEach(function (el) {
      var inst = echarts.getInstanceByDom(el);
      if (inst && _pinCharts.indexOf(inst) < 0) _pinCharts.push(inst);
    });
    if (!_pinCharts.length) { console.log('[PerfCollect] 点击锁定: 未找到图表'); return; }
    console.log('[PerfCollect] 点击锁定已启用, 图表数=' + _pinCharts.length);

    _pinCharts.forEach(bindClickPin);
  }

  function bindClickPin(chart) {
      if (!chart) return;
      var dom = chart.getDom();
      if (!dom || dom.__pinBound) return;
      dom.__pinBound = true;

      if (getComputedStyle(dom).position === 'static') dom.style.position = 'relative';
      var pressedFrame=null;
      dom.addEventListener('pointerdown',function(e) {
        var shown=chart.__frameHoverPoint;
        var x=plotLocalX(dom,e.clientX);
        pressedFrame=e.button===0 && shown && Math.abs(chart.__rangeSource.pixel(shown.time)-x)<2 ? shown : null;
      },true);
      dom.addEventListener('pointercancel',function(){pressedFrame=null;},true);

      // v43：事件链路不变（DOM click/dblclick，与 v42 及更早版本一致，
      // 保留"点空白也能锁定"等既有行为），仅把 legend 判定从"包围盒坐标变换"
      // 换成几何包围盒公式修正版 _hitLegendBox（v41/v42 均因坐标换算错误而失效）。
      dom.addEventListener('click', function (e) {
        var x = e.clientX, y = e.clientY;
        var r = dom.getBoundingClientRect();
        var localX = plotLocalX(dom,x);      // 容器内像素（所见即所点，与包围盒同一坐标系）
        var localY = y - r.top;
        if (_hitLegendBox(chart, localX, localY)) {
          console.log('[PerfCollect] 点击 legend → 跳过贯穿线锁定');
          return;
        }
        var idx = _pinIndexAtLocal(chart, dom, localX, localY);
        console.log('[PerfCollect] 点击 x=' + Math.round(x) + ' y=' + Math.round(y) +
                    ' → idx=' + idx + ' localX=' + Math.round(localX));
        if (idx === null || idx < 0) return;
        var frame=chart.__framePoints ? nearestFramePoint(chart.__framePoints,chart.__rangeSource.seconds(localX)) : null;
        var hover=pressedFrame || chart.__frameHoverPoint;
        pressedFrame=null;
        if(frame && hover && Math.abs(chart.__rangeSource.pixel(hover.time)-localX)<2) {
          frame=hover;
          idx=Math.round(timeToCategoryIndex(_catTimes,frame.time));
        }
        if (_pinIdx===idx && (_pinFramePoint && _pinFramePoint.time)===(frame && frame.time)) _pinUnlockAll();
        else _pinLockAll(idx,frame);
      });
      dom.addEventListener('dblclick', function () { _pinUnlockAll(); });
  }

  // v66：像素 ↔ 类目索引的单一数学实现。ECharts 绘图区不包含 grid 左右留白，
  // 因此不能用 px / 容器宽度直接换算，否则左段索引偏晚、右段索引偏早。
  function pixelToIdx(px, width, n, padL, padR) {
    n = Math.round(n) || 0;
    if (n <= 0) return 0;
    var usable = width - padL - padR;
    if (!(usable > 0)) return 0;
    var i = Math.round((px - padL) / usable * (n - 1));
    return Math.max(0, Math.min(i, n - 1));
  }

  function idxToPixel(idx, width, n, padL, padR) {
    n = Math.round(n) || 0;
    if (n <= 1) return padL;
    var usable = width - padL - padR;
    if (!(usable > 0)) return padL;
    return padL + idx / (n - 1) * usable;
  }

  // v99：毫秒时间 → 类目轴连续索引。ECharts category 轴按采样点等距排布，
  // 因此 Label 边界也必须先映射到“第几个采样点”，不能直接拿全程毫秒百分比。
  // 非等间隔采样时在相邻点间线性插值，得到可与 dataZoom 共用的分数索引。
  function timeToCategoryIndex(timesMs, ms) {
    if (!timesMs || !timesMs.length || ms == null || !isFinite(Number(ms))) return null;
    var value = Number(ms);
    var n = timesMs.length;
    if (n === 1 || value <= Number(timesMs[0])) return 0;
    if (value >= Number(timesMs[n - 1])) return n - 1;
    var lo = 0, hi = n - 1;
    while (lo < hi - 1) {
      var mid = (lo + hi) >> 1;
      if (Number(timesMs[mid]) <= value) lo = mid; else hi = mid;
    }
    var a = Number(timesMs[lo]), b = Number(timesMs[hi]);
    if (!isFinite(a) || !isFinite(b) || b <= a) return lo;
    return lo + (value - a) / (b - a);
  }

  function zoomCategoryWindow(n, startPct, endPct) {
    n = Math.max(0, Math.round(Number(n)) || 0);
    if (n <= 1) return { start: 0, end: 0 };
    var start = Math.max(0, Math.min(100, Number(startPct) || 0));
    var endRaw = Number(endPct);
    var end = isFinite(endRaw) ? Math.max(start, Math.min(100, endRaw)) : 100;
    var last = n - 1;
    return { start: start / 100 * last, end: end / 100 * last };
  }

  function _pinIndexAtLocal(chart, dom, x, y) {
    // x/y 为容器内坐标（v42 前用 clientX-rect.left，本质相同）
    // v58：用缓存的 _catTimes（显示类目）替代 getOption() 深拷贝
    if (!_catTimes.length) return null;
    var n = _catTimes.length;
    if (chart.__framePoints) {
      var point=nearestFramePoint(chart.__framePoints,chart.__rangeSource.seconds(x));
      return point ? Math.round(timeToCategoryIndex(_catTimes,point.time)) : null;
    }
    // v66：ECharts 5.5.0 正向换算中 {xAxisIndex:0} 会返回 null；
    // series/grid finder 可正确返回类目索引。反向 convertToPixel 仍保持 xAxis finder。
    var finders = [{ seriesIndex: 0 }, { gridIndex: 0 }];
    var probeResults = [];
    for (var i = 0; i < finders.length; i++) {
      try {
        var pt = chart.convertFromPixel(finders[i], [x, y]);
        probeResults.push(JSON.stringify(finders[i]) + ' => ' + JSON.stringify(pt));
        if (pt && typeof pt[0] === 'number' && isFinite(pt[0])) {
          return Math.max(0, Math.min(Math.round(pt[0]), n - 1));
        }
      } catch (e) {
        probeResults.push(JSON.stringify(finders[i]) + ' => throw ' + String(e));
      }
    }
    if (!_probeWarned) {
      _probeWarned = true;
      console.warn('[PerfCollect] convertFromPixel finder 返回无效值，改用 grid 兜底换算：' +
                   probeResults.join('；'));
    }
    var w = dom.clientWidth || dom.getBoundingClientRect().width;
    if (!(w > 0)) return null;
    return pixelToIdx(x, w, n, GRID_PAD.left, GRID_PAD.right);
  }

  // v58：显示索引 → 全量索引（降采样后 _pinRows 仍为全量，快照取数需换算）
  function _pinFullIdx(idx) { return _dispIdx ? _dispIdx[idx] : idx; }

  function pinClickTarget(current, next) {
    return current === next ? null : next;
  }

  function _pinLockAll(idx,frame) {
    _pinIdx = idx;
    _pinFramePoint = frame || null;
    _pinCharts.forEach(function (c) {
      if (!c) return;
      var dom = c.getDom();
      var line = dom.querySelector('.pin-line');
      if (!line) {
        line = document.createElement('div');
        line.className = 'pin-line';
        dom.appendChild(line);
      }
      // v99：点击只负责确定最近采样索引；蓝线必须回到该采样点的类目坐标。
      // 原先保留原始点击像素会让蓝线与 ECharts 白线命中同一数据却不重叠。
      _pinPlaceLine(c, line, idx);
    });
    _pinShowData(idx, null);   // 浮层与蓝线共同吸附到命中的采样点
    _pinNotify(_buildPinSnapshot(_pinRows[_pinFullIdx(idx)],_pinFramePoint));
  }

  // 锁定时刻各模块数据浮层（仿 tooltip 样式，DOM 实现，独立于 ECharts tooltip 不与白线冲突）
  var _pinRows = [];
  // v46：按数值降序排数据项——哪个数值更高就显示在上面（用户原话"白线停在哪，哪个数值高就显示在最上面"）。
  // 各图单位不同（FPS/Jank%/CPU%/MB/KB/s/°C/V），统一按"显示数值大小"比较即可，无需单位换算。
  function _pinSortParts(items, suffix) {
    var valid = items.filter(function (it) {
      return it && typeof it[0] === 'number' && isFinite(it[0]);
    });
    valid.sort(function (a, b) { return b[0] - a[0]; });
    var text = valid.map(function (it) { return it[1]; }).join(' · ');
    return text ? (text + (suffix || '')) : '';
  }
  // v76：新数据优先使用 FPS 短窗聚合；旧 JSONL 无 summary 时保持原字段口径。
  function fpsMetric(row, key) {
    var f = row && row.fps ? row.fps : {};
    var s = row && row.fps_window_summary ? row.fps_window_summary : {};
    var summaryKey = null;
    if (key === 'jank_rate') summaryKey = 'jank_rate';
    else if (key === 'frame_p95_ms') summaryKey = 'frame_p95_peak_ms';
    else if (key === 'frame_max_ms') summaryKey = 'frame_max_peak_ms';
    if (summaryKey && typeof s[summaryKey] === 'number' && isFinite(s[summaryKey])) {
      return s[summaryKey];
    }
    return (typeof f[key] === 'number' && isFinite(f[key])) ? f[key] : null;
  }

  function hasFpsWindowSummary(rows) {
    return (rows || []).some(function (r) {
      return r && r.fps_window_summary && r.fps_window_summary.window_count > 0;
    });
  }

  var _PIN_FIELDS = {
    'chart-fps': function(row, framePoint) { return framePinText(row, framePoint); },
    'chart-frametime': function (r) { var f = r.fps || {}; return _pinSortParts([
      [f.frame_p50_ms, 'P50 ' + f.frame_p50_ms + 'ms'],
      [fpsMetric(r, 'frame_p95_ms'), 'P95 ' + fpsMetric(r, 'frame_p95_ms') + 'ms'],
      [fpsMetric(r, 'frame_max_ms'), 'Max ' + fpsMetric(r, 'frame_max_ms') + 'ms'],
    ]); },
    'chart-cpu':       function (r) { var c = r.cpu || {}; var ofTotal = (_cores && c.cpu_proc_pct != null) ? c.cpu_proc_pct / _cores : null; return _pinSortParts([
      [c.cpu_total_pct, '总 ' + c.cpu_total_pct + '%'],
      [c.cpu_proc_pct, '进程 ' + c.cpu_proc_pct + '%'],
      [ofTotal, ofTotal != null ? '占整机 ' + ofTotal.toFixed(1) + '%' : null],
    ]); },
    'chart-mem':       function (r) { var m = r.mem || {}; return _pinSortParts([
      [m.pss_kb != null ? m.pss_kb / 1024 : null, m.pss_kb != null ? 'PSS ' + (m.pss_kb / 1024).toFixed(1) + 'MB' : null],
      [m.vmrss_kb != null ? m.vmrss_kb / 1024 : null, m.vmrss_kb != null ? 'RSS ' + (m.vmrss_kb / 1024).toFixed(1) + 'MB' : null],
    ]); },
    'chart-net':       function (r) { var n = r.net || {}; return _pinSortParts([
      [n.rx_kbps, downLabel + ' ' + n.rx_kbps],
      [n.tx_kbps, upLabel + ' ' + n.tx_kbps],
    ], ' KB/s'); },
    'chart-temp':      function (r) { var t = r.therm || {}; return _pinSortParts([
      [t.temp_c, t.temp_c + '°C'],
    ]); },
  };
  function setPinData(rows) { _pinRows = rows || []; }

  // v52（需求 B）：锁定时刻全指标快照条——挂一个可空钩子，锁定/解锁时由 app.js
  // 在**同一处**通知外部（report.html 注册）。锁定传快照对象、解锁传 null。
  // 这样 report.html 顶部快照条与蓝线锁定状态严格同步，不存在两处逻辑分叉。
  var _pinHook = null;
  function setPinHook(fn) { _pinHook = (typeof fn === 'function') ? fn : null; }
  function _pinNotify(snapshot) { if (_pinHook) { try { _pinHook(snapshot); } catch (e) {} } }

  // 拼锁定时刻的全指标快照（口径与 _PIN_FIELDS 完全同源，数值/文本一致）。
  // v54（可读性）：按模块分组多行——groups 顺序固定（FPS→帧时间→CPU→内存→网络→温度），
  // 组内仍按数值降序。返回 { t:'12.3s', groups:[{name,text},...], text:'...'(兼容拼接) }；
  // 无行数据/无任何有效指标返回 null。
  function pinItem(label, value, color, note) {
    return {label:label, value:value, color:value === '—' ? '' : color, note:note || '',
      text:(label ? label+' ' : '')+value+(note || '')};
  }

  function framePinGroup(name, point) {
    function count(value) { return Number.isSafeInteger(value) ? value + ' 次' : '—'; }
    var items = [
      pinItem('FPS',formatFps(point.fps),COLORS.fps),
      pinItem('Jank',count(point.jank),point.jank > 0 && validBigCount(point) === null ? COLORS.unsplitJank : COLORS.jank),
      pinItem('其中 BigJank',count(point.big),COLORS.bigjank)
    ];
    if(point.frameNote) items.push({text:point.frameNote});
    return {name:name, items:items, text:items[0].text+' · '+items[1].text+'，'+items[2].text+(point.frameNote?' · '+point.frameNote:'')};
  }

  function framePinText(row, point) {
    if (!point) {
      var points = androidFrameRow(row);
      point = points[points.length - 1];
    }
    if (!point) return '';
    return framePinGroup('帧率与卡顿', point).text;
  }

  function _buildPinSnapshot(row, framePoint) {
    if (!row) return null;
    row=window.PerfMetricContract.androidPoint(row);
    var f = row.fps || {}, c = row.cpu || {}, m = row.mem || {}, n = row.net || {}, th = row.therm || {};
    // 每项 [数值, 文本]；数值仅用于组内排序（与 _pinSortParts 同口径），null 项过滤
    function push(arr, v, color, label, value, key) {
      if (v != null && isFinite(v)) arr.push([v,pinItem(label,value,color,row.held?.has(key)?heldLabel:'')]);
    }
    function group(name, arr, fixedOrder) {
      if (!fixedOrder) arr.sort(function (a, b) { return b[0] - a[0]; });
      var items = arr.map(function (it) { return it[1]; });
      return items.length ? {name:name, items:items, text:items.map(item=>item.text).join(' · ')} : null;
    }
    var gpuG = [], ftG = [], cpuG = [], memG = [], netG = [], tempG = [];
    var frame = framePoint || androidFrameRow(row).at(-1);
    var frameP95 = fpsMetric(row, 'frame_p95_ms');
    var frameMax = fpsMetric(row, 'frame_max_ms');
    push(ftG, f.frame_p50_ms, COLORS.p50, 'P50',f.frame_p50_ms+'ms');
    push(ftG, frameP95, COLORS.p95, 'P95',frameP95+'ms');
    push(ftG, frameMax, COLORS.max, 'Max',frameMax+'ms');
    push(cpuG, c.cpu_total_pct, COLORS.cpu_total, 'CPU总',c.cpu_total_pct+'%','cpu_total_pct');
    push(cpuG, c.cpu_proc_pct, COLORS.cpu_proc, 'CPU进程',c.cpu_proc_pct+'%','cpu_proc_pct');
    if (_cores && c.cpu_proc_pct != null) push(cpuG, c.cpu_proc_pct / _cores, COLORS.cpu_proc_of_total, '占整机',(c.cpu_proc_pct / _cores).toFixed(1)+'%','cpu_proc_pct');
    if (m.pss_kb != null) push(memG, m.pss_kb / 1024, COLORS.pss, 'PSS',(m.pss_kb / 1024).toFixed(1)+'MB','pss_kb');
    if (m.vmrss_kb != null) push(memG, m.vmrss_kb / 1024, COLORS.rss, 'RSS',(m.vmrss_kb / 1024).toFixed(1)+'MB','vmrss_kb');
    if(row.gpu) {
      push(gpuG,row.gpu.load_pct,COLORS.gpuLoad,'GPU 负载',row.gpu.load_pct+' %','load_pct');
    }
    push(netG, n.rx_kbps, COLORS.rx, downLabel,n.rx_kbps+' KB/s','rx_kbps');
    push(netG, n.tx_kbps, COLORS.tx, upLabel,n.tx_kbps+' KB/s','tx_kbps');
    push(tempG, th.temp_c, COLORS.temp, '',th.temp_c+'°C','temp_c');

    var groups = [frame ? framePinGroup('帧率与卡顿', frame) : null, group('帧时间', ftG), group('CPU', cpuG),
                  group('内存', memG), group('网络', netG, true), group('温度', tempG), group('整机 GPU',gpuG)]
                 .filter(Boolean);
    if (!groups.length) return null;
    var timeMs = framePoint ? framePoint.time * 1000 : row.t_ms;
    var t = timeMs != null ? (timeMs / 1000).toFixed(1) + 's' : '';
    return { t: t, t_ms: timeMs, groups: groups,
             text: groups.map(function (g) { return g.text; }).join(' · ') };
  }
  function _pinShowData(idx, localX) {
    // 历史页在顶部统一展示锁定快照；实时页继续使用原图内数据提示。
    if (document.getElementById('history-inspector') || document.getElementById('pin-snapshot')) return;
    var row = _pinRows[_pinFullIdx(idx)];   // v58：显示索引 → 全量行
    if (!row) return;
    _pinCharts.forEach(function (c) {
      if (!c) return;
      var dom = c.getDom();
      var fn = _PIN_FIELDS[dom.id];
      var t = _pinFramePoint && c.__framePoints ? _pinFramePoint.time.toFixed(1)+'s' :
        row.t_ms != null ? (row.t_ms / 1000).toFixed(1) + 's' : '';

      // ① 标题行右侧数据卡（V22 效果，稳定常驻展示）
      var card = dom.parentElement;
      if (card) {
        var head = card.querySelector('.chart-head');
        if (head) {
          var pd = head.querySelector('.pin-data');
          if (fn) {
            if (!pd) {
              pd = document.createElement('span');
              pd.className = 'pin-data';
              head.appendChild(pd);
            }
            pd.textContent = '📌 t=' + t + ' ' + fn(row,_pinFramePoint);
            pd.style.display = 'inline-block';
          } else if (pd) {
            pd.style.display = 'none';
          }
        }
      }

      // ② 蓝线旁浮层（V23 当前效果，跟随蓝线定位）
      var tip = dom.querySelector('.pin-tip');
      if (!fn) { if (tip) tip.style.display = 'none'; return; }
      if (!tip) {
        tip = document.createElement('div');
        tip.className = 'pin-tip';
        dom.appendChild(tip);
      }
      tip.textContent = 't=' + t + '\n' + fn(row,_pinFramePoint);
      tip.style.display = 'block';
      _pinPlaceTip(c, tip, idx, localX);   // v58：抽成独立函数，缩放后复用重定位
    });
  }

  // 浮层定位：跟随蓝线像素 x（优先点击像素 localX，否则 convertToPixel 换算），右缘溢出翻转到线左侧
  function _pinPlaceTip(chart, tip, idx, localX) {
    var dom = chart.getDom();
    var w = dom.clientWidth || dom.getBoundingClientRect().width;
    var x = (typeof localX === 'number' && isFinite(localX)) ? Math.round(localX) : null;
    if (x === null) {
      try {
        var px = pinPixel(chart,idx);
        if (typeof px === 'number' && isFinite(px)) x = px;
      } catch (e) {}
    }
    if (x === null) {
      var n = _catTimes.length || 1;   // v58：用缓存类目数，避免 getOption
      try { x = Math.round(idxToPixel(idx, w, n, GRID_PAD.left, GRID_PAD.right)); }
      catch (e) { x = GRID_PAD.left; }
    }
    var tw = tip.offsetWidth || 150;
    var left = x + 10;
    if (left + tw > w - 4) left = Math.max(4, x - tw - 10);
    tip.style.left = left + 'px';
  }

  function pinPixel(chart,idx) {
    var axisValue=idx;
    if(chart.__framePoints) {
      var row=_pinRows[_pinFullIdx(idx)];
      axisValue=chart.__frameX(_pinFramePoint ? _pinFramePoint.time : row ? row.t_ms/1000 : Number(_catTimes[idx]));
    }
    return chart.convertToPixel({xAxisIndex:0},axisValue);
  }

  function _pinPlaceLine(chart, line, idx) {
    var x = null;
    try {
      var px = pinPixel(chart,idx);
      if (typeof px === 'number' && isFinite(px)) x = px;
    } catch (e) {}
    if (x === null) {
      var n = _catTimes.length || 1;   // v58：用缓存类目数，避免 getOption
      var dom = chart.getDom();
      var w = dom.clientWidth || dom.getBoundingClientRect().width;
      x = Math.round(idxToPixel(idx, w, n, GRID_PAD.left, GRID_PAD.right));
    }
    if (window.PerfCharts.presentHistoryPin) placeHistoryLine(chart, line, x);
    else line.style.left = (x | 0) + 'px';
  }

  // History grids have fixed margins. Express a selected pixel as a fraction
  // of the plot so the line follows both directions of a dock transition.
  function placeHistoryLine(chart, line, x) {
    var grid = chart.getModel().getComponent('grid')?.coordinateSystem?.getRect();
    if (!grid?.width || !Number.isFinite(x) || x < grid.x - .5 || x > grid.x + grid.width + .5) {
      line.style.left = '-9999px';
      return;
    }
    var fraction = (x - grid.x) / grid.width;
    var margin = grid.x - fraction * (chart.getWidth() - grid.width);
    line.style.left = 'calc(' + (fraction * 100) + '% + ' + margin + 'px)';
  }

  function _pinUnlockAll() {
    clearChartRange();
    _pinIdx = null;
    _pinFramePoint = null;
    document.querySelectorAll('.pin-line').forEach(function (l) { l.style.left = '-9999px'; });
    document.querySelectorAll('.pin-tip').forEach(function (tip) { tip.style.display = 'none'; });
    document.querySelectorAll('.pin-data').forEach(function (pd) { pd.style.display = 'none'; });
    _pinNotify(null);   // v52（需求 B）：解锁 → 通知快照条隐藏
  }

  // ---------------- 自定义时间拖动条（2026-08-14 v28，PerfCollect 云端风格） ----------------
  // 弃用 ECharts 自带 slider，自写小型 HTML 拖动条：
  //   - 体积小（高 14px）；按下即拖，无需精确抓手柄
  //   - 两端细蓝色竖条 = 缩放；中间选区拖动 = 平移；点击选区外 = 窗口跳转到点击处
  //   - 拖动时图表实时跟随；所有图表共享同一窗口（一个拖动条操作全部联动）
  // v48（UI优化 3.1）：支持"全局单条"模式——传 mountEl 时只建 1 个条挂到该容器
  //   （所有图共用 _dz 状态，本就全联动），省去 6 份重复波形与 6 个挂点；
  //   不传（老调用兼容）保持"每图一条"。
  // v48（UI优化 3.2）：事件改 Pointer Events（mouse+touch 统一），触屏可用；
  //   不支持 PointerEvent 的环境回退原 mouse 事件。
  var _dz = { start: 0, end: 100, charts: [], rows: [], sliders: [], n: 0 };
  var _zoomLabelTimeline = null;

  function createTimeSliders(charts, rows, mountEl) {
    var list = [];
    if (Array.isArray(charts)) list = charts.filter(Boolean);
    else list = Object.keys(charts).map(function (k) { return charts[k]; }).filter(Boolean);
    if (!list.length || !rows.length) return;
    // 清理旧拖动条（含全局容器里的）
    _dz.sliders.forEach(function (s) { if (s && s.parentNode) s.parentNode.removeChild(s); });
    _dz.sliders = [];
    _dz.charts = list;
    _dz.rows = rows;
    _dz.n = rows.length;
    _dz.start = 0;
    _dz.end = 100;
    if (mountEl) {
      // 全局单条：波形用首图数据（fps 通常最满），挂到指定容器
      var el = _buildSlider(list[0]);
      mountEl.appendChild(el);
      _dz.sliders.push(el);
    } else {
      list.forEach(function (chart) {
        if (!chart) return;
        var e = _buildSlider(chart);
        var dom = chart.getDom();
        if (dom.parentNode) dom.parentNode.appendChild(e);   // 老行为：每图卡内一条
        _dz.sliders.push(e);
      });
    }
    // Wait for every slider to be mounted before reading its canvas dimensions.
    _dz.sliders.forEach(_drawWave);
    _renderAllSliders();
  }

  function _buildSlider(chart) {
    var el = createSliderElements().root;
    el._chart = chart;
    _bindSlider(el);
    bindTimeKeys(el, _dz, function(start,end){
      _dz.start=start; _dz.end=end;
      _renderAllSliders();
      _applyZoom();
    });
    return el;
  }

  function _bindSlider(el) {
    // v48（UI优化 3.2）：Pointer Events 统一 mouse/touch；capture 指针后
    // 拖出元素外也能收到 move；touch-action:none 已在 .pd-slider 上（防页面滚动抢手势）
    var hasPointer = typeof window.PointerEvent !== 'undefined';
    var down = hasPointer ? 'pointerdown' : 'mousedown';
    var move = hasPointer ? 'pointermove' : 'mousemove';
    var up = hasPointer ? 'pointerup' : 'mouseup';
    el.addEventListener(down, function (e) {
      if (hasPointer && e.isPrimary === false) return;   // 多指：只用首个触点
      e.preventDefault();
      try { el.setPointerCapture(e.pointerId); } catch (err) {}
      var rect = el.getBoundingClientRect();
      if (rect.width <= 0) return;
      var ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      var pct = ratio * 100;
      var start = _dz.start, end = _dz.end;
      var mode;
      var hit = 2.5;   // 手柄命中放宽（%），好抓
      if (Math.abs(pct - start) <= hit) mode = 'resizeL';
      else if (Math.abs(pct - end) <= hit) mode = 'resizeR';
      else if (pct >= start && pct <= end) mode = 'move';
      else {
        // 点击选区外：窗口跳转（保持宽度，中心对齐点击处）
        var centered=centerTimeRange(start,end,pct);
        _dz.start=centered.start;_dz.end=centered.end;
        mode = 'move';
      }
      var dragStartPct = pct;
      var baseStart = _dz.start, baseEnd = _dz.end;

      function onMove(ev) {
        var r2 = el.getBoundingClientRect();
        var p2 = Math.max(0, Math.min(1, (ev.clientX - r2.left) / r2.width)) * 100;
        var delta = p2 - dragStartPct;
        var range=moveTimeRange(baseStart,baseEnd,mode,delta);
        _dz.start=range.start;_dz.end=range.end;
        _syncDragUI();   // v29：rAF 节流合并渲染，避免 mousemove 高频触发 6 图重绘
      }
      function onUp() {
        document.removeEventListener(move, onMove);
        document.removeEventListener(up, onUp);
        _applyZoom();   // v30：松手强制应用最终窗口（防最后奇数帧图表未更新）
      }
      document.addEventListener(move, onMove);
      document.addEventListener(up, onUp);
      _syncDragUI();
    });
  }

  function _drawWave(el) {
    // Reuse the same full-series positions and gap sentinels as the chart.
    // getOption() would deep-copy every series, including the Jank bars.
    var chart=el._chart, model=chart.getModel();
    var data=model?.getSeriesByIndex(0)?.option.data;
    if(!data?.length)return;
    var axis=model.getComponent('xAxis',0).option;
    var xy=Array.isArray(data[0]);
    paintTimeWave(el.querySelector('.pd-wave'), data, xy?axis.min:0, xy?axis.max:data.length-1);
  }

  function paintTimeWave(canvas, data, start, end) {
    if(!canvas || !canvas.clientWidth || !canvas.clientHeight)return;
    var w=canvas.clientWidth,h=canvas.clientHeight,dpr=window.devicePixelRatio||1;
    canvas.width=Math.round(w*dpr); canvas.height=Math.round(h*dpr);
    var ctx=canvas.getContext('2d');
    ctx.scale(dpr,dpr);
    var lo=Infinity,hi=-Infinity;
    function value(row){return Array.isArray(row)?row[1]:row?.value??row;}
    data.forEach(function(row){
      var v=value(row);
      if(Number.isFinite(v)){lo=Math.min(lo,v);hi=Math.max(hi,v);}
    });
    if(!Number.isFinite(lo))return;
    var first=true;
    ctx.beginPath();
    data.forEach(function(row,i){
      var v=value(row);
      if(!Number.isFinite(v)){first=true;return;}
      var x=((Array.isArray(row)?row[0]:i)-start)/(end-start||1)*w;
      var y=h-2-(v-lo)/(hi-lo||1)*(h-4);
      if(first){ctx.moveTo(x,y);first=false;}else ctx.lineTo(x,y);
    });
    ctx.strokeStyle='rgba(79,195,247,.55)';ctx.lineWidth=1;ctx.stroke();
  }

  function bindTimeKeys(slider,state,apply) {
    slider.tabIndex=0;
    slider.setAttribute('role','group');
    slider.setAttribute('aria-label','报告时间范围，方向键平移，减号缩小范围，加号扩大范围，Home复位');
    slider.onkeydown=function(e){
      if(e.ctrlKey || e.metaKey || e.altKey)return;
      var width=state.end-state.start, start=state.start;
      if(e.key==='Home'){width=100;start=0;}
      else if(e.key==='ArrowLeft'||e.key==='ArrowRight')start+=width*(e.key==='ArrowLeft'?-.1:.1);
      else if(e.key==='-'||e.key==='+'||e.key==='='){
        width=Math.min(100,Math.max(5,width*(e.key==='-'?.8:1.25)));
        start=(state.start+state.end-width)/2;
      }else return;
      e.preventDefault();
      start=Math.max(0,Math.min(100-width,start));
      apply(start,start+width);
    };
  }

  // v30 性能优化升级：拖动条 UI 与图表渲染分离频率——
  //   滑块/选区/手柄用 CSS 更新（极廉价），跟随 rAF 每帧(60fps)；
  //   图表缩放重绘较贵，每隔一帧应用一次(~30fps)，观感无差异但重绘负载减半。
  //   松手时强制应用最终窗口，保证最终状态精确。
  var _rafPending = false;
  var _dragFrame = 0;
  function _syncDragUI() {
    if (_rafPending) return;
    _rafPending = true;
    requestAnimationFrame(function () {
      _rafPending = false;
      _renderAllSliders();      // 60fps：CSS 移动，廉价
      _dragFrame++;
      if (_dragFrame % 2 === 1) _applyZoom();   // 30fps：图表重绘，负载减半
    });
  }

  function _renderAllSliders() {
    _dz.sliders.forEach(function (el) {
      if (!el) return;
      var sel = el.querySelector('.pd-selection');
      var hl = el.querySelector('.pd-handle-l');
      var hr = el.querySelector('.pd-handle-r');
      if (!sel || !hl || !hr) return;
      el.setAttribute('aria-valuetext',_dz.start.toFixed(1)+'% 至 '+_dz.end.toFixed(1)+'%');
      paintTimeRange(_dz.start,_dz.end,{selection:sel,left:hl,right:hr});
    });
  }

  function _applyZoom() {
    // v58：缩放窗口时长（秒）——供 axisLabel formatter 判断刻度精度，替代 getOption().dataZoom
    _zoomWindowSec = (_dz.end - _dz.start) / 100 * _totalDurSec;
    _dz.charts.forEach(zoomChart);
    _refreshPinAfterZoom();
    if (_zoomLabelTimeline) {
      renderLabelTimeline(_zoomLabelTimeline.elId, _zoomLabelTimeline.rows,
                          _zoomLabelTimeline.annotations, _zoomLabelTimeline.options);
    }
  }

  function zoomChart(c) {
      try {
        // animation:false → 缩放无过渡动画，拖动即时生效不滞后（v29）
        var start=_dz.start,end=_dz.end;
        if(c.__framePoints && _catTimes.length) {
          var windowIdx=zoomCategoryWindow(_catTimes.length,start,end);
          // The visible Android category axis rounds its end points and leaves
          // half a band on each edge. Include exactly those bands on the data axis.
          c.dispatchAction({type:'dataZoom',batch:[
            {dataZoomIndex:1,start:start,end:end},
            {dataZoomIndex:0,start:100*Math.round(windowIdx.start)/_catTimes.length,
              end:100*(Math.round(windowIdx.end)+1)/_catTimes.length}
          ],escapeConnect:true,animation:false});
          return;
        }
        c.dispatchAction({type:'dataZoom',dataZoomIndex:0,start:start,end:end,
                          escapeConnect:true,animation:false});
      } catch (e) {}
  }

  // v100：缩放/平移后按当前视图重定位锁定蓝线/浮层；锁定点被窗口排除时只隐藏
  // 图内元素，顶部锁定快照保持不变，避免追加/移除警告行导致整页上下抖动。
  function _refreshPinAfterZoom() {
    if (_pinIdx === null) return;
    var n = _dispIdx ? _dispIdx.length : _pinRows.length;
    if (!n) return;
    var windowIdx = zoomCategoryWindow(n, _dz.start, _dz.end);
    var visible = _pinIdx >= windowIdx.start && _pinIdx <= windowIdx.end;
    _pinCharts.forEach(function (c) {
      if (!c) return;
      var dom = c.getDom();
      var within=visible;
      if(c.__framePoints && _pinFramePoint) {
        var bounds=c.getModel().getComponent('xAxis',0).axis.scale.getExtent();
        var position=c.__frameX(_pinFramePoint.time);
        within=position>=bounds[0] && position<=bounds[1];
      }
      var line = dom.querySelector('.pin-line');
      if (!line && within) {
        line = document.createElement('div');
        line.className = 'pin-line';
        dom.appendChild(line);
      }
      if (line) {
        if (within) { _pinPlaceLine(c, line, _pinIdx); line.style.display = ''; }
        else line.style.left = '-9999px';   // 窗口外 → 隐藏蓝线
      }
      var tip = dom.querySelector('.pin-tip');
      if (tip) {
        if (within) { tip.style.display = 'block'; _pinPlaceTip(c, tip, _pinIdx, null); }
        else tip.style.display = 'none';
      }
    });
  }

  function clearTimeSliders() {
    _dz.sliders.forEach(function (s) { if (s && s.parentNode) s.parentNode.removeChild(s); });
    _dz.sliders = [];
  }

  function clean(arr) {
    return arr.filter(function (v) { return typeof v === 'number' && isFinite(v); });
  }

  function avg(arr) { var a = clean(arr); return a.length ? a.reduce(function (s, v) { return s + v; }, 0) / a.length : null; }

  function freshSeries(rows, key, getter) {
    return series(rows, function (r) {
      return metricIsFresh(r, key) ? getter(r) : null;
    });
  }
  // 极值用循环归约（不用 Math.min/max.apply：长报告数十万点时参数展开抛
  // RangeError: Maximum call stack size exceeded，导致统计栏整体崩溃）
  function min(arr) {
    var a = clean(arr);
    if (!a.length) return null;
    var m = a[0];
    for (var i = 1; i < a.length; i++) { if (a[i] < m) m = a[i]; }
    return m;
  }
  function max(arr) {
    var a = clean(arr);
    if (!a.length) return null;
    var m = a[0];
    for (var i = 1; i < a.length; i++) { if (a[i] > m) m = a[i]; }
    return m;
  }
  function p95(arr) {
    var a = clean(arr).slice().sort(function (x, y) { return x - y; });
    if (!a.length) return null;
    var idx = Math.ceil(a.length * 0.95) - 1;
    return a[Math.max(0, Math.min(idx, a.length - 1))];
  }

  // v41：把 jsonl 原始行清洗为"纯采样点"并抽出 meta 行的核数。
  // meta / target_switch 等 event 行（无 t_ms、无 fps/cpu 字段）不参与绘图与统计，
  // 否则会在 x 轴塞进 NaN 类目、污染帧/CPU 等系列；核数从 {"event":"meta","cores":N} 提取。
  // 返回 { rows: [...], cores: <number|null> }；cores 已同步 setCores。
  function prepareRows(raw) {
    var rows = [], cores = null, device = null, targetSwitched = false;
    (raw || []).forEach(function (r) {
      if (!r || typeof r !== 'object') return;
      if (r.event) {
        if (r.event === 'target_switch') targetSwitched = true;
        if (r.event === 'meta') {
          if (r.cores) {
            var c = parseInt(r.cores, 10);
            if (isFinite(c) && c > 0) cores = c;
          }
          if (r.device && typeof r.device === 'object') device = r.device;
        }
        return;   // event 行（meta / target_switch）不当作采样点
      }
      rows.push(r);
    });
    setCores(cores);   // 无论是否读到都重置：避免切到无 meta 行的报告时沿用上一份的核数
    return { rows: rows, cores: cores, device: device, targetSwitched: targetSwitched };
  }

  // v47：设备信息结构化 → 行数组 [{label, value}, ...]，历史看板 meta 区**分行分字段**显示。
  //   - 设备行：市场名优先（无市场名用型号代码）；型号代码与市场名不同则附 " (型号代码)"
  //   - 系统行：system_version（缺失则省略，不根据当前设备补旧报告）
  //   - 芯片行：cpu_hardware · cpu_max_freq_mhz(MHz) · N 核 —— 缺哪个跳哪个；
  //     核数仅随芯片信息出现（避免无芯片信息时孤零零一行"8 核"）
  //   - 分辨率行：screen_resolution
  // 某行 value 为空则整行不返回；device 无有效字段返回 []。
  // 值来自真机 getprop，渲染方必须转义（见 report.html：全部走 textContent 建节点）。
  function deviceDisplayName(device, excluded) {
    if (!device) return '';
    var privateIds = [device.identity, device.serial].concat(excluded || []);
    return [device.market_name, device.model, device.model_code].find(function(value) {
      return typeof value === 'string' && value.trim() && !privateIds.includes(value);
    }) || '';
  }
  // Exact ProductType catalog from https://api.appledb.dev/device/main.json (2026-11-25).
  // Standard and Pro models can report the same HardwarePlatform.
  var appleChipByModel = new Map();
  [
    ['A10', 'iPad7,11 iPad7,12 iPad7,5 iPad7,6 iPhone9,1 iPhone9,2 iPhone9,3 iPhone9,4 iPod9,1'],
    ['A10X', 'iPad7,1 iPad7,2 iPad7,3 iPad7,4'],
    ['A11', 'iPhone10,1 iPhone10,2 iPhone10,3 iPhone10,4 iPhone10,5 iPhone10,6'],
    ['A12', 'iPad11,1 iPad11,2 iPad11,3 iPad11,4 iPad11,6 iPad11,7 iPhone11,2 iPhone11,4 iPhone11,6 iPhone11,8'],
    ['A12X', 'iPad8,1 iPad8,2 iPad8,3 iPad8,4 iPad8,5 iPad8,6 iPad8,7 iPad8,8'],
    ['A12Z', 'iPad8,10 iPad8,11 iPad8,12 iPad8,9'],
    ['A13', 'iPad12,1 iPad12,2 iPhone12,1 iPhone12,3 iPhone12,5 iPhone12,8'],
    ['A14', 'iPad13,1 iPad13,18 iPad13,19 iPad13,2 iPad13,20 iPad13,21 iPhone13,1 iPhone13,2 iPhone13,3 iPhone13,4'],
    ['A15', 'iPad14,1 iPad14,2 iPhone14,2 iPhone14,3 iPhone14,4 iPhone14,5 iPhone14,6 iPhone14,7 iPhone14,8'],
    ['A16', 'iPad15,7 iPad15,8 iPhone15,2 iPhone15,3 iPhone15,4 iPhone15,5'],
    ['A17 Pro', 'iPad16,1 iPad16,2 iPhone16,1 iPhone16,2'],
    ['A18', 'iPhone17,3 iPhone17,4 iPhone17,5'],
    ['A18 Pro', 'iPhone17,1 iPhone17,2'],
    ['A19', 'iPhone18,3 iPhone18,5'],
    ['A19 Pro', 'iPhone18,1 iPhone18,2 iPhone18,4'],
    ['A20 Pro', 'iPad19,1 iPad19,2 iPhone19,2 iPhone19,3 iPhone19,4 iPhone19,7'],
    ['A4', 'iPad1,1 iPhone3,1 iPhone3,2 iPhone3,3 iPod4,1'],
    ['A5', 'iPad2,1 iPad2,2 iPad2,3 iPad2,4 iPad2,5 iPad2,6 iPad2,7 iPhone4,1 iPod5,1'],
    ['A5X', 'iPad3,1 iPad3,2 iPad3,3'],
    ['A6', 'iPhone5,1 iPhone5,2 iPhone5,3 iPhone5,4'],
    ['A6X', 'iPad3,4 iPad3,5 iPad3,6'],
    ['A7', 'iPad4,1 iPad4,2 iPad4,3 iPad4,4 iPad4,5 iPad4,6 iPad4,7 iPad4,8 iPad4,9 iPhone6,1 iPhone6,2'],
    ['A8', 'iPad5,1 iPad5,2 iPhone7,1 iPhone7,2 iPod7,1'],
    ['A8X', 'iPad5,3 iPad5,4 iPad5,5 iPad5,6'],
    ['A9', 'iPad6,1 iPad6,11 iPad6,12 iPad6,2 iPhone8,1 iPhone8,2 iPhone8,4'],
    ['A9X', 'iPad6,3 iPad6,4 iPad6,7 iPad6,8'],
    ['M1', 'iPad13,10 iPad13,11 iPad13,16 iPad13,17 iPad13,4 iPad13,5 iPad13,6 iPad13,7 iPad13,8 iPad13,9'],
    ['M2', 'iPad14,10 iPad14,11 iPad14,3 iPad14,4 iPad14,5 iPad14,6 iPad14,8 iPad14,9'],
    ['M3', 'iPad15,3 iPad15,4 iPad15,5 iPad15,6'],
    ['M4', 'iPad16,10 iPad16,11 iPad16,3 iPad16,4 iPad16,5 iPad16,6 iPad16,8 iPad16,9'],
    ['M5', 'iPad17,1 iPad17,2 iPad17,3 iPad17,4'],
    ['Samsung S5L8720', 'iPod2,1'],
    ['Samsung S5L8900', 'iPhone1,1 iPhone1,2 iPod1,1'],
    ['Samsung S5L8920', 'iPhone2,1'],
    ['Samsung S5L8922', 'iPod3,1'],
  ].forEach(function (entry) {
    entry[1].split(' ').forEach(function (id) { appleChipByModel.set(id, entry[0]); });
  });

  function deviceInfoLines(device, cores) {
    if (!device || typeof device !== 'object') return [];
    var lines = [];
    // ① 设备行
    var name = deviceDisplayName(device);
    if (name) lines.push({ label: '设备', value: name });
    if (device.system_version) lines.push({ label: '系统', value: device.system_version });
    var transport=device.metadata && device.metadata.transport;
    if (!device.connection && transport) {
      var recorded=typeof transport==='string'?transport:transport.value;
      if(recorded)lines.push({label:'连接',value:String(recorded).toUpperCase()});
    }
    if (device.connection && device.connection.label) {
      lines.push({ label: '连接', value: device.connection.label });
    }
    // ② 芯片行（硬件型号 / 主频先组，核数仅在有芯片信息时追加）
    var chip = [];
    var hardware = device.cpu_hardware;
    var appleChip = appleChipByModel.get(device.model);
    if (appleChip) hardware = appleChip;
    else if (hardware && device.metadata && device.metadata.platform === 'ios')
      hardware += '（硬件代号）';
    if (hardware) chip.push(hardware);
    if (device.cpu_max_freq_mhz) chip.push(device.cpu_max_freq_mhz + 'MHz');
    var cpuCount = Number.isInteger(cores) && cores > 0 ? cores : device.cpu_count;
    if (chip.length && Number.isInteger(cpuCount) && cpuCount > 0 && cpuCount <= 4096) chip.push(cpuCount + ' 核');
    else if (!chip.length && Number.isInteger(device.cpu_count) && device.cpu_count > 0 && device.cpu_count <= 4096)
      lines.push({label:'CPU核数',value:device.cpu_count+' 核'});
    if (chip.length) lines.push({ label: '芯片', value: chip.join(' · ') });
    var network=device.network_state;
    if(network && typeof network==='object') {
      var networkParts=[];
      ['default_transport','radio_technology','display_label'].forEach(function(key) {
        var value=network[key];
        if (value === '蜂窝网络' || value === 'cellular' || value === 'mobile') value='移动网络';
        if(typeof value==='string' && value.trim() && value.length<=64 && !networkParts.includes(value.trim())) networkParts.push(value.trim());
      });
      if(!networkParts.length && network.state)networkParts.push(window.PerfNetworkStatus.normalize(network).label);
      if(networkParts.length)lines.push({label:'网络',value:networkParts.join(' · ')});
    }
    // ③ 分辨率行
    if (device.screen_resolution) lines.push({ label: '分辨率', value: device.screen_resolution });
    if(Number.isFinite(device.ram_nominal_gb)&&device.ram_nominal_gb>0)
      lines.push({label:'运行内存',value:device.ram_nominal_gb+'G'});
    return lines;
  }

  function showConnection(root, value, disconnected) {
    var raw = String(value || '未记录');
    var kind = /^(usb|USB 有线|有线USB)$/i.test(raw) ? 'usb' :
      /^(wifi|wi-fi|wireless|network|无线ADB|Wi-Fi 无线)$/i.test(raw) ? 'wifi' : '';
    var text = kind === 'usb' ? 'USB' : kind === 'wifi' ? 'Wi-Fi' : raw;
    root.replaceChildren();
    if (kind) {
      var ns = 'http://www.w3.org/2000/svg';
      var icon = document.createElementNS(ns, 'svg');
      var use = document.createElementNS(ns, 'use');
      use.setAttribute('href', '#icon-' + kind);
      icon.setAttribute('class', 'transport-glyph');
      icon.setAttribute('aria-hidden', 'true');
      icon.appendChild(use);
      root.appendChild(icon);
    }
    root.append(document.createTextNode(text + (disconnected ? '（已断开）' : '')));
  }

  function appendDeviceInfo(parent, device, cores) {
    var rows=deviceInfoLines(device,cores);
    if(!rows.length)return null;
    var box=document.createElement('div');box.className='dev-info';
    rows.forEach(function(row){
      var line=document.createElement('div');line.className='dev-info-line';
      var label=document.createElement('span');label.className='dev-info-label';label.textContent=row.label+'：';
      var value=document.createElement('span');value.className='dev-info-value';value.textContent=row.value;
      if(row.label==='连接')showConnection(value,row.value);
      if(row.label==='网络' && window.PerfNetworkStatus.normalize(device.network_state).kind!=='unknown')window.PerfNetworkStatus.update(value,device.network_state,false);
      line.appendChild(label);line.appendChild(value);box.appendChild(line);
    });
    parent.appendChild(box);return box;
  }

  // 一行版（index.html 状态栏 / 老调用兼容）：基于 deviceInfoLines 重组，不重复逻辑。
  // 缺省字段静默跳过；全空返回空串。
  function formatDeviceInfo(device, cores) {
    var lines = deviceInfoLines(device, cores);
    if (!lines.length) return '';
    return lines.map(function (l) { return l.value; }).join(' · ');
  }

  function frameTails(rows) {
    var ns=[],targets=new Set();
    rows.forEach(function(row){
      var group=row.frame_intervals_ns;
      if(Array.isArray(group) && group.length && group.every(function(v){return Number.isSafeInteger(v)&&v>0;})){
        if(row.target)targets.add(row.target);
        group.forEach(function(v){ns.push(v);});
      }
    });
    if(targets.size>1)return {count:ns.length,p95_ms:null,low1:null,low5:null,mixed_targets:true};
    ns.sort(function(a,b){return b-a;});
    var n=ns.length;
    function low(divisor) {
      var k=Math.ceil(n/divisor),sum=0;
      for(var i=0;i<k;i++)sum+=ns[i];
      return 1e9*k/sum;
    }
    return {count:n,p95_ms:n>=100?ns[Math.floor(n/20)]/1e6:null,
      low1:n>=100?low(100):null,low5:n>=100?low(20):null};
  }
  function frameTailHint(tails) {
    return tails && tails.count >= 100 && tails.count < 1000 ? '逐帧尾部统计低置信' : '';
  }
  function statText(arr, unit, digits, formatValue) {
    var show = formatValue || function(v) { return v.toFixed(digits || 1); };
    var a = clean(arr);
    if (!a.length) return '无数据';
    // 顺序：平均 → 最高 → 最低 → P95（最高/峰值最利于找优化方向）
    var parts = ['平均 ' + show(avg(a)) + unit,
                 '最高 ' + show(max(a)) + unit];
    if (a.length > 1) parts.push('最低 ' + show(min(a)) + unit,
                                 'P95 ' + show(p95(a)) + unit);
    return parts.join(' · ');
  }

  function valueStats(values) {
    var a=clean(values);
    return {count:a.length,mean:avg(a),min:min(a),max:max(a),p95:p95(a)};
  }

  // Historical cards use metric identity so translated titles and report field order
  // cannot move a statistic. Keep separate FPS sources and their scope labels intact.
  var reportResources = [/^cpu[._]/, /^(mem_|memory\.)/, /^(therm_|temperature\.)/];
  var reportMetricOrder = [
    /^fps\.coreprofile_system_graphics$/, /^fps\.object_/, /^fps$/, /^fps\./,
    /^jank$/, /^big_jank$/, /^stutter(?:\.|$)/,
    /^frame_p95_ms$/, /^low1$/, /^low5$/,
    ...reportResources
  ];
  function orderedReportItems(items, fpsCv) {
    function rank(key) {
      if (key.startsWith('jank.')) key = key.endsWith('_big') ? 'big_jank' : 'jank';
      var i = reportMetricOrder.findIndex(pattern => pattern.test(key));
      return i < 0 ? reportMetricOrder.length : i;
    }
    function fieldOrder(item) {
      var fields = /^(mem_|memory\.)/.test(item.key) ? ['max','mean','min'] : ['weighted_mean','mean','min','max','sum'];
      return fields.indexOf(item.field);
    }
    var ordered = items.filter(item => Number.isFinite(item.numericValue)).sort(function(a,b) {
      return rank(a.key) - rank(b.key) || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0) || fieldOrder(a) - fieldOrder(b);
    });
    if(Number.isFinite(fpsCv?.value)){
      var primary=ordered.findIndex(item=>item.key===fpsCv.key && ['mean','weighted_mean'].includes(item.field));
      if(primary>=0)ordered.splice(primary+1,0,{
        key:'fps_cv',field:'cv',sourceKey:fpsCv.key,signature:ordered[primary].signature,
        label:'帧率波动率',numericValue:fpsCv.value,value:fpsCv.value.toFixed(2),unit:'%',
        title:'FPS CV · '+fpsCv.count+' 个有效秒窗'+(fpsCv.estimated?' · 含按观测时长估算的窗口':'')+
          (fpsCv.count<30?' · 样本较少，仅供参考':'')+' · 越低越稳定'
      });
    }
    return ordered;
  }

  function summaryCardHtml(item, resource) {
    return '<div class="item'+(item.hero?' kpi':'')+'"'+(item.key?' data-metric="'+_tooltipEscape(item.key)+'"':'')+
      (resource===true?' data-overview-resource':'')+
      (item.title?' title="'+_tooltipEscape(item.title)+'"':'')+'><div class="k">'+
      _tooltipEscape(item.label)+'</div><div class="v '+_tooltipEscape(item.grade||'')+'">'+
      _tooltipEscape(item.value)+(item.unit?'<small> '+_tooltipEscape(item.unit)+'</small>':'')+'</div>'+
      (item.note?'<div class="metric-note">'+_tooltipEscape(item.note)+'</div>':'')+'</div>';
  }

  function eventDelta(previous, next) {
    return typeof previous==='number' && typeof next==='number' && next>previous ? next-previous : 0;
  }
  function writeSummary(el, items) {
    if(el.childElementCount!==items.length)el.style?.setProperty?.('--overview-count',String(items.length));
    // Only the history page docks a time inspector. Classify once, after
    // filtering unavailable metrics, so pin changes never rebuild the cards.
    let firstResource=-1;
    if(el.closest?.('.history-ui')){
      firstResource=items.findIndex(item=>reportResources.some(test=>test.test(item.key)));
      const frames=firstResource<0?items.length:firstResource;
      el.style.setProperty('--overview-frames',String(frames));
      el.style.setProperty('--overview-resources',String(items.length-frames));
      if(firstResource>0)el.setAttribute('data-overview-split',String(firstResource));
      else el.removeAttribute('data-overview-split');
    }
    el.innerHTML=items.map((item,i)=>summaryCardHtml(item,firstResource>=0&&i>=firstResource)).join('');
  }
  function renderSummaryCards(el, items, session) {
    if(!el)return;
    var old=el._metricEvents;
    if(!old || old.session!==session)old={session:session,counts:{},until:{}};
    items=items||[];
    items.forEach(function(item){if(!item.key||typeof item.eventCount!=='number')return;
      if(eventDelta(old.counts[item.key],item.eventCount)>0)old.until[item.key]=Date.now()+2200;
      old.counts[item.key]=item.eventCount;
    });
    el._metricEvents=old;writeSummary(el,items);
    Array.from(el.children).forEach(function(card){var key=card.getAttribute('data-metric'),until=old.until[key];
      if(until>Date.now()){
        card.classList.add(key.indexOf('big')>=0?'metric-event-big':'metric-event');
        setTimeout(function(){card.classList.remove('metric-event','metric-event-big');},until-Date.now());
      }
    });
  }

  function pinSnapshotHtml(snapshot) {
    if(!snapshot)return '';
    return '<div class="pin-snapshot-label">📌 T='+_tooltipEscape(snapshot.t)+'</div>'+
      (snapshot.groups||[]).map(function(g){return '<div class="pin-snapshot-row"><span class="pin-snapshot-name">'+
        _tooltipEscape(g.name)+'</span><span class="pin-snapshot-text">'+_tooltipEscape(g.text)+'</span></div>';}).join('');
  }

  function createSliderElements() {
    function add(tag,cls,parent){var el=document.createElement(tag);el.className=cls;if(parent)parent.appendChild(el);return el;}
    var root=add('div','pd-slider');
    return {root:root,wave:add('canvas','pd-wave',root),selection:add('div','pd-selection',root),
      left:add('div','pd-handle pd-handle-l',root),right:add('div','pd-handle pd-handle-r',root)};
  }

  function moveTimeRange(start,end,mode,delta) {
    if(mode==='resizeL')return {start:Math.max(0,Math.min(start+delta,end-5)),end:end};
    if(mode==='resizeR')return {start:start,end:Math.min(100,Math.max(end+delta,start+5))};
    var next=Math.max(0,Math.min(100-(end-start),start+delta));
    return {start:next,end:next+end-start};
  }

  function centerTimeRange(start,end,pct) {
    var width=end-start, next=Math.max(0,Math.min(100-width,pct-width/2));
    return {start:next,end:next+width};
  }

  function paintTimeRange(start,end,parts) {
    parts.selection.style.left=start+'%';parts.selection.style.width=(end-start)+'%';
    parts.left.style.left=start+'%';parts.right.style.left=end+'%';
  }

  function timeAxis(rows, idxArr) {
    if (idxArr) {
      return idxArr.map(function (i) { var r = rows[i]; return r && r.t_ms != null ? Math.round(r.t_ms / 100) / 10 : null; });
    }
    return rows.map(function (r) { return r.t_ms != null ? Math.round(r.t_ms / 100) / 10 : null; });
  }
  // v58：series 支持 idxArr（降采样显示索引）——仅对显示数据抽稀，统计仍走全量
  function series(rows, getter, idxArr) {
    function displayValue(row){
      var value=getter(row);
      return row.sourceRow && Number.isFinite(value) && getter(row.sourceRow)==null ? {value:value,held:true} : value;
    }
    // A skipped missing value must still break a long report's displayed line.
    // Statistics continue to use the complete input, independent of display thinning.
    if (idxArr) {
      var previous = -1;
      return idxArr.map(function (i) {
        var value = displayValue(rows[i]);
        for (var j = previous + 1; j < i; j++) {
          if (getter(rows[j]) == null) { value = null; break; }
        }
        previous = i;
        return value;
      });
    }
    return rows.map(displayValue);
  }

  // v58（性能）：等距抽稀——长报告（>max 点）取 max 个显示索引，含首尾点。
  // 类目轴的所有折线共用这些坐标；逐线再次抽稀会使气泡找不到当前类目。
  function _downsampleIndices(n, max) {
    if (n <= max) return null;
    var idx = [];
    var step = (n - 1) / (max - 1);
    for (var i = 0; i < max; i++) {
      var j = Math.round(i * step);
      if (!idx.length || idx[idx.length - 1] !== j) idx.push(j);
    }
    if (idx[idx.length - 1] !== n - 1) idx.push(n - 1);
    return idx;
  }

  // v72：长报告的 6 图 tooltip 联动会在 mousemove 时频繁传播
  // highlight/downplay。ECharts 默认 emphasis 会重画曲线，接近 3000 点时
  // 肉眼可见为线条闪烁。禁用线系列 hover 强调，但保留 axisPointer/
  // tooltip 和跨图白线联动，数据与点击锁定逻辑不变。
  var baseLine = { type: 'line', showSymbol: false, connectNulls: false,
                   lineStyle: { width: 1.6 }, sampling: 'lttb',
                   emphasis: { disabled: true } };

  // v41：集中颜色映射——series 顶层 color（决定 legend 图标色 + tooltip marker 色）
  // 与 lineStyle.color（决定曲线色）必须取同一值，否则会出现"legend 图标一个色、
  // 曲线另一个色、白线 tooltip marker 又一个色"的错位。取值以既有 lineStyle.color 为准，
  // 不改变曲线本身颜色。
  var COLORS = {
    fps: '#4fc3f7', jank: '#ff8a65', bigjank: '#ed535f', unsplitJank: '#d5bf8f',
    p50: '#80deea', p95: '#ffab40', max: '#ef5350',
    cpu_total: '#81c784', cpu_proc: '#ffd54f', cpu_proc_of_total: '#b39ddb',
    pss: '#ba68c8', rss: '#ffca28',
    rx: '#4dd0e1', tx: '#f06292',
    temp: '#ff7043', gpuLoad: '#b39ddb',
  };

  // 核数（cpu_proc_pct ÷ 核数 = 进程占整机%）。实时看板从 /api/status 注入；
  // 历史报告从 jsonl 的 meta 行（{"event":"meta","cores":N}）读出；未知时 null，
  // 此时"进程占整机%"曲线不渲染（renderCpu 内判断）。
  var _cores = null;
  function setCores(n) {
    var v = parseInt(n, 10);
    _cores = (typeof v === 'number' && isFinite(v) && v > 0) ? v : null;
  }

  function baseOption(zoom) {
    var opt = {
      animation: false,
      // v29：禁用缩放/更新的过渡动画（dispatchAction dataZoom 也带 transition），
      // 拖动时间条时图表即时更新、无动画滞后感
      animationDurationUpdate: 0,
      // 绘图区尽量占满：left 给 Y 轴数字+单位，right 保持紧凑
      // bottom 在有时间滑动条时让出空间给 slider
      grid: { left: GRID_PAD.left, right: GRID_PAD.right, top: 34, bottom: 28 },
      tooltip: { trigger: 'axis', confine: true, className: 'perf-axis-tooltip',
        // 跨图联动时立即跟随指针，避免上一个位置的 CSS 过渡与
        // 新一轮 showTip/hideTip 重叠产生视觉抖动。
        transitionDuration: 0,
        axisPointer: { type: 'line', animation: false },
        // v46：白线 tooltip 按数值降序排列（FPS 59 在 Jank 3 上面、进程% 129 在整机% 43 上面）
        order: 'valueDesc',
        valueFormatter: function (v) { return (typeof v === 'number') ? v.toFixed(2) : v; } },
      xAxis: { type: 'category', name: '秒', nameTextStyle: { fontSize: 10 }, axisLabel: { fontSize: 10 } },
      yAxis: { type: 'value', scale: true, axisLabel: { fontSize: 10 } },
      // 图例移到右上角（grid 上方），避免与左侧 Y 轴单位重叠。
      // A short line and solid dot identify the series without a white marker fill.
      legend: {
        top: 4, right: 8, left: 'auto', itemWidth: 24, itemHeight: 10,
        icon: 'path://M0 4H24V6H0Z M17 5A5 5 0 1 1 7 5A5 5 0 1 1 17 5Z',
        itemStyle: { borderWidth: 0 },
        textStyle: { fontSize: 11, color: '#a9b7c6' },
        inactiveColor: 'rgba(255,255,255,0.35)',
      },
    };

    // v28：不再使用 ECharts 自带 slider（交互反人类），改用自定义 HTML 拖动条。
    // 此处只保留一个无 UI 的 inside dataZoom 作为"缩放状态容器"，
    // 自定义拖动条通过 dispatchAction 控制它的 start/end → 图表缩放。
    if (zoom) {
      opt.dataZoom = [
        { type: 'inside', xAxisIndex: 0,
          zoomOnMouseWheel: false, moveOnMouseWheel: false,
          moveOnMouseMove: false, zoomOnMouseMove: false,
          start: 0, end: 100 },
      ];
    }
    return opt;
  }

  function timeAxisTickCount(width) {
    return Math.max(2, Math.min(20, Math.floor((width - GRID_PAD.left - GRID_PAD.right) / 76)));
  }

  function styleTimeAxis(axis, chart, index) {
    var label = Object.assign({}, axis.axisLabel, {
      color: '#abbfce', fontSize: 11, hideOverlap: true
    });
    var styled = Object.assign({}, axis, {
      nameGap: axis.name && axis.name.length > 2 ? 18 : 27,
      nameTextStyle: Object.assign({}, axis.nameTextStyle, {color: '#abbfce', fontSize: 11}),
      axisLabel: label
    });
    if (axis.type === 'category') {
      label.interval = function (position) {
        var component = chart.getModel?.()?.getComponent('xAxis', index);
        if (!component?.axis?.scale) return true;
        var extent = component.axis.scale.getExtent();
        var distance = extent[1] - extent[0];
        var stride = Math.max(1, Math.ceil(distance / timeAxisTickCount(chart.getWidth())));
        return position === extent[1] || ((position - extent[0]) % stride === 0 &&
          (position === extent[0] || extent[1] - position >= stride * .75));
      };
    } else {
      styled.splitNumber = timeAxisTickCount(chart.getWidth?.() || 800);
      chart.__timeAxisTickCount = styled.splitNumber;
    }
    return styled;
  }

  function resizeChart(chart, options) {
    var previous = chart.__timeAxisTickCount;
    var width = options?.width || chart.getDom?.()?.clientWidth;
    var count = width ? timeAxisTickCount(width) : previous;
    if (previous != null && count !== previous) {
      chart.__timeAxisTickCount = count;
      chart.setOption({xAxis:{splitNumber:count}}, {lazyUpdate:true, silent:true});
    }
    chart.resize(options);
  }

  // v73：echarts.connect 跨图同步 showTip 时，部分版本只会把源图命中的
  // 单个 seriesIndex 传给目标图。目标图虽然同一 dataIndex 上还有其他有效
  // 序列，原生 tooltip 仍只显示这一项。这里根据目标图自己的 series data
  // 重建当前采样点的完整 tooltip，不依赖联动事件携带了多少个 series。
  function _tooltipEscape(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  // The last duplicate timestamp may be an explicit break in the plotted line.
  function tooltipPoint(rows, x) {
    function pair(i) {var row=rows[i];return row?.value ?? row;}
    var lo=0,hi=rows.length;
    while(lo<hi){
      var mid=(lo+hi)>>>1;
      if(pair(mid)[0]<=x)lo=mid+1;else hi=mid;
    }
    var left=lo?pair(lo-1):null,right=lo<rows.length?pair(lo):null;
    return !right || (left && x-left[0]<=right[0]-x) ? left : right;
  }

  function axisTooltipHtml(seriesList, params) {
    var ps = Array.isArray(params) ? params : (params ? [params] : []);
    if (!ps.length) return '';
    var first = ps[0] || {};
    var idx = Number(first.dataIndex);
    if (!isFinite(idx) || idx < 0) return '';
    idx = Math.floor(idx);
    var axisLabel = first.axisValueLabel != null ? first.axisValueLabel : first.axisValue;
    var items = [], gapNote;
    (seriesList || []).forEach(function (s) {
      var raw = s && s.data ? s.data[idx] : null;
      var value = raw && typeof raw === 'object' && raw.value != null ? raw.value : raw;
      // Value axes carry [source time, value]. Match by time rather than array
      // index: independently missing observations can have different gap rows.
      var sample = s && s.data && s.data[0];
      sample = sample && sample.value != null ? sample.value : sample;
      if (Array.isArray(sample)) {
        var hit = first.value;
        var x = Array.isArray(hit) ? hit[0] : Number(first.axisValue);
        var point = tooltipPoint(s.data,x);
        value = point && point[0] === x ? point[1] : null;
      }
      if (typeof value !== 'number' || !isFinite(value)) {
        if (s.gapNotes && point && point[0] === x) gapNote = s.gapNotes.get(x);
        if (s.missingLabel) items.push({name:s.name||'',value:null,color:s.color||'#aaa',missingLabel:s.missingLabel});
        return;
      }
      items.push({ name: s.name || '', value: value, valueFormatter:s.valueFormatter, held:Array.isArray(sample)?point?.held:raw?.held, color: s.color || (s.lineStyle && s.lineStyle.color) || '#aaa' });
    });
    items.sort(function (a, b) { return b.value - a.value; });
    var html = '<div>' + _tooltipEscape(axisLabel) + '</div>';
    items.forEach(function (item) {
      html += '<div style="display:flex;align-items:center;gap:7px;min-width:150px">' +
        '<span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:' +
        _tooltipEscape(item.color) + '"></span><span style="flex:1">' +
        _tooltipEscape(item.name) + '</span><b>' + (item.value===null?_tooltipEscape(item.missingLabel):_tooltipEscape(item.valueFormatter?item.valueFormatter(item.value):item.value.toFixed(2))) + (item.held?heldLabel:'') + '</b></div>';
    });
    if (gapNote) html += '<div>' + _tooltipEscape(gapNote) + '</div>';
    return html;
  }

  // All platform adapters supply axes and already-normalized series. Styling,
  // missing-value behaviour, legends and tooltips belong to this renderer.
  // Unit conversion and statistical sample selection stay in the adapters.
  function metricAxisStyle(axis) {
    function styleOne(item) {
      item = item || {};
      var splitLine = Object.assign({show: item.type === 'value'}, item.splitLine || {});
      splitLine.lineStyle = Object.assign({color: 'rgba(151,174,194,0.115)', width: 1},
        (item.splitLine && item.splitLine.lineStyle) || {});
      return Object.assign({}, item, {splitLine: splitLine});
    }
    return Array.isArray(axis) ? axis.map(styleOne) : styleOne(axis);
  }

  function metricDatum(value) {
    return Array.isArray(value) ? value[1] : value?.value ?? value;
  }

  var metricTickNumber;

  // Peaks and the 95% test use every observation. Only the choice of the
  // transition constant is approximate; sorting at most 65 values per series
  // avoids a full-array copy/sort on report open.
  function profileMetricAxis(lines, extremaOnly) {
    var peak = -Infinity, peakIndex = -1, peakIndices = [], minIndices = [], minimum = Infinity;
    var summaries = [];
    for (var line of lines) {
      var data = line.data, read = line.read || metricDatum;
      var count = 0, linePeak = -Infinity, index = -1, lineMin = Infinity, minIndex = -1, minPositive = Infinity;
      for (var i = 0; i < data.length; i++) {
        var value = read(data[i]);
        if (!Number.isFinite(value)) continue;
        count++;
        if (value < lineMin) { lineMin = value; minIndex = i; }
        if (value > 0 && value < minPositive) minPositive = value;
        if (value > linePeak) { linePeak = value; index = i; }
      }
      peakIndices.push(index);
      minIndices.push(minIndex);
      minimum = Math.min(minimum, lineMin);
      if (linePeak > peak) { peak = linePeak; peakIndex = index; }
      if (!count || extremaOnly) continue;
      summaries.push({data:data, read:read, count:count, peak:linePeak, minPositive:minPositive});
    }
    if (peakIndex < 0) return null;
    if (extremaOnly) return {peak:peak, min:minimum, peakIndices:peakIndices, minIndices:minIndices};
    // Use the same threshold across all curves on this axis, but count each
    // separately: a sparse sustained high series must not be diluted by peers.
    var cutoff = peak / 8;
    var auto = minimum >= 0 && summaries.some(s => s.peak === peak && s.count >= 20 && s.minPositive <= cutoff);
    if (auto) {
      for (var s of summaries) {
        if (s.peak <= cutoff) continue;
        var high = 0;
        for (var n = 0; n < s.data.length; n++) {
          var v = s.read(s.data[n]);
          if (Number.isFinite(v) && v > cutoff && ++high > s.count * .05) { auto = false; break; }
        }
        if (!auto) break;
      }
    }
    // Keep references to the existing raw series only until the first log
    // render. A chart that opens linear need not sample or sort typical values.
    var canLog = minimum >= 0 && peak > 0;
    return {peak:peak, peakIndex:peakIndex, peakIndices:peakIndices, auto:auto,
      min:minimum, minIndices:minIndices,
      canLog:canLog, k:canLog ? null : 0, logInputs:canLog ? summaries : null};
  }

  function logAxisConstant(profile) {
    if (profile.k !== null) return profile.k;
    var k = 0, cutoff = profile.peak / 8;
    for (var series of profile.logInputs) {
      if (series.minPositive === Infinity) continue;
      var middle = series.minPositive;
      if (series.peak !== middle) {
        var sample = [], stride = Math.max(1, Math.ceil(series.data.length / 65));
        for (var j = 0; j < series.data.length; j += stride) {
          var sampled = series.read(series.data[j]);
          if (sampled > 0 && Number.isFinite(sampled) && (!profile.auto || sampled <= cutoff)) sample.push(sampled);
        }
        sample.sort((a,b) => a-b);
        if (sample.length) middle = sample[sample.length >> 1];
      }
      k = Math.max(k, middle);
    }
    if (k > 0) {
      var magnitude = Math.pow(10, Math.floor(Math.log10(k)));
      var rounded = [1,2,3,5,10].reduce((best,v) =>
        Math.abs(v * magnitude - k) < Math.abs(best - k) ? v * magnitude : best, magnitude);
      if (rounded > 0 && Number.isFinite(rounded)) k = rounded;
    }
    profile.k = Number.isFinite(profile.peak / k) ? k : 0;
    profile.canLog = profile.k > 0;
    profile.logInputs = null;
    return profile.k;
  }

  // Resolving the available views must not sample data for a mode we may never draw.
  function availableAxisMode(profile, requested) {
    if (requested === 'capped') return profile && profile.auto ? 'capped' : 'linear';
    return profile && profile.canLog && (requested === 'symlog' || (requested !== 'linear' && profile.auto))
      ? 'symlog' : 'linear';
  }

  function metricAxisMode(profile, requested) {
    var mode = availableAxisMode(profile, requested);
    return mode === 'symlog' && !logAxisConstant(profile) ? 'linear' : mode;
  }

  function applyScaleToAxis(axis, profile, mode) {
    // ECharts merges axes on update. Restore both bounds and the unit formatter
    // when returning from a capped/logarithmic view to the physical scale.
    if (profile && profile.min < 0 && axis.min === 0) axis.min = null;
    if (axis.max == null) axis.max = null;
    axis.interval = null;
    axis.axisLabel = Object.assign({hideOverlap:false}, axis.axisLabel,
      {formatter:axis.axisLabel && axis.axisLabel.formatter || null});
    var identity = v => v;
    if (mode === 'linear') return {plot:identity, limit:null};
    if (mode === 'capped') {
      var limit = profile.peak / 8;
      if (axis.minInterval === 1) limit = Math.ceil(limit);
      axis.max = limit;
      axis.name = axis.name ? axis.name + ' · 限幅' : '限幅';
      return {plot:identity, limit:limit};
    }
    var k = profile.k;
    var plot = v => Math.log1p(v / k) / Math.LN2;
    var unit = Math.pow(10, Math.floor(Math.log10(profile.peak)) - 1);
    var roundedTop = Math.ceil(profile.peak / unit) * unit;
    var ceiling = Number.isFinite(roundedTop / k) ? Math.max(profile.peak, roundedTop) : profile.peak;
    if (axis.minInterval === 1) ceiling = Math.ceil(ceiling);
    var top = plot(ceiling);
    var originalFormat = axis.axisLabel.formatter;
    axis.min = 0;
    axis.max = top;
    axis.interval = Math.max(1, Math.ceil(top / 5));
    axis.name = axis.name ? axis.name + ' · 保零对数' : '保零对数';
    axis.axisLabel.hideOverlap = true;
    axis.axisLabel.formatter = function (tick) {
      var raw = tick === top ? ceiling : k * Math.expm1(tick * Math.LN2);
      var value = Number(raw.toPrecision(12));
      if (typeof originalFormat === 'function') return originalFormat(value);
      if (!metricTickNumber) metricTickNumber = new Intl.NumberFormat('zh-CN', {maximumSignificantDigits:5});
      return metricTickNumber.format(value);
    };
    return {plot:plot, limit:null};
  }

  function networkPeak(line, profile) {
    if (profile !== undefined) return profile ? Math.max(0, profile.peak) : 0;
    var peak = 0;
    for (var point of line.data) {
      var value = metricDatum(point);
      if (Number.isFinite(value) && value > peak) peak = value;
    }
    return peak;
  }

  function networkTick(value) {
    if (value && (Math.abs(value) < 0.0001 || Math.abs(value) >= 1e9))
      return Number(value.toPrecision(6)).toExponential().replace('e+', 'e');
    if (!metricTickNumber) metricTickNumber = new Intl.NumberFormat('zh-CN', {maximumSignificantDigits:5});
    return metricTickNumber.format(value);
  }

  function networkRateAxes(lines, profiles) {
    var peaks = lines.map((line, i) => networkPeak(line, profiles?.[i]));
    var strong = Math.max(...peaks), weak = Math.min(...peaks);
    var ratio = weak > 0 ? strong / weak : 1, multiplier = 1;
    if (ratio >= 8) {
      // Keep the weaker peak at most one third as high as the stronger one.
      var limit = Number.isFinite(ratio) ? ratio / 3 : Math.min(Number.MAX_VALUE, strong / 3 / weak);
      var unit = Math.pow(10, Math.floor(Math.log10(limit)));
      multiplier = unit * ([5, 2, 1].find(n => n * unit <= limit) || 1);
    }
    var span = strong || 1;
    var target = span / 5 || span;
    var magnitude = Math.pow(10, Math.floor(Math.log10(target))) || Number.MIN_VALUE;
    var step = magnitude * ([1, 2, 5, 10].find(n => n * magnitude >= target) || 10);
    var count = Math.ceil(span / step);
    var top = Math.max(span, count * step);
    if (!Number.isFinite(top)) { top = span; step = top / count; }
    return lines.map(function(line, index) {
      var factor = peaks[index] < strong ? multiplier : 1;
      var title = line.rateDirection + ' KB/s';
      return metricAxisStyle({type:'value', position:index?'right':'left', min:0,
        max:top / factor, interval:Math.max(Number.MIN_VALUE, step / factor),
        name:title, nameLocation:'end', nameGap:10,
        nameTextStyle:{color:line.color,fontSize:10},
        axisLabel:{color:line.color,fontSize:10,formatter:networkTick}, splitLine:{show:index===0}});
    });
  }

  function alignMetricHeader(opt) {
    var axes=[].concat(opt.yAxis);
    if(!axes.some(axis=>axis.position==='right'))return;
    opt.legend.right=GRID_PAD.right+46;
    axes.forEach(function(axis){
      axis.nameLocation='end';
      axis.nameGap=10;
      axis.nameTextStyle=Object.assign({},axis.nameTextStyle,{align:'center',fontSize:10});
    });
  }

  function metricOption(spec, state) {
    var opt = baseOption(spec.zoom);
    if (spec.xAxis) opt.xAxis = spec.xAxis;
    if (spec.yAxis) opt.yAxis = spec.yAxis;
    opt.xAxis = metricAxisStyle(opt.xAxis);
    opt.yAxis = metricAxisStyle(opt.yAxis);
    var networkAxes = ['下行','上行'].map(function(direction) {
      return (spec.series||[]).find(function(line){return line.rateDirection===direction;});
    });
    var dualNetwork = networkAxes.every(Boolean);
    if (dualNetwork) {
      opt.yAxis = networkRateAxes(networkAxes, spec.axisProfiles);
    }
    opt.series = (spec.series || []).map(function (s) {
      var color = s.color || (s.lineStyle && s.lineStyle.color);
      return Object.assign({}, baseLine, s, {
        sampling:opt.xAxis.type==='category'?'none':(s.sampling||baseLine.sampling),
        yAxisIndex: dualNetwork ? networkAxes.indexOf(s) : (s.yAxisIndex||0),
        color: color,
        lineStyle: Object.assign({}, baseLine.lineStyle, s.lineStyle, {color: color}),
        connectNulls: false,
        emphasis: {disabled: true}
      });
    });
    if (opt.series.some(line => line.gpuAxis)) {
      // Give each metric its own units even when only one driver counter is available.
      opt.yAxis = opt.series.map(function(line,index) {
        var frequency = line.gpuAxis === 'frequency';
        var top = 100;
        if (frequency) {
          var peak = line.data.reduce(function(high,point) {
            var value=metricDatum(point);
            return Number.isFinite(value) ? Math.max(high,value) : high;
          },0);
          top = Math.max(100,Math.ceil(peak/100)*100);
        }
        line.yAxisIndex=index;
        return metricAxisStyle({type:'value', position:frequency?'right':'left',
          name:frequency?'MHz':'%', min:0, max:top, interval:top/5,
          nameTextStyle:{color:line.color},axisLabel:{color:line.color,fontSize:10},
          splitLine:{show:index===0}});
      });
    }
    alignMetricHeader(opt);
    var axes = [].concat(opt.yAxis), profiles = [], modes = [];
    axes.forEach(function (axis, index) {
      var lines = opt.series.filter(s => s.yAxisIndex === index);
      var eligible = spec.frameTimeMs && spec.scaleEligible && !networkAxes.some(Boolean);
      var profile = eligible ? (spec.axisProfiles && index in spec.axisProfiles
        ? spec.axisProfiles[index] : profileMetricAxis(lines)) : null;
      profiles.push(profile);
      var mode = metricAxisMode(profile, spec.axisMode);
      modes.push(mode);
      var scale = eligible ? applyScaleToAxis(axis, profile, mode) : null;
      // X dataZoom filters the series before ECharts computes this extent.
      // Keep the report's scale transform and apply it to the visible extent.
      if (spec.frameTimeMs && spec.zoom && mode !== 'linear') {
        var fullMax = axis.max;
        axis.max = extent => Number.isFinite(extent.max)
          ? Math.min(fullMax, Math.max(1, Math.ceil(extent.max))) : 1;
        axis.interval = null;
      }
      if (mode === 'capped') {
        var limit = scale.limit;
        lines.forEach(function (line) {
          var peaks = [];
          line.data.forEach(function (point, i) {
            if (metricDatum(point) > limit) peaks.push({coord:[Array.isArray(point) ? point[0] : i, limit]});
          });
          line.markPoint = {silent:true, animation:false, symbol:'triangle', symbolSize:6,
            symbolOffset:[0,3], label:{show:false}, data:peaks};
        });
        return;
      }
      if (mode === 'linear') {
        if (axis.min === 0 && axis.max == null) {
          // A legend with no visible series needs a real fallback extent.
          var bounds = profile || spec.axisProfiles?.[index];
          var fallback = bounds && !(spec.frameTimeMs && spec.zoom) ? Math.max(1, bounds.peak) : 1;
          var signed = bounds && bounds.min < 0;
          if (!bounds) lines.forEach(line => line.data.forEach(raw => {
            var value = metricDatum(raw);
            if (Number.isFinite(value) && value < 0) signed = true;
            if (Number.isFinite(value) && value > fallback) fallback = value;
          }));
          if (signed) axis.min = null;
          axis.max = extent => Number.isFinite(extent.max) ? null : fallback;
        }
        return;
      }

      var plot = scale.plot;
      lines.forEach(function (line) {
        line.data = line.data.map(point => {
          var value = metricDatum(point);
          if (!Number.isFinite(value)) return point;
          return Array.isArray(point) ? [point[0], plot(value)] : plot(value);
        });
      });
    });
    if (state) { state.axes = modes; state.profiles = profiles; }
    // All hover values come from the input series, including independently
    // timed observations on the two network axes.
    var tooltipSeries = spec.frameTimeMs ? spec.series.map(function (line) {
      return Object.assign({}, line, {valueFormatter:line.valueFormatter || (ms => ms.toFixed(2)+' ms')});
    }) : spec.series;
    opt.tooltip.formatter = function (params) { return axisTooltipHtml(tooltipSeries, params); };
    return opt;
  }

  function glowSegments(pixels) {
    var segments = [], current = [];
    for (var i=0; i+1<pixels.length; i+=2) {
      var x=pixels[i], y=pixels[i+1];
      if (Number.isFinite(x) && Number.isFinite(y)) current.push([x,y]);
      else {
        if (current.length>1) segments.push(current);
        current=[];
      }
    }
    if (current.length>1) segments.push(current);
    return segments;
  }

  function paintGlowSegments(ctx, segments, bottom, color) {
    var depth = 48, band = 1.25;
    ctx.fillStyle = color;
    ctx.lineJoin = 'round';
    segments.forEach(function (points) {
      for (var offset = 0; offset < depth; offset += band) {
        ctx.globalAlpha = 0.32 * Math.pow(1 - offset / depth, 1.45);
        ctx.beginPath();
        points.forEach(function (point, index) {
          var y = Math.min(bottom, point[1] + offset);
          if (index) ctx.lineTo(point[0], y); else ctx.moveTo(point[0], y);
        });
        for (var i = points.length - 1; i >= 0; i--) {
          ctx.lineTo(points[i][0], Math.min(bottom, points[i][1] + Math.min(depth, offset + band + 0.35)));
        }
        ctx.closePath(); ctx.fill();
      }
    });
    ctx.globalAlpha = 1;
  }

  function paintMetricGlow(chart) {
    var zr = chart.getZr();
    var width = zr.getWidth(), height = zr.getHeight();
    // Silent dataZoom actions update the model without firing the datazoom event.
    // Cache the displayed extents, including independent right-hand axes.
    var model = chart.getModel();
    var key = [chart.__perfGlowRevision,width,height];
    ['xAxis','yAxis'].forEach(function(kind) {
      model.eachComponent(kind,function(axisModel){key.push.apply(key,axisModel.axis.scale.getExtent());});
    });
    model.eachRawSeries(function(series){key.push(model.isSeriesFiltered(series));});
    key=key.join('|');
    if (chart.__perfGlowPaintedKey === key) return;
    chart.__perfGlowPaintedKey = key;
    var image = chart.__perfGlowImage;
    if (!image) {
      image = new echarts.graphic.Image({silent: true, z: 1});
      chart.__perfGlowImage = image; zr.add(image);
    }
    if (typeof document === 'undefined') { image.attr('invisible', true); return; }
    var canvas = chart.__perfGlowCanvas, buffer = chart.__perfGlowBuffer;
    if (!canvas) {
      canvas = document.createElement('canvas'); chart.__perfGlowCanvas = canvas;
      buffer = document.createElement('canvas'); chart.__perfGlowBuffer = buffer;
    }
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var pixelWidth = Math.max(1, Math.round(width * dpr));
    var pixelHeight = Math.max(1, Math.round(height * dpr));
    if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
      canvas.width = pixelWidth; canvas.height = pixelHeight;
      buffer.width = pixelWidth; buffer.height = pixelHeight;
    }
    var ctx = buffer.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, width, height);
    image.attr({invisible: false, style: {image: canvas, x: 0, y: 0, width: width, height: height}});
    var grid = chart.getModel().getComponent('grid');
    var rect = grid && grid.coordinateSystem && grid.coordinateSystem.getRect();
    var state = chart.__perfGlowSpec;
    if (!rect || !state) { image.attr('invisible', true); return; }
    ctx.save(); ctx.beginPath(); ctx.rect(rect.x, rect.y, rect.width, rect.height); ctx.clip();
    model.eachSeries(function(seriesModel) {
      var series = state.series[seriesModel.seriesIndex];
      if (seriesModel.subType !== 'line' || !series || !series.color) return;
      var pixels = chart.__perfAxisMotion?.lines.get(seriesModel.id)?.points ||
        seriesModel.getData().getLayout('points') || [];
      paintGlowSegments(ctx, glowSegments(pixels), rect.y + rect.height, series.color);
    });
    ctx.restore();
    var output = canvas.getContext('2d');
    output.setTransform(1, 0, 0, 1, 0, 0); output.filter = 'none';
    output.clearRect(0, 0, pixelWidth, pixelHeight);
    output.filter = 'blur(' + (2 * dpr) + 'px)';
    output.drawImage(buffer, 0, 0); output.filter = 'none';
  }

  var glowHookRegistered = false;
  var axisMotionDuration = 240;

  function metricPolylines(chart, visit) {
    chart.getModel().eachSeries(function (series) {
      if (series.subType !== 'line') return;
      chart.getViewOfSeriesModel(series).group.traverse(function (element) {
        if (element.type === 'ec-polyline' && element.shape.points) visit(series.id, element);
      });
    });
  }

  function stopAxisMotion(chart) {
    var motion = chart.__perfAxisMotion;
    if (!motion) return;
    chart.getZr().animation.off('frame', motion.frame);
    motion.lines.forEach(function (line) {
      if (line.element.shape.points === line.points) line.element.setShape('points', line.to);
    });
    chart.__perfAxisMotion = null;
    chart.__perfGlowPaintedKey = null;
  }

  function startAxisMotion(chart, previous) {
    var lines = new Map();
    metricPolylines(chart, function (id, element) {
      var from = previous.get(id), to = element.shape.points;
      if (!from || from.length !== to.length) return;
      var moved = false;
      for (var i = 0; i < to.length; i += 2) {
        if (from[i] !== to[i] && !(Number.isNaN(from[i]) && Number.isNaN(to[i]))) return;
        if (Number.isFinite(from[i+1]) && Number.isFinite(to[i+1]) && from[i+1] !== to[i+1]) moved = true;
      }
      if (!moved) return;
      lines.set(id, {element:element, from:from, to:to, points:to.slice()});
    });
    if (!lines.size) return;
    var start = performance.now();
    function interpolate(progress) {
      lines.forEach(function (line) {
        for (var i = 1; i < line.to.length; i += 2) {
          var from = line.from[i], to = line.to[i];
          if (Number.isFinite(from) && Number.isFinite(to)) line.points[i] = from + (to - from) * progress;
        }
        line.element.setShape('points', line.points);
      });
    }
    function frame() {
      var progress = (performance.now() - start) / axisMotionDuration;
      if (progress >= 1) stopAxisMotion(chart);
      else interpolate(progress);
      chart.__perfGlowPaintedKey = null;
      paintMetricGlow(chart);
    }
    chart.__perfAxisMotion = {lines:lines, frame:frame};
    interpolate(0);
    // ZRender dispatches frame before flushing the canvas. Both layers use
    // the same interpolated points in that paint.
    chart.getZr().animation.on('frame', frame);
  }

  function frameTimeViewport(model, scaleState) {
    var zoom = model.getComponent('dataZoom');
    var grid = model.getComponent('grid');
    var axis = model.getComponent('yAxis');
    if (!grid || !axis) return null;
    var rect = grid.coordinateSystem.getRect();
    var extent = axis.axis.scale.getExtent();
    var slope = -rect.height / (extent[1] - extent[0]);
    var logConstant = scaleState.axes[0] === 'symlog' ? scaleState.profiles[0].k : 0;
    var intercept = rect.y - extent[1] * slope;
    return {range:zoom ? zoom.getPercentRange().join(':') : null, extent:extent.slice(), axis:axis,
      slope:slope, intercept:intercept, logConstant:logConstant,
      project:raw => intercept + slope * (logConstant ? Math.log1p(raw / logConstant) / Math.LN2 : raw)};
  }

  function frameTimeAxisMotion(chart, model, manualSource) {
    var before = chart.__perfFrameTimeViewport;
    var frameTimeScale = chart.__perfGlowSpec.frameTimeScale;
    if (!before && !frameTimeScale) return;
    var next = frameTimeScale ? frameTimeViewport(model, frameTimeScale) : null;
    chart.__perfFrameTimeViewport = next;
    var zr = chart.getZr();
    if (chart.__perfFrameTimeExitTicks) {
      zr.remove(chart.__perfFrameTimeExitTicks);
      chart.__perfFrameTimeExitTicks = null;
    }
    if (!next) return;
    next.revision = chart.__perfGlowRevision;
    var ticks = new Map();
    chart.getViewOfComponentModel(next.axis).group.traverse(function (element) {
      if (typeof element.anid === 'string' && /^(label_|line_)/.test(element.anid)) {
        ticks.set(element.anid, {element:element, style:Object.assign({}, element.style),
          shape:element.shape && Object.assign({}, element.shape),
          x:element.x, y:element.y, rotation:element.rotation});
      }
    });
    next.ticks = ticks;
    if (manualSource || !before || (next.range !== null && next.range === before.range) ||
        !next.slope || !before.slope ||
        !Number.isFinite(next.slope) || !Number.isFinite(before.slope) ||
        window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    // A streaming update with the same actual vertical scale only moves X.
    if (next.range === null && (next.revision === before.revision ||
        (next.logConstant === before.logConstant &&
          next.extent.every((value, index) => value === before.extent[index])))) return;
    var now = performance.now(), slope = before.slope, intercept = before.intercept;
    var project = before.project;
    if (before.transition && before.logConstant === next.logConstant && before.transition.linearInPlot) {
      var progress = Math.min(1, (now - before.transition.start) / axisMotionDuration);
      slope = before.transition.slope + (slope - before.transition.slope) * progress;
      intercept = before.transition.intercept + (intercept - before.transition.intercept) * progress;
    }
    var linearInPlot = before.logConstant === next.logConstant;
    if (linearInPlot && slope === next.slope && intercept === next.intercept) return;
    next.transition = {start:now, slope:slope, intercept:intercept, linearInPlot:linearInPlot};
    var oldSpan = before.extent[1] - before.extent[0];
    var newSpan = next.extent[1] - next.extent[0];
    var direction = newSpan < oldSpan ? -6 : 6;
    var exiting = new echarts.graphic.Group({silent:true});
    next.ticks.forEach(function (tick, id) {
      if (!before.ticks.has(id)) tick.element.animateFrom(
        {y:tick.y + direction, style:{opacity:0}}, {duration:axisMotionDuration,easing:'linear'});
    });
    before.ticks.forEach(function (tick, id) {
      if (next.ticks.has(id)) return;
      var Graphic = tick.shape ? echarts.graphic.Line : echarts.graphic.Text;
      exiting.add(new Graphic({
        x:tick.x, y:tick.y, rotation:tick.rotation, style:tick.style, shape:tick.shape,
        z:tick.element.z, z2:tick.element.z2
      }));
    });
    if (exiting.childCount()) {
      zr.add(exiting);
      chart.__perfFrameTimeExitTicks = exiting;
      var cleanup = function () {
        if (chart.__perfFrameTimeExitTicks !== exiting) return;
        chart.__perfFrameTimeExitTicks = null;
        zr.remove(exiting);
      };
      exiting.eachChild(function (element, index) {
        element.animateTo({y:element.y - direction, style:{opacity:0}},
          {duration:axisMotionDuration,easing:'linear',done:index === 0 ? cleanup : undefined});
      });
    }
    var source = new Map();
    metricPolylines(chart, function (id, element) {
      var points = element.shape.points.slice();
      for (var i = 1; i < points.length; i += 2) {
        var value = (points[i] - next.intercept) / next.slope;
        points[i] = linearInPlot ? intercept + value * slope :
          project(next.logConstant ? next.logConstant * Math.expm1(value * Math.LN2) : value);
      }
      source.set(id, points);
    });
    return source;
  }

  function bindMetricGlow(chart) {
    if (!glowHookRegistered) {
      // Layout is final here, but zrender has not painted the line yet.
      echarts.registerPostUpdate(function(model,api) {
        var instance=echarts.getInstanceByDom(api.getDom());
        if (!instance || !instance.__perfGlowSpec) return;
        var previous = instance.__perfAxisMotionSource;
        stopAxisMotion(instance);
        var frameTimeSource = frameTimeAxisMotion(instance, model, previous);
        previous = previous || frameTimeSource;
        if (previous) startAxisMotion(instance, previous);
        paintMetricGlow(instance);
      });
      glowHookRegistered=true;
    }
    if (chart.__perfGlowRevision == null) chart.__perfGlowRevision=0;
  }

  // Compare rendered ticks: fixed axes and ordinary data updates need no animation.
  function animateExpandedAxes(chart) {
    var model = chart.getModel();
    var previous = chart.__perfAxisTicks || [];
    var next = [];
    model.eachComponent('yAxis', function(axisModel, index) {
      var axis = axisModel.axis;
      if (axis.type !== 'value' || axis.scale.isBlank()) return;
      var extent = axis.scale.getExtent();
      var before = previous[index];
      var expanded = before && (extent[0] < before.min || extent[1] > before.max);
      var ticks = new Set(axis.scale.getTicks().map(function(t) { return t.value; }));
      next[index] = {min: extent[0], max: extent[1], ticks: ticks};
      if (!expanded) return;
      var view = chart.getViewOfComponentModel(axisModel);
      view.group.traverse(function(el) {
        // The bundled ECharts gives each numeric axis label a stable label_<value> ID.
        if (typeof el.anid !== 'string' || !el.anid.startsWith('label_')) return;
        var value = Number(el.anid.slice(6));
        if (!Number.isFinite(value) || before.ticks.has(value)) return;
        el.animateFrom({y: el.y + (value < before.min ? -6 : 6), style: {opacity: 0}},
                       {duration: 240, easing: 'cubicOut'});
      });
    });
    chart.__perfAxisTicks = next;
  }

  // Keep overrides with this chart and its current report. A mode switch uses
  // the same raw series and axis profiles as the render that is on screen.
  var chartScales = new WeakMap();

  function scaleChart(target) {
    if (!target) return null;
    var chart = typeof target.setOption === 'function' ? target
      : target.nodeType === 1 && window.echarts ? window.echarts.getInstanceByDom(target) : null;
    return chart && !(chart.isDisposed && chart.isDisposed()) ? chart : null;
  }

  function getAxisScale(target) {
    var state = chartScales.get(scaleChart(target));
    return state ? {mode:state.mode, axes:state.axes.slice()} : null;
  }

  function forgetAxisScales(charts) {
    Object.values(charts).forEach(forgetAxisScale);
  }

  var pendingScaleButtons = new Set();
  var scaleButtonsScheduled = false;
  var axisModeNames = {auto:'自动', capped:'限幅', symlog:'保零对数', linear:'线性全景'};
  var scaleCycle = ['capped', 'symlog', 'linear', 'auto'];

  function nextButtonMode(state) {
    // Order distinct *visible* axis combinations. The default occupies its own
    // place in that cycle, including a mixed pair on a two-direction network chart.
    var views = new Map();
    for (var mode of scaleCycle) {
      var axes = state.profiles.map(profile => availableAxisMode(profile, mode)).join('/');
      if (!views.has(axes) || mode === 'auto') views.set(axes, mode);
    }
    if (views.size === 1) return null;
    var modes = Array.from(views.values());
    var current = views.get(state.axes.join('/'));
    return modes[(modes.indexOf(current) + 1) % modes.length];
  }

  function drawScaleButton(chart, state) {
    var dom = chart.getDom && chart.getDom();
    var card = dom && dom.closest && dom.closest('.chart-card');
    var head = card && card.querySelector('.chart-head');
    if (head) syncScaleButton(head, state);
  }

  function flushScaleButtons() {
    scaleButtonsScheduled = false;
    pendingScaleButtons.forEach(function (chart) {
      pendingScaleButtons.delete(chart);
      if (scaleChart(chart)) drawScaleButton(chart, chartScales.get(chart));
    });
  }

  function notifyAxisScale(chart, detail, firstRender) {
    var dom = chart.getDom && chart.getDom();
    if (dom && dom.closest) {
      if (!detail) {
        pendingScaleButtons.delete(chart);
        drawScaleButton(chart, null);
      } else if (firstRender) {
        // Charts paint first. Create all newly visible controls in one task;
        // the current state is read at mount so a report switch cannot revive an old control.
        pendingScaleButtons.add(chart);
        if (!scaleButtonsScheduled) {
          scaleButtonsScheduled = true;
          if (window.requestAnimationFrame && !document.hidden) {
            window.requestAnimationFrame(() => setTimeout(flushScaleButtons, 0));
          } else setTimeout(flushScaleButtons, 0);
        }
      } else if (!pendingScaleButtons.has(chart)) drawScaleButton(chart, chartScales.get(chart));
    }
    if (dom && dom.dispatchEvent && typeof CustomEvent === 'function') {
      dom.dispatchEvent(new CustomEvent('perfcollect:axis-scale', {bubbles:true, detail:detail}));
    }
  }

  function syncScaleButton(head, state) {
    var button = head.querySelector('.axis-cycle');
    if (!state || !state.nextMode) {
      if (button) button.remove();
      return;
    }
    if (!button) {
      button = document.createElement('button');
      button.type = 'button';
      button.className = 'axis-cycle';
      button.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24">' +
        [0,120,240].map(angle => '<path transform="rotate('+angle+' 12 12)" d="M10 4.5a7.8 7.8 0 0 1 9.2 5.4m.6-3.9-.6 3.9-3.6-1.7"/>').join('') + '</svg>';
      head.appendChild(button);
      button.onclick = function (event) {
        event.stopPropagation();
        var plot = head.closest('.chart-card').querySelector('.chart');
        var current = chartScales.get(scaleChart(plot));
        if (!current || !current.nextMode || !setAxisScale(plot, current.nextMode)) return;
        button.dataset.turn = String(Number(button.dataset.turn || 0) + 120);
        button.firstChild.style.transform = 'rotate(' + button.dataset.turn + 'deg)';
      };
    }
    button.title = '当前' + axisModeNames[state.mode] + '，切换至' + axisModeNames[state.nextMode];
    button.setAttribute('aria-label', head.querySelector('h2').textContent + '，' + button.title);
  }

  function forgetAxisScale(chart) {
    if (chartScales.delete(chart)) {
      chart.__perfFrameTimeViewport = null;
      notifyAxisScale(chart, null);
    }
  }

  function publishAxisScale(chart, state, previous) {
    state.nextMode = nextButtonMode(state);
    chartScales.set(chart, state);
    if (previous && previous.mode === state.mode && previous.nextMode === state.nextMode && previous.axes.length === state.axes.length &&
        previous.axes.every((mode, index) => mode === state.axes[index])) return;
    notifyAxisScale(chart, {mode:state.mode, axes:state.axes.slice()}, !previous);
  }

  function setAxisScale(target, mode) {
    var chart = scaleChart(target), current = chartScales.get(chart);
    if (!current || !['auto', 'capped', 'linear', 'symlog'].includes(mode)) return null;
    if (current.mode !== mode) {
      var next = {spec:current.spec, mode:mode, profiles:current.profiles,
        axes:current.profiles.map(profile => metricAxisMode(profile, mode))};
      if (next.axes.some((value, i) => value !== current.axes[i])) {
        var opt = metricOption(Object.assign({}, current.spec, {axisMode:mode, axisProfiles:current.profiles}), next);
        // Merging only these components preserves the user's horizontal zoom,
        // legend selections, pinned time and annotations on this chart.
        if (typeof chart.getViewOfSeriesModel === 'function' &&
            !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
          var previous = new Map();
          metricPolylines(chart, (id, element) => previous.set(id, element.shape.points.slice()));
          chart.__perfAxisMotionSource = previous;
        }
        try {
          applyMetricOption(chart, {yAxis:opt.yAxis, series:opt.series, tooltip:opt.tooltip}, current.spec.live,
            undefined, next);
        } finally {
          chart.__perfAxisMotionSource = null;
        }
      }
      publishAxisScale(chart, next, current);
    }
    return getAxisScale(chart);
  }

  function renderMetric(chart, spec, updateOptions) {
    var next, opt, current = chartScales.get(chart);
    if (spec.frameTimeMs && spec.scaleEligible) {
      var initialMode = spec.axisMode || 'auto';
      next = {spec:spec, mode:current ? current.mode : initialMode};
      opt = metricOption(next.mode === initialMode ? spec : Object.assign({}, spec, {axisMode:next.mode}), next);
    } else {
      forgetAxisScale(chart);
      opt = metricOption(spec);
    }
    opt.xAxis = styleTimeAxis(opt.xAxis, chart, 0);
    // Network updates can gain or lose a direction. A regular ECharts merge
    // leaves the removed axis visible when the chart returns to a single axis.
    var axisCount = Array.isArray(opt.yAxis) ? opt.yAxis.length : 1;
    if (chart.__perfMetricAxisCount != null && chart.__perfMetricAxisCount !== axisCount) {
      var replace = [].concat((updateOptions && updateOptions.replaceMerge) || []);
      if (!replace.includes('yAxis')) replace.push('yAxis');
      updateOptions = Object.assign({}, updateOptions, {replaceMerge:replace});
    }
    var frequencyAxis = spec.live && opt.series.find(line=>line.gpuAxis==='frequency');
    if (frequencyAxis) {
      var axis=opt.yAxis[frequencyAxis.yAxisIndex];
      var previous=chart.__gpuFrequencyScale;
      if (previous && previous.session===spec.session) axis.max=Math.max(previous.max,axis.max);
      axis.interval=axis.max/5;
      chart.__gpuFrequencyScale={session:spec.session,max:axis.max};
    }
    chart.__perfMetricAxisCount = axisCount;
    applyMetricOption(chart, opt, spec.live, updateOptions, next);
    if (next) publishAxisScale(chart, next, current);
  }

  function applyMetricOption(chart,opt,live,updateOptions,frameTimeScale) {
    // ECharts merges markers into the series. An empty marker component is
    // only needed to remove a cap that this chart actually painted.
    if (chart.__perfCappedMarkers) opt.series.forEach(function (line) {
      if (!line.markPoint) line.markPoint = {data:[]};
    });
    chart.__perfCappedMarkers = opt.series.some(line => line.markPoint && line.markPoint.data.length);
    if (chart && typeof chart.getZr === 'function' && typeof chart.on === 'function') {
      bindMetricGlow(chart);
      chart.__perfGlowSpec = {series: opt.series, frameTimeScale:frameTimeScale};
      chart.__perfGlowRevision++;
    }
    chart.setOption(opt, updateOptions);
    if (!frameTimeScale && (chart.group === 'live' || live === true) && typeof chart.getModel === 'function' &&
        !window.matchMedia('(prefers-reduced-motion: reduce)').matches) animateExpandedAxes(chart);
  }

  function nearestFramePoint(points, seconds) {
    if (!points || !points.length || !Number.isFinite(seconds)) return null;
    var lo=0, hi=points.length-1;
    while (lo<hi) {
      var mid=(lo+hi)>>>1;
      if (points[mid].time<seconds) lo=mid+1; else hi=mid;
    }
    return lo && seconds-points[lo-1].time<=points[lo].time-seconds ? points[lo-1] : points[lo];
  }

  function frameCount(value) {
    return Number.isSafeInteger(value) && value>=0 ? value : null;
  }

  function validBigCount(point) {
    var big=frameCount(point.big), total=frameCount(point.jank);
    return big!==null && total!==null && big<=total ? big : null;
  }

  function frameRangeLines(points,a,b,spec) {
    var selected=points.filter(function(p){return p.time>=a && p.time<=b;});
    var windows=selected.filter(function(p){return 'jank' in p;});
    return [rangeStatsLine(spec.fpsName||'FPS',selected.map(function(p){return p.displayZero?null:p.fps;}),'fps',
      spec.fpsWeighted?'weighted_mean':'mean',selected.map(function(p){return p.weight;}))].concat(
      ['Jank','BigJank'].map(function(label,i) {
        var values=windows.map(function(p){return i ? validBigCount(p) : frameCount(p.jank);});
        var line=rangeStatsLine(label,values,'次','sum');
        var missing=values.filter(function(v){return v===null;}).length;
        return line+(missing?'（'+missing+' 窗缺测）':'');
      }));
  }

  function withoutFrameHoverEmphasis(axis) {
    return Object.assign({},axis,{axisPointer:Object.assign({},axis.axisPointer,{triggerEmphasis:false})});
  }

  function renderFrameChart(chart,spec,updateOptions) {
    var points=spec.points, xAxis=spec.xAxis;
    var categories=xAxis.type==='category' ? xAxis.data : null;
    // Android labels occupy report-row bands. Interpolate each native frame
    // window inside its band so two windows never get merged for display.
    var last=categories ? categories.length-1 : 0;
    var left,right;
    if(categories) {
      left=Math.min(points[0].time,categories[0]-(last?categories[1]-categories[0]:1)/2);
      right=Math.max(points[points.length-1].time,categories[last]+(last?categories[last]-categories[last-1]:1)/2);
    }
    function frameX(t) {
      if(!categories)return t;
      if(t<categories[0])return -.5*(categories[0]-t)/(categories[0]-left || 1);
      if(t>categories[last])return last+.5*(t-categories[last])/(right-categories[last] || 1);
      return timeToCategoryIndex(categories,t);
    }
    function frameTime(x) {
      if(!categories)return x;
      if(x<=0)return categories[0]+2*x*(categories[0]-left);
      if(x>=last)return categories[last]+2*(x-last)*(right-categories[last]);
      var i=Math.floor(x);
      return categories[i]+(x-i)*(categories[i+1]-categories[i]);
    }
    chart.__frameX=frameX;
    chart.__frameTime=frameTime;
    var windows=points.filter(function(p){return 'jank' in p;});
    var fpsPoints=points.filter(function(p){return 'fps' in p;});
    var intervals=[],fps=[];
    for(var k=1;k<fpsPoints.length;k++) {
      var dt=fpsPoints[k].time-fpsPoints[k-1].time;
      if(dt>0) intervals.push(dt);
    }
    intervals.sort(function(a,b){return a-b;});
    var gapLimit=intervals.length?3*intervals[intervals.length>>1]:Infinity;
    fpsPoints.forEach(function(p,i){
      if(i && p.time-fpsPoints[i-1].time>gapLimit) fps.push([frameX((p.time+fpsPoints[i-1].time)/2),null]);
      fps.push([frameX(p.time),p.fps]);
    });
    var ordinary=[], severe=[], totals=[], hasUnsplit=false;
    windows.forEach(function(p) {
      var total=frameCount(p.jank), big=validBigCount(p);
      // ECharts stacks the first numeric dimension when both axes are numeric.
      var x=frameX(p.time);
      ordinary.push([big===null?null:total-big,x]);
      severe.push([big,x]);
      totals.push([big===null?total:null,x]);
      if (total>0 && big===null) hasUnsplit=true;
    });
    var fpsName=spec.fpsName || 'FPS', normalName='普通卡顿', bigName='BigJank', totalName='Jank（未分级）';
    function bar(id,name,color,values) {
      return {id:id,name:name,type:'bar',yAxisIndex:1,stack:'frame-events',
        dimensions:['count','seconds'],encode:{x:'seconds',y:'count'},
        itemStyle:{color:color,opacity:.8},color:color,barMinWidth:1,barMaxWidth:12,data:values,
        emphasis:{disabled:true},connectNulls:false};
    }
    var opt=baseOption(spec.zoom);
    // Use the page's time axis unchanged. On Android only, a hidden numeric
    // coordinate carries fractional positions within the visible report-row bands.
    opt.xAxis=categories ? [
      {type:'value',show:false,min:-.5,max:last+.5,axisPointer:{show:true,label:{show:false}}},
      Object.assign(styleTimeAxis(xAxis,chart,1),{position:'bottom',axisPointer:{show:false}})
    ] : styleTimeAxis(xAxis,chart,0);
    if(categories && opt.dataZoom)opt.dataZoom.push(Object.assign({},opt.dataZoom[0],{xAxisIndex:1}));
    if (!spec.live) opt.xAxis = Array.isArray(opt.xAxis) ? opt.xAxis.map(withoutFrameHoverEmphasis) : withoutFrameHoverEmphasis(opt.xAxis);
    var maxFps=fps.reduce(function(v,p){return Number.isFinite(p[1])?Math.max(v,p[1]):v;},0);
    opt.yAxis=metricAxisStyle([{type:'value',position:'left',name:'FPS',min:0,max:Math.max(30,Math.ceil(maxFps/20)*20),
      splitNumber:4,nameGap:10,axisLabel:{fontSize:10,color:COLORS.fps},nameTextStyle:{fontSize:10,color:COLORS.fps}},
      {type:'value',position:'right',name:'卡顿（次）',min:0,minInterval:1,splitNumber:4,nameGap:10,
        max:function(extent){return extent.max>0?null:1;},splitLine:{show:false},
        axisLabel:{fontSize:10,color:COLORS.jank},nameTextStyle:{fontSize:10,color:COLORS.jank}}]);
    opt.series=[Object.assign({},baseLine,{id:'frame-fps',name:fpsName,color:COLORS.fps,z:4,
      showSymbol:fps.length===1,symbolSize:5,lineStyle:{width:1.6,color:COLORS.fps},data:fps}),
      bar('frame-ordinary',normalName,COLORS.jank,ordinary),
      bar('frame-big',bigName,COLORS.bigjank,severe)];
    if (hasUnsplit) opt.series.push(bar('frame-total',totalName,COLORS.unsplitJank,totals));
    // Keep the time pin visible when the user hides a metric in the legend.
    if (!spec.live) opt.series.push({id:'frame-pin',type:'line',data:[],silent:true,tooltip:{show:false,trigger:'none'}});
    alignMetricHeader(opt);
    opt.legend.data=[{name:fpsName},{name:normalName,icon:'rect'},{name:bigName,icon:'rect'}];
    if(hasUnsplit) opt.legend.data.push({name:totalName,icon:'rect'});
    opt.legend.itemWidth=16;
    opt.tooltip.formatter=function(params) {
      var first=Array.isArray(params)?params[0]:params;
      if(!first)return '';
      var sec=first.axisValue!=null?Number(first.axisValue):Array.isArray(first.value)?first.value[first.seriesType==='bar'?1:0]:NaN;
      var p=nearestFramePoint(points,frameTime(sec));
      if(!p)return '';
      function count(n) {return n===null?'—':n+' 次';}
      return '<b>'+Number(p.time.toFixed(3))+' 秒</b><br>'+_tooltipEscape(fpsName)+' '+formatFps(p.fps)+
        '<br>Jank '+count(frameCount(p.jank))+'，其中 BigJank '+count(validBigCount(p))+(p.frameNote?'<br>'+_tooltipEscape(p.frameNote):'');
    };
    chart.__framePoints=points;
    var dom=chart.getDom && chart.getDom();
    if(dom && dom.classList) dom.classList.add('frame-chart');
    chart.__rangeSource={
      origin:spec.origin||0,
      pixel:function(sec){return chart.convertToPixel({xAxisIndex:0},frameX(sec));},
      seconds:function(x){return frameTime(chart.convertFromPixel({xAxisIndex:0},x));},
      lines:function(a,b){return frameRangeLines(points,a,b,spec);}
    };
    applyMetricOption(chart,opt,spec.live,updateOptions || {replaceMerge:['series']});
  }

  function setFramePin(chart,sec) {
    var line={silent:true,symbol:'none',animation:false,label:{show:false},
      lineStyle:{color:'#4fc3f7',width:2,type:'solid'},data:Number.isFinite(sec)?[{xAxis:chart.__frameX(sec)}]:[]};
    chart.setOption({series:[{id:'frame-pin',markLine:line}]});
  }

  function androidTimeAxis(rows, idxArr) {
    _catTimes = timeAxis(rows, idxArr);
    _totalDurSec = (rows[rows.length - 1].t_ms || 0) / 1000;
    return {
      type: 'category', data: _catTimes, name: '秒', nameTextStyle: {fontSize: 10},
      axisLabel: {fontSize: 10, formatter: function (val) {
        if (_zoomWindowSec === null || _zoomWindowSec >= 40) return Math.round(val) + '';
        return (Math.round(val * 10) / 10) + '';
      }},
    };
  }

  // ---------------- 各指标渲染 ----------------
  var frameTimeReaders = ['frame_p50_ms', 'frame_p95_ms', 'frame_max_ms'].map(key => r => fpsMetric(r,key));
  var cpuReaders = [r => r.cpu?.cpu_total_pct ?? null, r => r.cpu?.cpu_proc_pct ?? null];
  function cpuOfDevice(r) {
    var p = r.cpu?.cpu_proc_pct;
    return Number.isFinite(p) ? Math.round(p / _cores * 100) / 100 : null;
  }
  var memoryReaders = ['pss_kb', 'vmrss_kb'].map(key => r => {
    var kb = r.mem?.[key];
    return kb == null ? null : Math.round(kb / 1024 * 10) / 10;
  });
  var networkReaders = [r => r.net?.rx_kbps ?? null, r => r.net?.tx_kbps ?? null];
  var readTemperature = r => r.therm?.temp_c ?? null;

  // All Android panels share one category axis. Reserve original timestamps of
  // each line's peak and its preceding row, so a skipped gap can't hide a peak.
  function retainMetricPeaks(indices, keep) {
    var changed = false;
    keep.forEach(function (index) {
      if (indices.includes(index)) return;
      var nearest = -1;
      for (var i=1; i<indices.length-1; i++) {
        if (keep.has(indices[i])) continue;
        if (nearest < 0 || Math.abs(indices[i]-index) < Math.abs(indices[nearest]-index)) nearest = i;
      }
      if (nearest >= 0) { indices[nearest] = index; changed = true; }
    });
    if (changed) indices.sort((a,b) => a-b);
  }

  function renderFrameTime(chart, rows, zoom, idxArr, xAxis, profiles) {
    var values = frameTimeReaders.map(read => series(rows,read,idxArr));
    var windowed = hasFpsWindowSummary(rows);
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis, frameTimeMs: true, scaleEligible: true, axisProfiles: profiles,
      yAxis: { type: 'value', name: 'ms', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: [
        { name: 'P50', data: values[0], color: COLORS.p50, lineStyle: { width: 1.4, color: COLORS.p50 } },
        { name: windowed ? 'P95(短窗峰值)' : 'P95', data: values[1], color: COLORS.p95, lineStyle: { width: 1.6, color: COLORS.p95 } },
        { name: windowed ? 'Max(短窗峰值)' : 'Max', data: values[2], color: COLORS.max, lineStyle: { width: 1.2, color: COLORS.max } },
      ],
    });
  }

  function renderCpu(chart, rows, zoom, idxArr, xAxis, profiles) {
    var total = series(rows, cpuReaders[0], idxArr);
    var proc = series(rows, cpuReaders[1], idxArr);
    // v41：进程占整机% = cpu_proc_pct ÷ 核数。核数从 /api/status（实时）或 jsonl
    // meta 行（历史）取得；未知时不渲染该曲线（setCores 未注入 / meta 缺失）。
    var procOfTotal = _cores ? series(rows, cpuOfDevice, idxArr) : null;
    var seriesList = [
      { name: '整机%', data: total, color: COLORS.cpu_total, lineStyle: { width: 1.6, color: COLORS.cpu_total } },
      { name: '进程%', data: proc, color: COLORS.cpu_proc, lineStyle: { width: 1.6, color: COLORS.cpu_proc } },
    ];
    if (procOfTotal) {
      seriesList.push({
        name: '进程占整机%', data: procOfTotal, color: COLORS.cpu_proc_of_total,
        lineStyle: { width: 1.4, color: COLORS.cpu_proc_of_total },
      });
    }
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis, axisProfiles: profiles,
      yAxis: { type: 'value', name: '%', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: seriesList,
    });
  }

  function renderMem(chart, rows, zoom, idxArr, xAxis, profiles) {
    var pss = series(rows, memoryReaders[0], idxArr);
    var rss = series(rows, memoryReaders[1], idxArr);
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis, axisProfiles: profiles,
      yAxis: { type: 'value', name: 'MB', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: [
        { name: 'PSS MB', data: pss, color: COLORS.pss, lineStyle: { width: 1.6, color: COLORS.pss } },
        { name: 'RSS MB', data: rss, color: COLORS.rss, lineStyle: { width: 2.2, color: COLORS.rss } },
      ],
    });
  }

  function renderNet(chart, rows, zoom, idxArr, xAxis, profiles) {
    var rx = series(rows, networkReaders[0], idxArr);
    var tx = series(rows, networkReaders[1], idxArr);
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis, axisProfiles: profiles,
      yAxis: { type: 'value', name: 'KB/s', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: [
        { name: downLabel, rateDirection:downLabel, data: rx, color: COLORS.rx, lineStyle: { width: 1.6, color: COLORS.rx } },
        { name: upLabel, rateDirection:upLabel, data: tx, color: COLORS.tx, lineStyle: { width: 1.6, color: COLORS.tx } },
      ],
    });
  }

  function renderTemp(chart, rows, zoom, idxArr, xAxis, profiles) {
    var values = series(rows, readTemperature, idxArr);
    profiles = profiles || [profileMetricAxis([{data:values}], true)];
    // v48（UI优化 2.3）：温度下界按数据自适应——原固定 25 在冬天/散热好的机型上
    // 会把曲线截断贴底；取数据最小值-2，无数据回退 25
    var tMin = profiles[0] && profiles[0].min;
    var tempAxisMin = (tMin != null) ? Math.floor(tMin - 2) : 25;
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis, axisProfiles: profiles,
      yAxis: { type: 'value', name: '°C', nameLocation: 'middle', nameGap: 36,
        min: tempAxisMin, axisLabel: { fontSize: 10 } },
      series: [
        { name: '温度°C', data: values, color: COLORS.temp, lineStyle: { width: 1.6, color: COLORS.temp } },
      ],
    });
  }

  // ---------------- 卡片可见性 ----------------
  function setCardVisible(chartId, visible) {
    var el = document.getElementById(chartId);
    if (!el || !el.parentElement) return;
    el.parentElement.style.display = visible ? '' : 'none';
  }

  function hasData(rows, getter) {
    return rows.some(function (r) { var v = getter(r); return typeof v === 'number' && isFinite(v); });
  }

  function androidRangeLines(key, rows) {
    function line(label, group, field, unit, divisor) {
      var values=freshSeries(rows,group,function(r) {
        var v=group==='fps'?fpsMetric(r,field):r[group] && r[group][field];
        return Number.isFinite(v)?v/(divisor||1):null;
      });
      return group==='mem'?memoryRangeLines(label,values,unit,rows,group):rangeStatsLine(label,values,unit);
    }
    var fields=key==='frametime'
      ? [['P50','fps','frame_p50_ms','ms'],['P95','fps','frame_p95_ms','ms'],['Max','fps','frame_max_ms','ms']]
      : window.PerfMetricContract.androidRangeFields(key==='temp'?'therm':key);
    if (key==='cpu' && _cores) fields.push(['进程占整机','cpu','cpu_proc_pct','%',_cores]);
    return fields.flatMap(function(f){return line.apply(null,f);});
  }

  // The history page owns one active Android session. Keep metric projection
  // and ordering synchronous, but avoid creating a canvas for each offscreen card.
  function mountHistoryCharts(charts, rows, root) {
    var closed = false, events = [];
    var connect = linkAndroidPointers([]);
    var observer=window.PerfChartViewport({root:root,margin:'100px 0px',once:true});

    function mount(key, paint, deferred) {
      var chart = charts[key] = makeChart('chart-' + key, 'report');
      paint(chart);
      connect(chart);
      bindClickPin(chart);
      _pinCharts.push(chart);
      if (deferred) {
        _dz.charts.push(chart);
        if (_dz.start !== 0 || _dz.end !== 100) zoomChart(chart);
        if (events.length) renderEvents({[key]:chart}, rows, events, false);
        _refreshPinAfterZoom();
      }
    }

    _pinCharts = [];
    _zoomWindowSec = null;
    var bottom = root.getBoundingClientRect().bottom;
    renderAll(charts, rows, {zoom:true, mount:function(key, paint) {
      var el = document.getElementById('chart-' + key);
      // Always mount one series for the full range waveform, even on short screens.
      if (!observer || !_pinCharts.length || el.getBoundingClientRect().top <= bottom) {
        mount(key, paint, false);
      } else {
        observer.observe(el, {pendingDraw:()=>mount(key,paint,true)});
      }
    }});
    return {
      setEvents:function(items) {
        if (closed) return;
        events = items;
        renderEvents(charts, rows, items);
      },
      dispose:function() {
        closed = true;
        if (observer) observer.disconnect();
        clearTimeSliders();
        clearChartRange();
        _zoomLabelTimeline = null;
        _dz.charts = []; _dz.rows = []; _dz.n = 0;
        _pinCharts = []; _pinRows = []; _pinIdx = _pinFramePoint = null;
        Object.keys(charts).forEach(function(key) {
          var chart = charts[key];
          if (!chart) return;
          var el = chart.getDom();
          forgetAxisScale(chart);
          chart.dispose();
          // Direct pointer listeners capture this instance. Replace only its
          // empty plot, keeping the sortable card, header and layout intact.
          el.replaceWith(el.cloneNode(false));
          charts[key] = null;
        });
      }
    };
  }

  function renderAll(charts, rows, opts) {
    var zoom = !!(opts && opts.zoom);
    if (!rows.length) return;
    // v58（性能）：长报告降采样——仅对显示数据（类目/系列输入）抽稀，统计仍走全量
    _dispIdx = _downsampleIndices(rows.length, DISP_MAX_POINTS);
    var idxArr = _dispIdx;
    // 无数据指标自动隐藏对应卡片。
    // hasData 用 typeof number 判断（合法 0 值——静止 FPS/空载 CPU——不会隐藏卡片；
    // 2026-08-21 复核：getter 显式返回 null 代替 && 短路，语义等价且更清晰）
    var frameWindows = androidFrameWindows(rows);
    var fpsVisible = frameWindows.some(p => p.fps != null || p.jank != null);
    var frameVisible = hasData(rows, function (r) { return r.fps ? r.fps.frame_p95_ms : null; });
    var cpuVisible = hasData(rows, function (r) { return r.cpu ? r.cpu.cpu_total_pct : null; });
    var memVisible = hasData(rows, function (r) { return r.mem ? r.mem.pss_kb : null; });
    var netVisible = hasData(rows, function (r) {
      if (!r.net) return null;
      return r.net.rx_kbps != null ? r.net.rx_kbps : r.net.tx_kbps;
    });
    var gpuLoad = hasData(rows, r=>r.gpu?.load_pct);
    setCardVisible('chart-gpu', gpuLoad);
    var tempVisible = rows.some(r => Number.isFinite(readTemperature(r)));

    setCardVisible('chart-fps', fpsVisible);
    setCardVisible('chart-frametime', frameVisible);
    setCardVisible('chart-cpu', cpuVisible);
    setCardVisible('chart-mem', memVisible);
    setCardVisible('chart-net', netVisible);
    setCardVisible('chart-temp', tempVisible);

    var profiles = {};
    if (idxArr) {
      var keep = new Set();
      function fullAxis(readers, keepMin, withScale) {
        var profile = profileMetricAxis(readers.map(read => ({data:rows, read:read})), !withScale);
        if (!profile) return null;
        var extrema = keepMin ? profile.peakIndices.concat(profile.minIndices) : profile.peakIndices;
        extrema.forEach(function(i) {
          if (i > 0) { keep.add(i - 1); keep.add(i); }
        });
        return profile;
      }
      if (frameVisible && (charts.frametime || opts?.mount)) profiles.frametime = [fullAxis(frameTimeReaders, false, true)];
      if (cpuVisible && (charts.cpu || opts?.mount)) profiles.cpu = [fullAxis(_cores ? cpuReaders.concat(cpuOfDevice) : cpuReaders)];
      if (memVisible && (charts.mem || opts?.mount)) profiles.mem = [fullAxis(memoryReaders)];
      if (netVisible && (charts.net || opts?.mount)) profiles.net = networkReaders.map(read => fullAxis([read]));
      if (tempVisible && (charts.temp || opts?.mount)) profiles.temp = [fullAxis([readTemperature], true)];
      if (gpuLoad) fullAxis([r=>r.gpu?.load_pct],true);
      retainMetricPeaks(idxArr, keep);
    }
    var xAxis = androidTimeAxis(rows, idxArr);
    var displayRows=androidDisplayRows(rows);
    // All cards share one set of time coordinates, source periods and peak indices.
    // History may defer the chart itself. Live and exported views draw immediately.
    var draw = {
      fps: c => renderFrameChart(c,{points:frameWindows,zoom:zoom,live:c.group==='live',xAxis:xAxis}),
      frametime: c => renderFrameTime(c,rows,zoom,idxArr,xAxis,profiles.frametime),
      cpu: c => renderCpu(c,displayRows,zoom,idxArr,xAxis,profiles.cpu),
      mem: c => renderMem(c,displayRows,zoom,idxArr,xAxis,profiles.mem),
      net: c => renderNet(c,displayRows,zoom,idxArr,xAxis,profiles.net),
      temp: c => renderTemp(c,displayRows,zoom,idxArr,xAxis,profiles.temp),
      gpu: c => renderMetric(c,{zoom:zoom,live:!zoom,session:opts?.session,xAxis:xAxis,
        series:[{name:'GPU 负载',gpuAxis:'load',color:COLORS.gpuLoad,
          data:series(displayRows,r=>r.gpu?.load_pct ?? null,idxArr),valueFormatter:v=>v+' %'}]
      },{replaceMerge:['series']})
    };
    var available = {fps:fpsVisible,frametime:frameVisible,cpu:cpuVisible,mem:memVisible,
      net:netVisible,gpu:gpuLoad,temp:tempVisible};
    Object.keys(available).forEach(function(k) {
      if (!available[k]) return;
      if (opts?.mount) opts.mount(k,c => paint(k,c));
      else if (charts[k]) paint(k,charts[k]);
    });

    function paint(k,c) {
      draw[k](c);
      if (k !== 'fps') c.__rangeSource = {
        pixel:function(sec) {
          if (sec<rows[0].t_ms/1000) return -1;
          var i=timeToCategoryIndex(_catTimes,sec);
          return c.convertToPixel({xAxisIndex:0},Math.round(i));
        },
        seconds:function(x,y) {
          var index=_pinIndexAtLocal(c,c.getDom(),x,y);
          return rows[idxArr?idxArr[index]:index].t_ms/1000;
        },
        lines:function(a,b) {
          var lines=androidRangeLines(k,rows.filter(function(r){var t=r.t_ms/1000;return t>=a && t<=b;}));
          if(k==='net')lines.push(networkSelectionLine(androidTrafficWindows(rows),0,1000,a,b,true));
          return lines;
        }
      };
      var el = c.getDom && c.getDom();
      if (!el || c.getWidth() !== el.clientWidth || c.getHeight() !== el.clientHeight) resizeChart(c);
    }
  }

  // ---------------- 统计栏 ----------------
  function networkVolume(bytes, estimated) {
    if (!Number.isFinite(bytes) || bytes < 0) return '—';
    var mb = bytes / 1000000;
    var value = mb > 0 && mb < 0.01 ? '<0.01' : mb.toLocaleString('zh-CN', {maximumFractionDigits:2});
    return (estimated ? '约 ' : '') + value + ' MB';
  }

  function* androidTrafficWindows(rows) {
    var previous=null;
    for(var row of rows){
      var meta=row.metric_meta?.net, net=row.net;
      if(!meta || !net || !Number.isInteger(meta.seq) || meta.seq<0 || !Number.isFinite(meta.sampled_at_ms)){
        previous=null;continue;
      }
      if(meta.is_reused || previous?.meta.seq===meta.seq)continue;
      var last=previous;
      if(net.error && net.error!=='counter_reset' && net.error!=='interface_changed'){previous=null;continue;}
      previous={meta:meta,net:net,target:row.target};
      if(!last || meta.seq!==last.meta.seq+1 || row.target!==last.target || net.scope!==last.net.scope || net.pid!==last.net.pid)continue;
      var start=last.meta.sampled_at_ms,end=meta.sampled_at_ms;
      if(end<=start)continue;
      var windows={};
      for(var [direction,rate] of [['down',net.rx_kbps],['up',net.tx_kbps]]){
        if(Number.isFinite(rate) && rate>=0)windows[direction]=[start,rate*1024*(end-start)/1000];
      }
      yield {time:end,network_windows:windows};
    }
  }

  function networkSelectionLine(points,origin,scale,a,b,estimated) {
    var totals={up:null,down:null},partial={up:false,down:false};
    for(var point of points){
      if(!point.network_windows)continue;
      var end=(point.time-origin)/scale;
      for(var direction of ['up','down']){
        var win=point.network_windows[direction];
        if(!win)continue;
        var start=(win[0]-origin)/scale, duration=end-start;
        var overlap=Math.min(end,b)-Math.max(start,a);
        if(overlap<=0 || duration<=0)continue;
        totals[direction]=(totals[direction]??0)+win[1]*(overlap/duration);
        if(start<a || end>b)partial[direction]=true;
      }
    }
    var both=totals.up!==null && totals.down!==null ? totals.up+totals.down : null;
    return '下行小计 '+networkVolume(totals.down,estimated||partial.down)+'　上行小计 '+networkVolume(totals.up,estimated||partial.up)+
      '　合计 '+networkVolume(both,estimated||partial.up||partial.down);
  }

  function updateNetworkTotals(container, totals, estimated, hint, colors) {
    container.children[0].textContent = '上行总计 ' + networkVolume(totals && totals.up,estimated);
    container.children[1].textContent = '下行总计 ' + networkVolume(totals && totals.down,estimated);
    container.children[0].style.color = colors && colors.up || COLORS.tx;
    container.children[1].style.color = colors && colors.down || COLORS.rx;
    container.title = hint;
  }

  function updateStats(charts, rows, options) {
    function put(id, text) { var el = document.getElementById(id); if (el) el.textContent = text; }
    // v61：FPS 统计栏附带缺数构成——区分"链路读取失败(probe_fail)"与"无渲染层(no_layer)"，
    // 避免只看到一条空白曲线却不知道缺了多少点、为什么缺（2026-09-11 事故复盘）
    put('stat-fps', 'FPS ' + statText(freshSeries(rows, 'fps', function (r) { return r.fps ? r.fps.fps : null; }), '').split(' · P95')[0] +
        ((options && options.history) ? '' : fpsMissingNote(rows) + fpsQualityNote(rows)));
    put('stat-frametime', (hasFpsWindowSummary(rows) ? '帧时间P95(短窗峰值) ' : '帧时间P95 ') +
        statText(freshSeries(rows, 'fps', function (r) { return fpsMetric(r, 'frame_p95_ms'); }), 'ms', 1));
    put('stat-cpu', '进程CPU ' + statText(freshSeries(rows, 'cpu', function (r) { return r.cpu ? r.cpu.cpu_proc_pct : null; }), '%'));
    put('stat-mem', 'PSS ' + statText(freshSeries(rows, 'mem', function (r) { return r.mem && r.mem.pss_kb != null ? r.mem.pss_kb / 1024 : null; }), ' MB'));
    put('stat-net', '下行 ' + statText(freshSeries(rows, 'net', function (r) { return r.net ? r.net.rx_kbps : null; }), 'KB/s', 1));
    var traffic = document.getElementById('net-totals');
    if (traffic) {
      updateNetworkTotals(traffic, options && options.networkTotals, true,
          '全程整机流量按相邻有效网络采样的速率和时长估算。复用读数、缺测及采样序号断档跳过。1 MB = 1,000,000 字节。');
    }
    put('stat-temp', '温度 ' + statText(freshSeries(rows, 'therm', function (r) { return r.therm ? r.therm.temp_c : null; }), '°C', 1));
  }

  // ---------------- 统计汇总 ----------------
  function androidJankDurations(rows, onWindow) {
    const missing = {bigJankCount: null, stutterPct: null};
    if (!Array.isArray(rows)) return missing;

    let lastSeq = 0;
    let target;
    let generation;
    let intervalTime = 0;
    let jankTime = 0;
    let bigJankCount = 0;

    function sameTarget(record) {
      if (record.target != null) {
        if (typeof record.target !== 'string' || !record.target.trim()
            || (target !== undefined && record.target !== target)) return false;
        target = record.target;
      }
      if (record.target_generation != null) {
        const value = record.target_generation;
        if (!Number.isSafeInteger(value) || value < 0
            || (generation !== undefined && value !== generation)) return false;
        generation = value;
      }
      return true;
    }

    function hasObservedFrames(data) {
      return data && (data.fps > 0 || data.jank_total > 0 || data.jank_count > 0);
    }

    for (const row of rows) {
      if (!row || typeof row !== 'object' || row.event === 'target_switch') return missing;
      if (row.event) continue;
      if (!sameTarget(row)) return missing;

      const windows = row.fps_windows === undefined ? [] : row.fps_windows;
      const intervals = row.frame_intervals_ns === undefined ? [] : row.frame_intervals_ns;
      if (!Array.isArray(windows) || !Array.isArray(intervals)) return missing;
      const summary = row.fps_window_summary;
      if (!windows.length && (hasObservedFrames(summary)
          || (hasObservedFrames(row.fps) && row.metric_meta?.fps?.is_reused !== true))) return missing;

      let offset = 0;
      let rowJank = 0;
      for (const window of windows) {
        if (!window || !Number.isSafeInteger(window.seq) || window.seq <= lastSeq
            || !sameTarget(window)) return missing;
        lastSeq = window.seq;

        const data = window.data;
        if (!data || typeof data !== 'object' || Array.isArray(data) || !sameTarget(data)) return missing;
        const {jank_total: total, jank_count: count, source, layer} = data;
        if (data.fps != null && (!Number.isFinite(data.fps) || data.fps < 0)) return missing;
        const observed = hasObservedFrames(data);
        if (total == null && count == null) {
          if (observed) return missing;
          continue;
        }
        if (!Number.isSafeInteger(total) || !Number.isSafeInteger(count)
            || count < 0 || count > total || total > 4096 || offset + total > intervals.length) return missing;

        const isSf = (source == null || source === 'sf' || source === 'surfaceflinger_latency')
          && typeof layer === 'string' && /^.+#\d+(?:\(BLAST\))?$/.test(layer)
          && !/^gfxinfo:/i.test(layer.trim());
        if (observed && (!isSf || data.error)) return missing;
        if (!total) continue;

        // The k Jank intervals are the k longest within this window's own threshold.
        const end = offset + total;
        const previousBig = bigJankCount;
        const ranked = count > 0 && count < total ? [] : null;
        for (; offset < end; offset++) {
          const ns = intervals[offset];
          if (!Number.isSafeInteger(ns) || ns <= 0) return missing;
          intervalTime += ns;
          if (ranked) ranked.push(ns);
          else if (count) {
            jankTime += ns;
            if (ns > 125000000) bigJankCount++;
          }
        }
        if (ranked) {
          ranked.sort((a, b) => b - a);
          if (ranked[count - 1] === ranked[count]) return missing;
          for (let j = 0; j < count; j++) {
            const ns = ranked[j];
            jankTime += ns;
            if (ns > 125000000) bigJankCount++;
          }
        }
        if (onWindow) onWindow(window, bigJankCount - previousBig);
        rowJank += count;
      }
      if (offset !== intervals.length || (summary && (
        (summary.jank_total != null && summary.jank_total !== offset)
        || (summary.jank_count != null && summary.jank_count !== rowJank)
      ))) return missing;
    }

    return intervalTime > 0 && Number.isSafeInteger(intervalTime)
      ? {bigJankCount, stutterPct: jankTime / intervalTime * 100}
      : missing;
  }

  // Live repaints reuse the same immutable report rows. Verify their intervals
  // once, using the same window classification as the full-report overview.
  var androidFrameRowCache = new WeakMap();
  function androidFrameRow(row) {
    if (androidFrameRowCache.has(row)) return androidFrameRowCache.get(row);
    var result = [];
    function add(timeMs, data, counts, big, seq) {
      if (!Number.isFinite(timeMs)) return;
      var valid = counts && !counts.error && Number.isSafeInteger(counts.jank_count) &&
        Number.isSafeInteger(counts.jank_total) && counts.jank_total > 0 &&
        counts.jank_count >= 0 && counts.jank_count <= counts.jank_total;
      result.push({time:timeMs / 1000, fps:data && !data.error && Number.isFinite(data.fps) && data.fps >= 0 ? data.fps : null,
        jank:valid ? counts.jank_count : null, big:valid && Number.isSafeInteger(big) ? big : null, seq:seq});
    }
    var windows = row.fps_windows;
    if (Array.isArray(windows) && windows.length && windows.every(w => w && Number.isFinite(w.sampled_t_ms))) {
      var bigByWindow = new Map();
      var checked = androidJankDurations([row], (window, big) => bigByWindow.set(window, big));
      windows.forEach(function(w) {
        add(w.sampled_t_ms, w.data, w.data, checked.bigJankCount == null ? null : bigByWindow.get(w), w.seq);
      });
    } else if (metricIsFresh(row, 'fps') || row.fps_window_summary?.window_count > 0) {
      // Older files only carry a report-time observation or a rollup of short
      // windows. A rate alone cannot supply an event count.
      var fresh = metricIsFresh(row, 'fps') ? row.fps : null;
      add(row.t_ms, fresh, row.fps_window_summary || fresh, null, null);
    }
    androidFrameRowCache.set(row, result);
    return result;
  }

  function androidFrameWindows(rows) {
    var observations = [], lastSeq = null, previousTime = null, ordered = true;
    rows.forEach(function(row) {
      if (!row || row.event) return;
      androidFrameRow(row).forEach(function(window) {
        if (Number.isSafeInteger(window.seq)) {
          if (lastSeq != null && window.seq <= lastSeq) return;
          if (lastSeq != null && window.seq > lastSeq + 1 && previousTime < window.time) {
            observations.push({time:(previousTime + window.time) / 2, fps:null, jank:null, big:null});
          }
          lastSeq = window.seq;
        }
        if (previousTime != null && window.time < previousTime) ordered = false;
        previousTime = window.time;
        observations.push(window);
      });
    });
    return ordered ? observations : observations.sort((a,b) => a.time - b.time);
  }

  function computeStats(rows, targetSwitched) {
    var fps = freshSeries(rows, 'fps', function (r) { return r.fps ? r.fps.fps : null; });
    // v48（UI优化 4.6）：静止段（fps==0，合法画面非性能问题）不入"最低帧率"统计
    var fpsActive = freshSeries(rows, 'fps', function (r) {
      var v = r.fps ? r.fps.fps : null;
      return (typeof v === 'number' && isFinite(v) && v > 0) ? v : null;
    });
    var jank = freshSeries(rows, 'fps', function (r) {
      var v = fpsMetric(r, 'jank_rate');
      return v != null ? v * 100 : null;
    });
    var ftP95 = freshSeries(rows, 'fps', function (r) { return fpsMetric(r, 'frame_p95_ms'); });
    var cpuProc = freshSeries(rows, 'cpu', function (r) { return r.cpu ? r.cpu.cpu_proc_pct : null; });
    var pss = freshSeries(rows, 'mem', function (r) {
      return r.mem && r.mem.pss_kb != null ? r.mem.pss_kb / 1024 : null;
    });
    var temp = freshSeries(rows, 'therm', function (r) { return r.therm ? r.therm.temp_c : null; });
    var durS = rows.length ? Math.round((rows[rows.length - 1].t_ms || 0) / 1000) : 0;
    // v48（UI优化 1.1）：众数刷新率 → KPI 分级的"满帧 / 帧时间阈值"基准（无则 60）
    var hzCount = {};
    rows.forEach(function (r) {
      if (!metricIsFresh(r, 'fps')) return;
      var f = r.fps && r.fps.refresh_hz;
      if (typeof f === 'number' && isFinite(f)) hzCount[f] = (hzCount[f] || 0) + 1;
    });
    var refresh_hz = null, bestCnt = 0;
    var jankCount = 0, jankTotal = 0;
    rows.forEach(function (r) {
      var s = r && r.fps_window_summary;
      if (s && typeof s.jank_count === 'number' && typeof s.jank_total === 'number' && s.jank_total > 0) {
        jankCount += s.jank_count;
        jankTotal += s.jank_total;
      }
    });
    Object.keys(hzCount).forEach(function (k) {
      if (hzCount[k] > bestCnt) { bestCnt = hzCount[k]; refresh_hz = Number(k); }
    });
    var jankDurations = androidJankDurations(targetSwitched ? [] : rows);
    return {
      count: rows.length, durS: durS,
      fps_avg: avg(fps), fps_min: min(fps), fps_min_active: min(fpsActive), fps_p95: p95(fps),
      jank_avg: jankTotal > 0 ? jankCount / jankTotal * 100 : avg(jank),
      ft_p95_avg: avg(ftP95), frame_tails: frameTails(rows),
      cpu_avg: avg(cpuProc),
      pss_peak: max(pss), pss_avg: avg(pss),
      temp_avg: avg(temp),
      refresh_hz: refresh_hz,
      fps_windowed: hasFpsWindowSummary(rows),
      jank_frame_weighted: jankTotal > 0,
      jank_count: jankTotal > 0 ? jankCount : null,
      big_jank_count: jankDurations.bigJankCount,
      stutter_pct: jankDurations.stutterPct,
      freshness_aware: rows.some(function (r) { return r && r.metric_meta; }),
    };
  }

  function androidReportItems(stats, fpsCv) {
    function fmt(v, d) { return (typeof v === 'number' && isFinite(v)) ? Number(v).toFixed(d) : '-'; }
    // v48（UI优化 1.1）：KPI 语义化分级 + 阈值着色（阈值取自 指标说明.md §1/§2/§12）
    var hz = (typeof stats.refresh_hz === 'number' && isFinite(stats.refresh_hz)) ? stats.refresh_hz : 60;
    var period = 1000 / hz;                     // 刷新周期（ms）
    // FPS：满帧(±5%)绿 / ≥30 黄 / <30 红
    function fpsGrade(v) {
      if (v == null) return '';
      if (v >= hz * 0.95) return 'kpi-good';
      if (v >= 30) return 'kpi-warn';
      return 'kpi-bad';
    }
    // 帧时间 P95：≤2×周期 绿 / ≤4×周期 黄 / >4×周期 红
    function ftGrade(v) {
      if (v == null) return '';
      if (v <= 2 * period) return 'kpi-good';
      if (v <= 4 * period) return 'kpi-warn';
      return 'kpi-bad';
    }
    // 温度：<40 绿 / 40~45 黄 / >45 红
    function tempGrade(v) {
      if (v == null) return '';
      if (v < 40) return 'kpi-good';
      if (v <= 45) return 'kpi-warn';
      return 'kpi-bad';
    }
    function stat(key, field, label, value, digits, unit, grade, hero) {
      return {key:key,field:field,label:label,numericValue:value,value:fmt(value,digits),unit:unit,grade:grade,hero:hero};
    }
    var fpsMinActive = stats.fps_min_active != null ? stats.fps_min_active : stats.fps_min;
    return orderedReportItems([
      stat('fps','mean','平均帧率',stats.fps_avg,1,'fps',fpsGrade(stats.fps_avg),true),
      stat('fps','min','最低帧率(除静止)',fpsMinActive,1,'FPS'),
      stat('jank','sum','Jank · 合计',stats.jank_count,0,'次'),
      stat('big_jank','sum','BigJank · 合计',stats.big_jank_count,0,'次'),
      stat('stutter','weighted_mean','Stutter',stats.stutter_pct,2,'%'),
      stat('frame_p95_ms','p95','帧时间 P95',stats.frame_tails.p95_ms,1,'ms',ftGrade(stats.frame_tails.p95_ms),true),
      stat('low1','low1','1% Low',stats.frame_tails.low1,1,'FPS','',true),
      stat('low5','low5','5% Low',stats.frame_tails.low5,1,'FPS','',true),
      stat('cpu_process_pct','mean','平均进程CPU',stats.cpu_avg,1,'%'),
      stat('mem_pss_kb','max','峰值内存',stats.pss_peak,1,'MB (PSS)'),
      stat('mem_pss_kb','mean','平均内存',stats.pss_avg,1,'MB (PSS)'),
      stat('therm_temp_c','mean','平均温度',stats.temp_avg,1,'°C',tempGrade(stats.temp_avg))
    ],fpsCv);
  }
  function renderSummary(elId, stats, fpsCv) {
    var el = document.getElementById(elId);
    if (!el || !stats) return;
    el.title=frameTailHint(stats.frame_tails);
    var items = androidReportItems(stats,fpsCv);
    writeSummary(el,items);
    el.hidden = !items.length;
    // v49（需求 A）：删除"采集时长"元信息卡——时长/点数已移到报告标题行
    // （report.html selectRun 内拼入 meta-primary），汇总卡区不再显示，避免换行难看。
  }

  // ---------------- 数据完整度：缺数率 / 缺数原因 / 缺数区间（v61，2026-09-11 事故复盘） ----------------
  // 背景：run 20260911_162353 因主机 adb 通道瞬时失败，63 个采样点里 51 点取不到 FPS，
  // 而报告只呈现"曲线空白"——看不出缺了多少、为什么缺、缺在哪一段，只能人工反查设备日志。
  // 这里逐指标统计无值点（错误码分布 = 缺数原因）与连续缺数区间，报告顶部明示；
  // computeCompleteness 为纯函数，导出供 tests/frontend/test_nearest_cat.js 断言。
  var COMPLETENESS_METRICS = [
    { key: 'fps', label: 'FPS',
      get: function (r) { return r.fps ? r.fps.fps : null; },
      err: function (r) { return r.fps ? r.fps.error : null; } },
    { key: 'frametime', label: '帧时间',
      get: function (r) { return r.fps ? r.fps.frame_p50_ms : null; } },
    { key: 'cpu', label: 'CPU',
      get: function (r) { return r.cpu ? r.cpu.cpu_proc_pct : null; },
      err: function (r) { return r.cpu ? r.cpu.error : null; } },
    { key: 'mem', label: '内存',
      get: function (r) { return r.mem ? r.mem.pss_kb : null; },
      err: function (r) {
        var m = r.mem;
        if (!m) return null;                     // 该点连对象都没有 → 采样未就绪
        if (m.error) return m.error;             // v70 起采集端带码
        // v71：历史数据（v70 前）内存缺数不带码——pid 为 None 时必然没解析到进程，
        // 据此推断原因，让老报告也能判读（否则只能笼统显示"未取到值"）
        return m.pid == null ? 'no_pid' : null;
      } },
    { key: 'net', label: '网络',
      get: function (r) {
        var n = r.net || {};
        return (n.rx_kbps != null || n.tx_kbps != null) ? 1 : null;
      },
      err: function (r) {
        var n = r.net;
        if (!n) return null;
        if (n.error) return n.error;
        return n.pid == null ? 'no_pid' : null;   // v71：同上（历史数据推断）
      } },
    { key: 'temp', label: '温度',
      get: function (r) { return r.therm ? r.therm.temp_c : null; },
      err: function (r) { return r.therm ? r.therm.error : null; } },
  ];

  // 缺数原因码 → 人话（与采集端错误码一一对应，见 指标说明.md「一、1」「十」）
  var COMPLETENESS_REASONS = {
    paused: '主动暂停采集',
    probe_fail: '链路读取失败',
    gfx_unavailable: 'gfxinfo 不支持该应用，已回退 SurfaceFlinger',
    no_layer: '无渲染层(不在前台)',
    layer_read_fail: '渲染层失效',
    read_fail: '读取失败',
    no_pid: '进程未知(未解析到)',
    temperature_out_of_range: '温度超量程',
    // 兜底：没有错误码的缺数——多是采集线程本点尚无有效读数（首点/采样节奏未到，
    // 如内存 2s 一采的节流点）；v70 之前的历史数据部分指标不记录原因，也会落在这里
    no_value: '未取到值(无原因码)',
  };

  function _isValue(v) { return v != null && typeof v === 'number' && isFinite(v); }

  function metricMissingReason(key, value, fallback) {
    value = value || {};
    if (value.error === 'experiment_' + key + '_disabled' ||
        (value.status === 'paused' && !value.error)) return 'paused';
    return fallback || 'no_value';
  }

  function _reasonText(code) { return COMPLETENESS_REASONS[code] || code; }

  function _reasonTexts(reasons) {
    var parts = [];
    Object.keys(reasons || {}).sort(function (a, b) { return reasons[b] - reasons[a]; })
      .forEach(function (c) { parts.push(_reasonText(c) + ' ' + reasons[c]); });
    return parts.join(' · ');
  }

  // 计算各指标缺数点数/缺数率/原因分布/连续缺数区间（时间单位秒，1 位小数）
  function computeCompleteness(rows) {
    rows = rows || [];
    var total = rows.length;
    var out = { total: total, metrics: {}, worst: null, worst_pct: 0 };
    COMPLETENESS_METRICS.forEach(function (m) {
      var missing = 0, reasons = {}, gaps = [], run = null;
      rows.forEach(function (r) {
        if (_isValue(m.get(r))) {
          if (run) { gaps.push(run); run = null; }
          return;
        }
        missing++;
        var metricKey = m.key === 'frametime' ? 'fps' : (m.key === 'temp' ? 'therm' : m.key);
        var code = metricMissingReason(metricKey, r[metricKey], m.err && m.err(r));
        reasons[code] = (reasons[code] || 0) + 1;
        var t = Math.round((r.t_ms || 0) / 100) / 10;
        if (run) { run.to = t; run.n++; } else { run = { from: t, to: t, n: 1 }; }
      });
      if (run) gaps.push(run);
      var pct = total ? (missing / total * 100) : 0;
      out.metrics[m.key] = { key: m.key, label: m.label, total: total, missing: missing,
                             pct: pct, reasons: reasons, gaps: gaps };
      if (pct > out.worst_pct) { out.worst_pct = pct; out.worst = m.key; }
    });
    return out;
  }

  function completenessGrade(pct) {
    if (pct <= 5) return 'ok';
    if (pct <= 20) return 'warn';
    return 'bad';
  }

  // FPS 统计栏注记：无缺数返回空串（正常报告不显示噪声）
  function fpsMissingNote(rows) {
    var missing = 0, reasons = {};
    (rows || []).forEach(function (r) {
      var f = r.fps || {};
      if (_isValue(f.fps)) return;
      missing++;
      var c = metricMissingReason('fps', f, f.error);
      reasons[c] = (reasons[c] || 0) + 1;
    });
    if (!missing) return '';
    return '  ⚠缺 ' + missing + ' 点（' + _reasonTexts(reasons) + '）';
  }

  // FPS 质量标记注记：只在真实新样本出现低置信/物理上限钳制时显示，
  // 旧 JSONL 无 metric_meta 时按每点真实样本兼容；正常报告返回空串不增加噪声。
  function fpsQualityNote(rows) {
    var low = 0, clamped = 0;
    (rows || []).forEach(function (r) {
      if (!metricIsFresh(r, 'fps')) return;
      var f = r.fps || {};
      if (f.fps_warn === 'low_frames') low++;
      if (f.fps_clamped === true) clamped++;
    });
    var parts = [];
    if (low) parts.push('低帧数低置信 ' + low + ' 点');
    if (clamped) parts.push('FPS钳制 ' + clamped + ' 点');
    return parts.length ? '  ⚠' + parts.join(' · ') : '';
  }

  // 渲染完整度卡片；全部指标完整时不显示（避免正常报告顶部多一块噪声）
  function renderCompleteness(elId, comp) {
    var el = document.getElementById(elId);
    if (!el || !comp || !comp.total) return;
    var worst = comp.worst ? comp.metrics[comp.worst] : null;
    if (!worst || !worst.missing) { el.innerHTML = ''; el.style.display = 'none'; return; }
    var grade = completenessGrade(worst.pct);
    var head = grade === 'bad' ? '⚠️ 数据大面积缺失'
             : grade === 'warn' ? '⚠️ 部分数据缺失' : '数据基本完整';
    // v69：可折叠卡片——默认收起只占一行（徽标 + 一句话摘要 + 箭头），点开展开详情。
    // 收起时 CSS 用 grid-template-rows 0fr→1fr 过渡做展开/收起动效（Chromium/Edge 支持）。
    var summary = worst.label + ' 缺 ' + worst.missing + '/' + worst.total + ' 点（' +
      worst.pct.toFixed(1) + '%）' +
      (Object.keys(worst.reasons).length ? ' · ' + _reasonTexts(worst.reasons) : '');
    var body = '';
    body += '<div class="cmpl-content"><div class="cmpl-sub">最差指标 ' + worst.label +
      '：缺 ' + worst.missing + '/' + worst.total + ' 点（' + worst.pct.toFixed(1) + '%）' +
      (Object.keys(worst.reasons).length ? ' —— ' + _reasonTexts(worst.reasons) : '') +
      '</div><div class="cmpl-table">';
    COMPLETENESS_METRICS.forEach(function (m) {
      var c = comp.metrics[m.key];
      if (!c) return;
      var g = completenessGrade(c.pct);
      body += '<div class="cmpl-row"><span class="cmpl-k">' + c.label + '</span>' +
        '<span class="cmpl-v ' + (c.missing ? g : 'ok') + '">' +
        (c.missing ? (c.missing + '/' + c.total + '（' + c.pct.toFixed(1) + '%）') : '完整') +
        '</span><span class="cmpl-r">' +
        (c.missing ? _reasonTexts(c.reasons) : '') + '</span></div>';
    });
    body += '</div>';
    var gaps = worst.gaps || [];
    if (gaps.length) {
      var chips = gaps.slice(0, 6).map(function (g) {
        var txt = g.n > 1 ? (g.from.toFixed(1) + '~' + g.to.toFixed(1) + 's') : (g.from.toFixed(1) + 's');
        return '<span class="cmpl-gap">' + txt + '</span>';
      }).join('');
      body += '<div class="cmpl-gaps"><span class="cmpl-k">' + worst.label + ' 缺数区间</span>' +
        chips + (gaps.length > 6 ? '<span class="cmpl-r">…共 ' + gaps.length + ' 段</span>' : '') +
        '</div>';
    }
    body += '<div class="cmpl-note">缺数 = 该采样点取不到值（多为设备/adb 链路抖动，' +
      '或目标不在前台；主动暂停会单独注明），曲线在此处断开是如实记录；「无原因码」多为采样未就绪或历史数据' +
      '未记录原因（v70 前），常见原因见 指标说明.md「十」。</div></div>';

    var html = '<button type="button" class="cmpl-toggle" aria-expanded="false" title="点击展开/收起">' +
      '<span class="cmpl-badge ' + grade + '">' + head + '</span>' +
      '<span class="cmpl-toggle-text">' + summary + '</span>' +
      '<span class="cmpl-arrow">▶</span></button>' +
      '<div class="cmpl-body"><div class="cmpl-body-inner">' + body + '</div></div>';
    el.innerHTML = html;
    el.style.display = '';
    // 始终默认收起（不记忆偏好）：这块只在有缺数时出现，常驻只占一行不占地方，
    // 要看详情点一下即可——避免"展开过一次后每份报告都铺开"。
    var btn = el.querySelector('.cmpl-toggle');
    btn.addEventListener('click', function () {
      var now = el.classList.toggle('cmpl-open');
      btn.setAttribute('aria-expanded', now ? 'true' : 'false');
    });
  }

  // 在图上用灰色带标出该指标的缺数区间（直观看到"空洞在哪"）；
  // 端点用 nearestCat 吸附到合法类目值，避免落不到类目轴上静默不渲染。
  function markCompleteness(charts, rows, comp, key) {
    key = key || 'fps';
    if (!charts || !rows || !rows.length || !comp || !comp.metrics[key]) return;
    var chart = charts[key];
    if (!chart) return;
    var gaps = comp.metrics[key].gaps || [];
    var times = rows.map(function (r) { return r.t_ms; });
    // 无缺数时也要执行（data 为空 → 清掉上一份报告残留的灰带）
    var data = [];
    gaps.slice(0, 40).forEach(function (g) {
      var a = nearestCat(times, g.from * 1000), b = nearestCat(times, g.to * 1000);
      if (a == null || b == null) return;
      data.push([{ xAxis: chart.__frameX ? chart.__frameX(a) : a }, { xAxis: chart.__frameX ? chart.__frameX(b) : b }]);
    });
    try {
      chart.setOption({ series: [{ markArea: {
        silent: true, itemStyle: { color: 'rgba(144,164,174,0.14)' }, data: data,
      } }] });
    } catch (e) {}
  }

  // ---------------- Label 时间映射（仅供紧凑 Label 条；不再覆盖图表） ----------------
  function _annotationColor(color, alpha) {
    var m = /^#([0-9a-f]{6})$/i.exec(String(color || ''));
    if (!m) return 'rgba(79,195,247,' + alpha + ')';
    var n = parseInt(m[1], 16);
    return 'rgba(' + ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' +
      (n & 255) + ',' + alpha + ')';
  }

  function annotationMarkAreas(rows, annotations, showLabels) {
    if (!rows || !rows.length) return [];
    var times = rows.map(function (r) { return r.t_ms; });
    var first = times[0], last = times[times.length - 1];
    var data = [];
    (annotations || []).slice(0, 200).forEach(function (a) {
      var start = Number(a && a.start_ms);
      var end = a && a.end_ms == null ? last : Number(a && a.end_ms);
      if (!isFinite(start) || !isFinite(end) || end <= start || end < first || start > last) return;
      var x1 = nearestCat(times, Math.max(first, start));
      var x2 = nearestCat(times, Math.min(last, end));
      if (x1 == null || x2 == null) return;
      var text = String(a.text || '').slice(0, 120);
      data.push([{
        xAxis: x1,
        name: text,
        itemStyle: { color: _annotationColor(a.color, 0.18) },
        label: { show: !!showLabels, formatter: text, color: a.color || '#ffffff',
                 fontSize: 10, position: 'insideTop' },
      }, { xAxis: x2 }]);
    });
    return data;
  }

  function renderAnnotations(charts, rows, annotations) {
    // v96：Label 色带不再贯穿图表。保留此兼容入口用于清除同页面旧状态，
    // 避免热更新/切报告时遗留 v95 的 markArea。
    if (!charts) return;
    Object.keys(charts).forEach(function (key) {
      var chart = charts[key];
      if (!chart) return;
      var dom = chart.getDom && chart.getDom();
      if (dom && dom.parentElement && dom.parentElement.style.display === 'none') return;
      try {
        chart.setOption({ series: [{
          id: 'perfcollect-annotation-bands', type: 'line', data: [], silent: true,
          showSymbol: false, lineStyle: { opacity: 0 }, tooltip: { show: false },
          markArea: { silent: true, data: [] },
        }] });
      } catch (e) {}
    });
  }

  function renderAnnotationList(elId, annotations, onDelete) {
    var el = document.getElementById(elId);
    if (!el) return;
    while (el.firstChild) el.removeChild(el.firstChild);
    var items = annotations || [];
    if (!items.length) { el.style.display = 'none'; return; }
    items.forEach(function (a) {
      var chip = document.createElement('span');
      chip.className = 'annotation-chip';
      chip.style.borderColor = a.color || '#4fc3f7';
      var dot = document.createElement('i');
      dot.style.background = a.color || '#4fc3f7';
      var start = (Number(a.start_ms) / 1000).toFixed(1);
      var end = a.end_ms == null ? '末尾' : (Number(a.end_ms) / 1000).toFixed(1) + 's';
      chip.appendChild(dot);
      chip.appendChild(document.createTextNode(start + 's–' + end + ' · ' + String(a.text || '')));
      if (typeof onDelete === 'function') {
        var remove = document.createElement('button');
        remove.type = 'button';
        remove.title = '删除这条区间备注';
        remove.textContent = '×';
        remove.addEventListener('click', function () { onDelete(a); });
        chip.appendChild(remove);
      }
      el.appendChild(chip);
    });
    el.style.display = '';
  }

  function _startLabelRename(segment) {
    var item = segment && segment.__labelItem;
    var owner = segment && segment.parentNode && segment.parentNode.parentNode;
    var options = owner && owner.__labelOptions;
    if (!item || !item.id || !options || typeof options.onRename !== 'function') return;
    var existing = segment.querySelector('input');
    if (existing) { existing.focus(); return; }
    var labelName = segment.querySelector('.label-segment-name');
    var edit = segment.querySelector('.label-segment-edit');
    var input = document.createElement('input');
    input.type = 'text';
    input.maxLength = 120;
    input.value = String(item.text || '');
    if (labelName) labelName.style.display = 'none';
    if (edit) edit.style.display = 'none';
    segment.appendChild(input);
    var done = false;
    function finish(save) {
      if (done) return;
      done = true;
      var value = input.value.trim();
      if (input.parentNode) input.parentNode.removeChild(input);
      if (labelName) { labelName.style.display = ''; labelName.textContent = save && value ? value : String(item.text || 'Label'); }
      if (edit) edit.style.display = '';
      if (save && value && value !== item.text) options.onRename(item, value);
    }
    input.addEventListener('click', function (e) { e.stopPropagation(); });
    input.addEventListener('keydown', function (e) {
      e.stopPropagation();
      if (e.key === 'Enter') { e.preventDefault(); finish(true); }
      else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
    });
    input.addEventListener('blur', function () { finish(true); });
    input.focus();
    input.select();
  }

  function _newLabelSegment(track, key) {
    var segment = document.createElement('span');
    segment.dataset.labelKey = key;
    var labelName = document.createElement('span');
    labelName.className = 'label-segment-name';
    segment.appendChild(labelName);
    var edit = document.createElement('span');
    edit.className = 'label-segment-edit';
    edit.textContent = '✎';
    segment.appendChild(edit);
    segment.addEventListener('click', function (e) {
      e.stopPropagation();
      _startLabelRename(segment);
    });
    segment.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault(); e.stopPropagation(); _startLabelRename(segment);
      }
    });
    track.appendChild(segment);
    return segment;
  }

  function _alignLabelTrackToChart(el, track, chartId) {
    // 先清掉上次宽度下的动态边距，再量取真实布局；getBoundingClientRect 会同步布局。
    track.style.marginLeft = '0px';
    track.style.marginRight = '0px';
    if (!chartId || typeof echarts === 'undefined') return;
    var chartEl = document.getElementById(chartId);
    var chart = chartEl && echarts.getInstanceByDom(chartEl);
    if (!chart || !chartEl.offsetWidth) return;
    var base = track.getBoundingClientRect();
    var chartRect = chartEl.getBoundingClientRect();
    // Label 轨道的左右边界与 ECharts grid 完全重合，而非与图表卡片外框重合。
    var targetLeft = chartRect.left + GRID_PAD.left;
    var targetRight = chartRect.right - GRID_PAD.right;
    var leftGap = Math.max(0, targetLeft - base.left);
    var rightGap = Math.max(0, base.right - targetRight);
    track.style.marginLeft = leftGap + 'px';
    track.style.marginRight = rightGap + 'px';
  }

  // 按 Label ID 增量更新位置/宽度：实时采样继续推动当前段增长，正在输入的节点不销毁。
  // 分段使用轨道右侧独立按钮；点击任意已落盘色块只负责改名，彻底隔离两种操作。
  function revealHistoryLabels(el, current) {
    requestAnimationFrame(function(){
      if (!current() || !el) return;
      el.classList.remove('label-pending');
      el.classList.add('label-reveal');
    });
  }
  function renderLabelTimeline(elId, rows, annotations, options) {
    var el = document.getElementById(elId);
    if (!el) return;
    options = options || {};
    if (options.followZoom) {
      _zoomLabelTimeline = { elId: elId, rows: rows,
                             annotations: annotations, options: options };
    }
    el.__labelOptions = options;
    var track = el.querySelector('.label-track');
    if (!track) {
      track = document.createElement('div');
      track.className = 'label-track';
      el.appendChild(track);
    }
    el.style.display = '';

    var split = el.querySelector('.label-split-button');
    if (typeof options.onPin === 'function') {
      if (!split) {
        split = document.createElement('button');
        split.type = 'button';
        split.className = 'label-split-button';
        split.textContent = '＋ 分段';
        split.title = '在当前最新采样时刻切换到下一个 Label';
        split.addEventListener('click', function (e) {
          e.stopPropagation();
          var current = el.__labelOptions;
          if (current && typeof current.onPin === 'function') current.onPin();
        });
        el.appendChild(split);
      }
    } else if (split && split.parentNode) {
      split.parentNode.removeChild(split);
    }

    var items = annotations || [];
    if (!items.length && rows && rows.length && typeof options.onPin === 'function') {
      items = [{ start_ms: rows[0].t_ms, end_ms: null,
                 text: 'Label1', color: '#ef5664' }];
    }
    var empty = track.querySelector('.label-track-empty');
    if (!rows || !rows.length || !items.length) {
      track.querySelectorAll('.label-segment').forEach(function (node) { node.remove(); });
      if (!empty) {
        empty = document.createElement('span');
        empty.className = 'label-track-empty';
        track.appendChild(empty);
      }
      empty.textContent = typeof options.onPin === 'function' ? '等待首个采样点…' : '暂无 Label';
      el.style.display = '';
      return;
    }
    if (empty && empty.parentNode) empty.parentNode.removeChild(empty);

    _alignLabelTrackToChart(el, track, options.alignChartId);

    var existing = {};
    track.querySelectorAll('.label-segment').forEach(function (node) {
      existing[node.dataset.labelKey] = node;
    });
    var keep = {};
    var fullFirst = Number(rows[0].t_ms), fullLast = Number(rows[rows.length - 1].t_ms);
    var fullSpan = Math.max(1, fullLast - fullFirst);
    var displayTimes = options.timeBounds ? [] : _dispIdx
      ? _dispIdx.map(function (i) { return Number(rows[i] && rows[i].t_ms); })
      : rows.map(function (r) { return Number(r && r.t_ms); });
    var indexWindow = options.followZoom
      ? zoomCategoryWindow(displayTimes.length, _dz.start, _dz.end)
      : null;
    var indexSpan = indexWindow ? Math.max(0.000001, indexWindow.end - indexWindow.start) : 0;
    var first = options.followZoom && displayTimes.length
      ? displayTimes[Math.max(0, Math.floor(indexWindow.start))] : fullFirst;
    var last = options.followZoom && displayTimes.length
      ? displayTimes[Math.min(displayTimes.length - 1, Math.ceil(indexWindow.end))] : fullLast;
    if (options.timeBounds) { first = options.timeBounds[0]; last = options.timeBounds[1]; }
    var spanMs = Math.max(1, last - first);
    items.forEach(function (a, index) {
      var start = Number(a && a.start_ms);
      var end = a && a.end_ms == null ? fullLast : Number(a && a.end_ms);
      if (!isFinite(start) || !isFinite(end)) return;
      var leftPct, rightPct;
      if (indexWindow) {
        var startIndex = timeToCategoryIndex(displayTimes, start);
        var endIndex = timeToCategoryIndex(displayTimes, end);
        if (startIndex == null || endIndex == null || endIndex <= indexWindow.start ||
            startIndex >= indexWindow.end) return;
        leftPct = (Math.max(indexWindow.start, startIndex) - indexWindow.start) * 100 / indexSpan;
        rightPct = (Math.min(indexWindow.end, endIndex) - indexWindow.start) * 100 / indexSpan;
      } else {
        if (end <= first || start >= last) return;
        leftPct = (Math.max(first, start) - first) * 100 / spanMs;
        rightPct = (Math.min(last, end) - first) * 100 / spanMs;
      }
      var key = String(a.id || ('preview-' + index));
      keep[key] = true;
      var segment = existing[key] || _newLabelSegment(track, key);
      segment.__labelItem = a;
      segment.className = 'label-segment' + (a.end_ms == null ? ' active' : '');
      var left = Math.max(0, Math.min(100, leftPct));
      var right = Math.max(0, Math.min(100, rightPct));
      segment.style.left = left + '%';
      segment.style.width = Math.max(1.5, right - left) + '%';
      segment.style.background = a.color || '#4fc3f7';
      var canRename = !!(a.id && typeof options.onRename === 'function');
      segment.classList.toggle('editable', canRename);
      segment.tabIndex = canRename ? 0 : -1;
      segment.title = String(a.text || 'Label');
      segment.setAttribute('aria-label', segment.title);
      var labelName = segment.querySelector('.label-segment-name');
      var edit = segment.querySelector('.label-segment-edit');
      if (!segment.querySelector('input') && labelName) labelName.textContent = String(a.text || 'Label');
      if (edit) edit.style.display = canRename ? '' : 'none';
    });
    Object.keys(existing).forEach(function (key) {
      if (!keep[key] && existing[key].parentNode) existing[key].parentNode.removeChild(existing[key]);
    });
    el.style.display = '';
  }

  // ---------------- 事件标注层（2026-08-14 模式1：logcat console.log 叠加） ----------------
  // 把事件按 t_ms 映射到 x 轴类目值，在每张图画竖线标注；
  // 第一张图（FPS）附带文字标签，其余图只画线（避免标签 6 次重复）。
  // v36 修复：类目轴值是采样点时间（rows 的 t_ms 递增，多为整数秒），事件时刻
  // （如 10.4s）未必命中类目 → 此前 Math.round(ev.t_ms/100)/10 映射的类目在
  // ECharts 类目轴中找不到对应值会静默不渲染（大部分事件线丢失）。
  // 改为二分找最近采样点，保证标注线一定落在曲线窗口内。
  // v40：抽成纯函数并导出（window.PerfCharts.nearestCat），便于脱离浏览器做边界断言
  // （见 tests/frontend/test_nearest_cat.js）。times 必须是递增的 t_ms 数组。
  // 返回类目轴取值（秒，1 位小数）；times 为空或 ms 无效返回 null。
  function nearestCat(times, ms) {
    if (ms == null || !times || !times.length) return null;
    var cat = function (v) { return Math.round(v / 100) / 10; };
    if (ms <= times[0]) return cat(times[0]);
    if (ms >= times[times.length - 1]) return cat(times[times.length - 1]);
    var lo = 0, hi = times.length - 1;
    while (lo < hi - 1) {
      var mid = (lo + hi) >> 1;
      if (times[mid] <= ms) lo = mid; else hi = mid;
    }
    // 等距时取左侧采样点（与统计栏"落在哪个采样点"口径一致）
    return (ms - times[lo] <= times[hi] - ms) ? cat(times[lo]) : cat(times[hi]);
  }

  function renderEvents(charts, rows, events, labelFirst) {
    if (!events || !events.length || !rows || !rows.length) return;
    var MAX_EV = 200;
    var times = rows.map(function (r) { return r.t_ms; });
    var markers = [];
    events.forEach(function (ev) {
      if (markers.length >= MAX_EV) return;
      if (!ev || ev.t_ms == null) return;
      // 完整 Java/Native 堆栈保留在 *.crash.log 与 events.jsonl 中；图表只画
      // 崩溃主事件和进程状态沿，避免几十条栈帧变成一片红色竖线。
      if (ev.kind === 'crash_log') return;
      var cat = nearestCat(times, ev.t_ms);
      if (cat === null) return;
      var isCrash = ev.kind === 'confirmed_crash' || ev.kind === 'anr' ||
                    ev.kind === 'system_kill';
      var isExit = ev.kind === 'process_exit';
      var isRestart = ev.kind === 'process_restart';
      var isErr = isCrash || ev.level === 'E' || ev.level === 'F';
      var color = isErr ? 'rgba(239,83,80,0.75)' :
                  (isExit ? 'rgba(255,183,77,0.75)' :
                  (isRestart ? 'rgba(79,195,247,0.75)' : 'rgba(79,195,247,0.55)'));
      markers.push({
        xAxis: cat,
        lineStyle: {
          color: color,
          width: 1, type: 'dashed',
        },
        label: {
          show: true,
          formatter: String(ev.text || '').slice(0, 16),
          fontSize: 9,
          color: isErr ? '#ef5350' : (isExit ? '#ffb74d' : '#4fc3f7'),
          position: 'insideEndTop',
        },
      });
    });
    if (!markers.length) return;
    var ids = Object.keys(charts);
    ids.forEach(function (id, idx) {
      var c = charts[id];
      if (!c) return;
      var mk = markers.map(function (m) {
        var o = { xAxis: m.xAxis, lineStyle: m.lineStyle };
        if (idx === 0 && labelFirst !== false) o.label = m.label;   // 仅首图带标签
        return o;
      });
      try {
        c.setOption({ series: [{ markLine: { symbol: 'none', silent: true, data: mk } }] });
      } catch (e) {}
    });
  }

  // Receive every point immediately; schedule chart work independently.
  // Each platform keeps its own point cap; live plots and Labels share this time limit.
  function recentLivePoints(points, timeKey, unit) {
    var unitsPerSecond = {s:1, ms:1000, us:1e6, ns:1e9}[unit];
    if (!points.length || !unitsPerSecond) return points;
    var cutoff = points[points.length - 1][timeKey] - 300 * unitsPerSecond;
    if (points[0][timeKey] >= cutoff) return points;
    var low = 0, high = points.length - 1;
    while (low < high) {
      var mid = Math.floor((low + high) / 2);
      if (points[mid][timeKey] < cutoff) low = mid + 1;
      else high = mid;
    }
    return points.slice(low);
  }

  function createLiveBuffer(onRender, options) {
    options = options || {};
    var limit = options.limit || 600;
    var delay = options.delay == null ? 500 : options.delay;
    var schedule = options.schedule || setTimeout;
    var cancel = options.cancel || clearTimeout;
    var data = [], lastSeq = -1, timer = null, dirty = false;
    var stats = { received: 0, duplicates: 0, trimmed: 0, renders: 0 };
    function flush() {
      if (timer !== null) cancel(timer);
      timer = null;
      if (!dirty) return;
      dirty = false;
      stats.renders++;
      onRender(data.slice());
    }
    return {
      accept: function (batch) {
        if (!Array.isArray(batch)) return;
        batch.forEach(function (row) {
          if (!row || typeof row._seq !== 'number' || !isFinite(row._seq) ||
              typeof row.t_ms !== 'number' || !isFinite(row.t_ms)) return;
          if (row._seq <= lastSeq) { stats.duplicates++; return; }
          lastSeq = row._seq;
          data.push(row);
          stats.received++;
          if (data.length > limit) { data.shift(); stats.trimmed++; }
          dirty = true;
        });
        if (dirty && timer === null) timer = schedule(flush, delay);
      },
      flush: flush,
      clear: function () {
        if (timer !== null) cancel(timer);
        timer = null;
        dirty = false;
        data = [];
        // Retain the high-water mark: a reconnect may replay pre-switch rows.
      },
      snapshot: function () { return data.slice(); },
      stats: function () { return Object.assign({}, stats); },
    };
  }

  // Preserve actual host times and break across target/backend/PID changes or gaps.
  function sampleCpuSeries(points, field) {
    var result = [], previous = null;
    (points || []).forEach(function (point) {
      if (typeof point.t_ms !== 'number' || !isFinite(point.t_ms)) { previous = null; result.push([null, null]); return; }
      if (previous && (point.target_generation !== previous.target_generation || point.backend !== previous.backend ||
          point.pid !== previous.pid || point.t_ms <= previous.t_ms || point.t_ms - previous.t_ms > 5000)) {
        result.push([point.t_ms / 1000, null]);
      }
      var value = typeof point[field] === 'number' && isFinite(point[field]) ? point[field] : null;
      result.push([point.t_ms / 1000, value]);
      previous = point;
    });
    return result;
  }

  function createMetricCard(parent, spec) {
    function append(tag, cls, container) {
      var el=document.createElement(tag);
      if(cls)el.className=cls;
      container.appendChild(el);
      return el;
    }
    var card=append('section',spec.cardClass || 'chart-card',parent);
    if(spec.id)card.id=spec.id;
    var header=append('div','chart-head',card);
    var titleGroup=spec.networkTotals ? append('div','network-heading',header) : header;
    var heading=append('h2','',titleGroup);
    heading.textContent=spec.title;
    if(spec.help){
      var help=append('span','h2-q',heading);
      help.textContent='?';help.title=spec.help;
    }
    var totals=null;
    if (spec.networkTotals) {
      totals=append('div','network-totals',titleGroup);
      if (spec.statId==='stat-net') totals.id='net-totals';
      append('span','',totals); append('span','',totals);
    }
    var value=append('div','stat-line',header);
    if(spec.statId)value.id=spec.statId;
    var plot=append('div','chart',card);plot.id=spec.plotId;
    return {card:card,heading:heading,value:value,plot:plot,totals:totals};
  }

  window.PerfCharts = {
    gaugeWindowReader:gaugeWindowReader,heldLabel:heldLabel,
    getAxisScale: getAxisScale,
    setAxisScale: setAxisScale,
    forgetAxisScales: forgetAxisScales,
    updateNetworkTotals: updateNetworkTotals,
    networkSelectionLine: networkSelectionLine,
    rangeStatsLine: rangeStatsLine,
    memoryRangeLines: memoryRangeLines,
    formatFps: formatFps,
    isFpsUnit: isFpsUnit,
    clearChartRange: clearChartRange,
    createMetricCard:createMetricCard,
    sampleCpuSeries: sampleCpuSeries,
    recentLivePoints: recentLivePoints,
    createLiveBuffer: createLiveBuffer,
    makeChart: makeChart,
    metricOption: metricOption,
    renderFrameChart: renderFrameChart,
    setFramePin: setFramePin,
    framePinGroup: framePinGroup,
    nearestFramePoint: nearestFramePoint,
    metricSignature: metricSignature,
    isProcessDiskRate: diskRate,
    renderMetric: renderMetric,
    metricStatsText: statText,
    frameTails: frameTails, frameTailHint: frameTailHint,
    valueStats: valueStats,
    renderSummaryCards: renderSummaryCards,
    orderedReportItems: orderedReportItems,
    androidReportItems: androidReportItems,
    summaryCardHtml: summaryCardHtml,
    eventDelta: eventDelta,
    pinSnapshotHtml: pinSnapshotHtml,
    pinItem: pinItem,
    resizeChart: resizeChart,
    revealHistoryLabels: revealHistoryLabels,
    pinClickTarget: pinClickTarget,
    createSliderElements: createSliderElements, bindTimeKeys:bindTimeKeys, paintTimeWave:paintTimeWave,
    moveTimeRange: moveTimeRange,
    centerTimeRange: centerTimeRange,
    paintTimeRange: paintTimeRange,
    initSortable: initSortable,
    enableLink: enableLink,
    linkPlatformPointer: linkPlatformPointer,
    enableClickPin: enableClickPin,
    clearPin: _pinUnlockAll,
    refreshPinPosition: _refreshPinAfterZoom,
    placeHistoryLine: placeHistoryLine,
    plotLocalX: plotLocalX,
    createTimeSliders: createTimeSliders,
    clearTimeSliders: clearTimeSliders,
    renderEvents: renderEvents,
    renderAnnotations: renderAnnotations,
    renderAnnotationList: renderAnnotationList,
    renderLabelTimeline: renderLabelTimeline,
    annotationMarkAreas: annotationMarkAreas,
    nearestCat: nearestCat,   // 纯函数，导出供 tests/frontend/test_nearest_cat.js 断言
    pixelToIdx: pixelToIdx,   // v66：grid-aware 像素 → 显示索引（纯函数，供回归测试）
    idxToPixel: idxToPixel,   // v66：显示索引 → grid 内像素（与 pixelToIdx 同一套数学）
    timeToCategoryIndex: timeToCategoryIndex, // v99：Label 时间 → 连续类目索引
    zoomCategoryWindow: zoomCategoryWindow,   // v99：dataZoom 百分比 → 连续类目窗口
    fpsMetric: fpsMetric,     // v76：新 schema 短窗聚合优先、旧数据字段回退（纯函数）
    metricIsFresh: metricIsFresh, // v79：重复 latest 快照不重复进入统计
    setCores: setCores,       // 注入核数（实时看板 /api/status；历史报告 meta 行）
    prepareRows: prepareRows, // 清洗 event 行 + 抽取核数/设备信息（历史报告/导出 HTML 用）
    showConnection: showConnection,
    appendDeviceInfo: appendDeviceInfo,
    deviceDisplayName: deviceDisplayName,
    deviceInfoLines: deviceInfoLines,   // 设备信息 → 结构化行数组（历史看板分行渲染）
    formatDeviceInfo: formatDeviceInfo, // 设备信息 → 一行小字（状态栏；基于 deviceInfoLines）
    setPinData: setPinData,
    setPinHook: setPinHook,   // v52（需求 B）：注册锁定/解锁快照钩子（report.html 用）
    renderAll: renderAll,
    mountHistoryCharts: mountHistoryCharts,
    updateStats: updateStats,
    computeStats: computeStats,
    androidJankDurations: androidJankDurations,
    androidFrameWindows: androidFrameWindows,
    renderSummary: renderSummary,
    // v61：数据完整度（缺数率/原因/区间）+ 图上缺数灰带
    computeCompleteness: computeCompleteness,
    renderCompleteness: renderCompleteness,
    markCompleteness: markCompleteness,
    completenessGrade: completenessGrade,
    _reasonText: _reasonText,   // 纯函数，供错误码文案回归测试
    fpsQualityNote: fpsQualityNote, // FPS 低置信/钳制注记（纯函数）
    tooltipPoint: tooltipPoint,
    axisTooltipHtml: axisTooltipHtml, // 跨图联动时按 dataIndex 重建完整序列 tooltip
    _statText: statText,
  };
})();
