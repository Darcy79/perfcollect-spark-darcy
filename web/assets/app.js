/**
 * app.js — 自研 PerfCollect Web 看板共享逻辑
 * 提供 window.PerfCharts：图表创建 / 渲染 / 统计 / 无数据自动隐藏
 * V0.2：新增帧时间 / 网络 / 电池温度图表
 */
(function () {
  'use strict';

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
          if (inst) inst.resize();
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
  function bindChartRange(chart) {
    var dom = chart.getDom(), suppressClick = false;
    function down(e) {
      suppressClick = false;
      if (e.button !== 0 || !e.isPrimary || chart.isDisposed() || !chart.__rangeSource) return;
      var rect = dom.getBoundingClientRect();
      var x = e.clientX - rect.left, y = e.clientY - rect.top;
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
        end = Math.max(grid.x, Math.min(grid.x + grid.width, ev.clientX - dom.getBoundingClientRect().left));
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
          row.textContent = line;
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
    try { echarts.connect(group); } catch (e) {}
  }

  // ---------------- 点击锁定贯穿线（2026-08-14 优化项④，v18 DOM 覆盖层方案） ----------------
  // 悬停看贯穿（跟随）；点击任意位置 → 像素坐标换算最近类目下标 → 在每张图上放一条
  // 绝对定位的 DOM 竖线（.pin-line）。DOM 线不依赖 ECharts markLine/tooltip 渲染，
  // 必然可见、不会被刷新/鼠标移动覆盖，双击解锁。
  // v18 修复：markLine 可能被 ECharts 内部渲染干扰、convertFromPixel 需兜底——
  // 线用 DOM 元素画（独立于 ECharts），坐标换算失败时按像素比例兜底。
  var _pinCharts = [];
  var _pinIdx = null;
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

    _pinCharts.forEach(function (chart) {
      if (!chart) return;
      var dom = chart.getDom();
      if (!dom || dom.__pinBound) return;
      dom.__pinBound = true;

      if (getComputedStyle(dom).position === 'static') dom.style.position = 'relative';

      // v43：事件链路不变（DOM click/dblclick，与 v42 及更早版本一致，
      // 保留"点空白也能锁定"等既有行为），仅把 legend 判定从"包围盒坐标变换"
      // 换成几何包围盒公式修正版 _hitLegendBox（v41/v42 均因坐标换算错误而失效）。
      dom.addEventListener('click', function (e) {
        var x = e.clientX, y = e.clientY;
        var r = dom.getBoundingClientRect();
        var localX = x - r.left;      // 容器内像素（所见即所点，与包围盒同一坐标系）
        var localY = y - r.top;
        if (_hitLegendBox(chart, localX, localY)) {
          console.log('[PerfCollect] 点击 legend → 跳过贯穿线锁定');
          return;
        }
        var idx = _pinIndexAtLocal(chart, dom, localX, localY);
        console.log('[PerfCollect] 点击 x=' + Math.round(x) + ' y=' + Math.round(y) +
                    ' → idx=' + idx + ' localX=' + Math.round(localX));
        if (idx === null || idx < 0) return;
        if (pinClickTarget(_pinIdx, idx) === null) { console.log('[PerfCollect] 再点同点 → 解锁'); _pinUnlockAll(); }
        else { console.log('[PerfCollect] 锁定 index=' + idx); _pinLockAll(idx); }
      });
      dom.addEventListener('dblclick', function () { console.log('[PerfCollect] 双击 → 解锁'); _pinUnlockAll(); });
    });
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

  function _pinLockAll(idx) {
    _pinIdx = idx;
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
    _pinNotify(_buildPinSnapshot(_pinRows[_pinFullIdx(idx)]));   // v52（需求 B）：锁定 → 通知快照条显示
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
    'chart-fps':       function (r) { var f = r.fps || {}; return _pinSortParts([
      [f.fps, 'FPS ' + formatFps(f.fps)],
      [fpsMetric(r, 'jank_rate') != null ? fpsMetric(r, 'jank_rate') * 100 : null,
       fpsMetric(r, 'jank_rate') != null ? 'Jank ' + (fpsMetric(r, 'jank_rate') * 100).toFixed(1) + '%' : null],
    ]); },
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
      [n.rx_kbps, '↓' + n.rx_kbps],
      [n.tx_kbps, '↑' + n.tx_kbps],
    ], ' KB/s'); },
    'chart-temp':      function (r) { var t = r.therm || {}; return _pinSortParts([
      [t.temp_c, t.temp_c + '°C'],
      [t.voltage_v, t.voltage_v + 'V'],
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
  function _buildPinSnapshot(row) {
    if (!row) return null;
    var f = row.fps || {}, c = row.cpu || {}, m = row.mem || {}, n = row.net || {}, th = row.therm || {};
    // 每项 [数值, 文本]；数值仅用于组内排序（与 _pinSortParts 同口径），null 项过滤
    function push(arr, v, text) { if (v != null && isFinite(v)) arr.push([v, text]); }
    function group(name, arr) {
      arr.sort(function (a, b) { return b[0] - a[0]; });
      return arr.length ? { name: name, text: arr.map(function (it) { return it[1]; }).join(' · ') } : null;
    }
    var fpsG = [], ftG = [], cpuG = [], memG = [], netG = [], tempG = [];
    push(fpsG, f.fps, 'FPS ' + formatFps(f.fps));
    var jankRate = fpsMetric(row, 'jank_rate');
    var frameP95 = fpsMetric(row, 'frame_p95_ms');
    var frameMax = fpsMetric(row, 'frame_max_ms');
    if (jankRate != null) push(fpsG, jankRate * 100, 'Jank ' + (jankRate * 100).toFixed(1) + '%');
    push(ftG, f.frame_p50_ms, 'P50 ' + f.frame_p50_ms + 'ms');
    push(ftG, frameP95, 'P95 ' + frameP95 + 'ms');
    push(ftG, frameMax, 'Max ' + frameMax + 'ms');
    push(cpuG, c.cpu_total_pct, 'CPU总 ' + c.cpu_total_pct + '%');
    push(cpuG, c.cpu_proc_pct, 'CPU进程 ' + c.cpu_proc_pct + '%');
    if (_cores && c.cpu_proc_pct != null) push(cpuG, c.cpu_proc_pct / _cores, '占整机 ' + (c.cpu_proc_pct / _cores).toFixed(1) + '%');
    if (m.pss_kb != null) push(memG, m.pss_kb / 1024, 'PSS ' + (m.pss_kb / 1024).toFixed(1) + 'MB');
    if (m.vmrss_kb != null) push(memG, m.vmrss_kb / 1024, 'RSS ' + (m.vmrss_kb / 1024).toFixed(1) + 'MB');
    push(netG, n.rx_kbps, '↓' + n.rx_kbps + 'KB/s');
    push(netG, n.tx_kbps, '↑' + n.tx_kbps + 'KB/s');
    push(tempG, th.temp_c, th.temp_c + '°C');
    push(tempG, th.voltage_v, th.voltage_v + 'V');

    var groups = [group('FPS', fpsG), group('帧时间', ftG), group('CPU', cpuG),
                  group('内存', memG), group('网络', netG), group('温度', tempG)]
                 .filter(Boolean);
    if (!groups.length) return null;
    var t = row.t_ms != null ? (row.t_ms / 1000).toFixed(1) + 's' : '';
    return { t: t, t_ms: row.t_ms, groups: groups,
             text: groups.map(function (g) { return g.text; }).join(' · ') };
  }
  function _pinShowData(idx, localX) {
    // 历史页在顶部统一展示锁定快照；实时页继续使用原图内数据提示。
    if (document.getElementById('pin-snapshot')) return;
    var row = _pinRows[_pinFullIdx(idx)];   // v58：显示索引 → 全量行
    if (!row) return;
    _pinCharts.forEach(function (c) {
      if (!c) return;
      var dom = c.getDom();
      var fn = _PIN_FIELDS[dom.id];
      var t = row.t_ms != null ? (row.t_ms / 1000).toFixed(1) + 's' : '';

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
            pd.textContent = '📌 t=' + t + ' ' + fn(row);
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
      tip.textContent = 't=' + t + '\n' + fn(row);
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
        var px = chart.convertToPixel({ xAxisIndex: 0 }, idx);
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

  function _pinPlaceLine(chart, line, idx) {
    var x = null;
    try {
      var px = chart.convertToPixel({ xAxisIndex: 0 }, idx);
      if (typeof px === 'number' && isFinite(px)) x = px;
    } catch (e) {}
    if (x === null) {
      var n = _catTimes.length || 1;   // v58：用缓存类目数，避免 getOption
      var dom = chart.getDom();
      var w = dom.clientWidth || dom.getBoundingClientRect().width;
      x = Math.round(idxToPixel(idx, w, n, GRID_PAD.left, GRID_PAD.right));
    }
    line.style.left = (x | 0) + 'px';
  }

  function _pinUnlockAll() {
    clearChartRange();
    _pinIdx = null;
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
    _renderAllSliders();
  }

  function _buildSlider(chart) {
    var el = createSliderElements().root;
    el._chart = chart;
    _bindSlider(el);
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
    // 画迷你波形
    _drawWave(el);
  }

  function _drawWave(el) {
    try {
      var chart = el._chart;
      var opt = chart.getOption();
      var data = (opt.series && opt.series[0] && opt.series[0].data) || [];
      var canvas = el.querySelector('.pd-wave');
      if (!canvas) return;
      var w = canvas.clientWidth || el.clientWidth || 0;
      var h = canvas.clientHeight || el.clientHeight || 0;
      if (!w || !h || !data.length) return;
      var dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
      var ctx = canvas.getContext('2d');
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, w, h);
      // 数据归一化画线（跳过空值）
      var vals = [];
      for (var i = 0; i < data.length; i++) {
        var v = data[i];
        if (typeof v === 'number' && isFinite(v)) vals.push(v);
      }
      if (!vals.length) return;
      // 循环归约取极值（长报告 vals 可达数十万点，apply 展开会抛 RangeError）
      var lo = vals[0], hi = vals[0];
      for (var k = 1; k < vals.length; k++) {
        if (vals[k] < lo) lo = vals[k];
        if (vals[k] > hi) hi = vals[k];
      }
      var span = hi - lo || 1;
      ctx.beginPath();
      var first = true;
      for (var j = 0; j < data.length; j++) {
        var vv = data[j];
        if (typeof vv !== 'number' || !isFinite(vv)) { first = true; continue; }
        var x = w * (j / (data.length - 1));
        var y = h - 2 - (vv - lo) / span * (h - 4);
        if (first) { ctx.moveTo(x, y); first = false; }
        else ctx.lineTo(x, y);
      }
      ctx.strokeStyle = 'rgba(79,195,247,0.55)';
      ctx.lineWidth = 1;
      ctx.stroke();
    } catch (e) {}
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
      paintTimeRange(_dz.start,_dz.end,{selection:sel,left:hl,right:hr});
    });
  }

  function _applyZoom() {
    // v58：缩放窗口时长（秒）——供 axisLabel formatter 判断刻度精度，替代 getOption().dataZoom
    _zoomWindowSec = (_dz.end - _dz.start) / 100 * _totalDurSec;
    _dz.charts.forEach(function (c) {
      try {
        // animation:false → 缩放无过渡动画，拖动即时生效不滞后（v29）
        c.dispatchAction({ type: 'dataZoom', dataZoomIndex: 0,
                           start: _dz.start, end: _dz.end, animation: false });
      } catch (e) {}
    });
    _refreshPinAfterZoom();   // v58（任务1）：缩放/平移后重算锁定蓝线位置，所见=所报
    if (_zoomLabelTimeline) {
      renderLabelTimeline(_zoomLabelTimeline.elId, _zoomLabelTimeline.rows,
                          _zoomLabelTimeline.annotations, _zoomLabelTimeline.options);
    }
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
      var line = dom.querySelector('.pin-line');
      if (line) {
        if (visible) { _pinPlaceLine(c, line, _pinIdx); line.style.display = ''; }
        else line.style.left = '-9999px';   // 窗口外 → 隐藏蓝线
      }
      var tip = dom.querySelector('.pin-tip');
      if (tip) {
        if (visible) { tip.style.display = 'block'; _pinPlaceTip(c, tip, _pinIdx, null); }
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

  function metricIsFresh(row, key) {
    var meta = row && row.metric_meta && row.metric_meta[key];
    return !(meta && meta.is_reused === true);
  }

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
      if (device.connection.network_note) lines.push({ label: '网络口径', value: device.connection.network_note });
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
    else if(Object.prototype.hasOwnProperty.call(device,'ram_total_bytes'))lines.push({label:'运行内存',value:'标称容量未确认'});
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
  var reportMetricOrder = [
    /^fps\.coreprofile_system_graphics$/, /^fps\.object_/, /^fps$/, /^fps\./,
    /^jank$/, /^big_jank$/, /^jank_rate$/, /^stutter(?:\.|$)/,
    /^frame_p95_ms$/, /^low1$/, /^low5$/,
    /^cpu[._]/, /^(mem_|memory\.)/, /^(therm_|temperature\.)/
  ];
  function orderedReportItems(items) {
    function rank(key) {
      if (key.startsWith('jank.')) key = key.endsWith('_big') ? 'big_jank' : 'jank';
      var i = reportMetricOrder.findIndex(pattern => pattern.test(key));
      return i < 0 ? reportMetricOrder.length : i;
    }
    function fieldOrder(item) {
      var fields = /^(mem_|memory\.)/.test(item.key) ? ['max','mean','min'] : ['weighted_mean','mean','min','max','sum'];
      return fields.indexOf(item.field);
    }
    return items.filter(item => Number.isFinite(item.numericValue)).sort(function(a,b) {
      return rank(a.key) - rank(b.key) || (a.key < b.key ? -1 : a.key > b.key ? 1 : 0) || fieldOrder(a) - fieldOrder(b);
    });
  }

  function summaryCardHtml(item) {
    return '<div class="item'+(item.hero?' kpi':'')+'"'+(item.key?' data-metric="'+_tooltipEscape(item.key)+'"':'')+'><div class="k">'+
      _tooltipEscape(item.label)+'</div><div class="v '+_tooltipEscape(item.grade||'')+'">'+
      _tooltipEscape(item.value)+(item.unit?'<small> '+_tooltipEscape(item.unit)+'</small>':'')+'</div>'+
      (item.note?'<div class="metric-note">'+_tooltipEscape(item.note)+'</div>':'')+'</div>';
  }

  function eventDelta(previous, next) {
    return typeof previous==='number' && typeof next==='number' && next>previous ? next-previous : 0;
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
    el._metricEvents=old;el.innerHTML=items.map(summaryCardHtml).join('');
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
    // A skipped missing value must still break a long report's displayed line.
    // Statistics continue to use the complete input, independent of display thinning.
    if (idxArr) {
      var previous = -1;
      return idxArr.map(function (i) {
        var value = getter(rows[i]);
        for (var j = previous + 1; j < i; j++) {
          if (getter(rows[j]) == null) { value = null; break; }
        }
        previous = i;
        return value;
      });
    }
    return rows.map(getter);
  }

  // v58（性能）：等距抽稀——长报告（>max 点）取 max 个显示索引，含首尾点。
  // 曲线渲染另有 sampling:'lttb'，这里只为减小 setOption 的类目/系列数据体积。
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
    fps: '#4fc3f7', jank: '#ff8a65',
    p50: '#80deea', p95: '#ffab40', max: '#ef5350',
    cpu_total: '#81c784', cpu_proc: '#ffd54f', cpu_proc_of_total: '#b39ddb',
    pss: '#ba68c8', rss: '#ffca28',
    rx: '#4dd0e1', tx: '#f06292',
    temp: '#ff7043', power: '#aed581',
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

  function axisTooltipHtml(seriesList, params) {
    var ps = Array.isArray(params) ? params : (params ? [params] : []);
    if (!ps.length) return '';
    var first = ps[0] || {};
    var idx = Number(first.dataIndex);
    if (!isFinite(idx) || idx < 0) return '';
    idx = Math.floor(idx);
    var axisLabel = first.axisValueLabel != null ? first.axisValueLabel : first.axisValue;
    var items = [];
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
        var lo = 0, hi = s.data.length;
        while (lo < hi) {
          var mid = (lo + hi) >>> 1;
          var candidate = s.data[mid];
          candidate = candidate && candidate.value != null ? candidate.value : candidate;
          if (candidate[0] <= x) lo = mid + 1; else hi = mid;
        }
        var point = lo ? s.data[lo - 1] : null;
        point = point && point.value != null ? point.value : point;
        value = point && point[0] === x ? point[1] : null;
      }
      if (typeof value !== 'number' || !isFinite(value)) {
        if (s.missingLabel) items.push({name:s.name||'',value:null,color:s.color||'#aaa',missingLabel:s.missingLabel});
        return;
      }
      items.push({ name: s.name || '', value: value, valueFormatter:s.valueFormatter, color: s.color || (s.lineStyle && s.lineStyle.color) || '#aaa' });
    });
    items.sort(function (a, b) { return b.value - a.value; });
    var html = '<div>' + _tooltipEscape(axisLabel) + '</div>';
    items.forEach(function (item) {
      html += '<div style="display:flex;align-items:center;gap:7px;min-width:150px">' +
        '<span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:' +
        _tooltipEscape(item.color) + '"></span><span style="flex:1">' +
        _tooltipEscape(item.name) + '</span><b>' + (item.value===null?_tooltipEscape(item.missingLabel):_tooltipEscape(item.valueFormatter?item.valueFormatter(item.value):item.value.toFixed(2))) + '</b></div>';
    });
    return html;
  }

  // All platform adapters supply axes and already-normalized series. Styling,
  // missing-value behaviour, legends and tooltips belong to this renderer.
  // Unit conversion and statistical sample selection stay in the adapters.
  function diskRate(key) {
    return key==='io.process_disk_read_bytes_per_second'||key==='io.process_disk_write_bytes_per_second';
  }
  function metricSignature(m,key) {
    var w=m.window;
    if(w&&typeof w==='object'&&!Array.isArray(w)){
      // Disk rates carry the measured duration and clock evidence of each window.
      var measuredDuration=diskRate(key)&&m.unit==='bytes/s';
      var normalized={};Object.keys(w).sort().forEach(function(k){
        if(k!=='reason'&&!(measuredDuration&&['value','clock_domain','clock_validation','counter_source'].includes(k)))normalized[k]=w[k];
      });w=normalized;
    }
    return JSON.stringify([m.unit,m.scope,m.source,m.source_version,w,m.semantic_status,m.statistic,m.scale]);
  }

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

  function metricOption(spec) {
    var opt = baseOption(spec.zoom);
    if (spec.xAxis) opt.xAxis = spec.xAxis;
    if (spec.yAxis) opt.yAxis = spec.yAxis;
    opt.xAxis = metricAxisStyle(opt.xAxis);
    opt.yAxis = metricAxisStyle(opt.yAxis);
    // ECharts loses its value extent when every legend entry is deselected.
    // Keep an empty grid readable without adding dummy observations.
    if (spec.yAxis && !Array.isArray(spec.yAxis) && spec.yAxis.min === 0 && spec.yAxis.max == null) {
      var fallbackMax = 1;
      (spec.series || []).forEach(function (series) {
        (series.data || []).forEach(function (row) {
          var value = Array.isArray(row) ? row[1] : row;
          if (typeof value === 'number' && isFinite(value)) fallbackMax = Math.max(fallbackMax, value);
        });
      });
      opt.yAxis = Object.assign({}, opt.yAxis, {max: function (extent) {
        return isFinite(extent.max) ? null : fallbackMax;
      }});
    }
    var networkAxes = ['下行','上行'].map(function(direction) {
      return (spec.series||[]).find(function(line){return line.rateDirection===direction;});
    });
    if (networkAxes.every(Boolean)) {

      opt.legend=Object.assign({},opt.legend,{right:106});
      opt.yAxis=networkAxes.map(function(line,index) {
        return metricAxisStyle({type:'value',position:index?'right':'left',min:0,
          name:line.rateDirection+' KB/s',nameLocation:'end',nameGap:10,
          nameTextStyle:{color:line.color,fontSize:10},axisLabel:{color:line.color,fontSize:10},
          splitLine:{show:index===0}});
      });
    }
    opt.series = (spec.series || []).map(function (s) {
      var color = s.color || (s.lineStyle && s.lineStyle.color);
      return Object.assign({}, baseLine, s, {
        yAxisIndex: networkAxes.every(Boolean) ? networkAxes.indexOf(s) : (s.yAxisIndex||0),
        color: color,
        lineStyle: Object.assign({}, baseLine.lineStyle, s.lineStyle, {color: color}),
        connectNulls: false,
        emphasis: {disabled: true}
      });
    });
    opt.tooltip.formatter = function (params) { return axisTooltipHtml(opt.series, params); };
    return opt;
  }

  function glowSegments(seriesModel) {
    // ECharts' line renderer uses this packed, zoom-filtered pixel layout.
    var pixels = seriesModel.getData().getLayout('points') || [];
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
      if (!series || !series.color) return;
      paintGlowSegments(ctx, glowSegments(seriesModel), rect.y + rect.height, series.color);
    });
    ctx.restore();
    var output = canvas.getContext('2d');
    output.setTransform(1, 0, 0, 1, 0, 0); output.filter = 'none';
    output.clearRect(0, 0, pixelWidth, pixelHeight);
    output.filter = 'blur(' + (2 * dpr) + 'px)';
    output.drawImage(buffer, 0, 0); output.filter = 'none';
  }

  var glowHookRegistered = false;
  function bindMetricGlow(chart) {
    if (!glowHookRegistered) {
      // Layout is final here, but zrender has not painted the line yet.
      echarts.registerPostUpdate(function(model,api) {
        var instance=echarts.getInstanceByDom(api.getDom());
        if (instance && instance.__perfGlowSpec) paintMetricGlow(instance);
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

  function renderMetric(chart, spec, updateOptions) {
    var opt = metricOption(spec);
    if (chart && typeof chart.getZr === 'function' && typeof chart.on === 'function') {
      bindMetricGlow(chart);
      chart.__perfGlowSpec = {series: opt.series};
      chart.__perfGlowRevision++;
    }
    chart.setOption(opt, updateOptions);
    if ((chart.group === 'live' || spec.live === true) && typeof chart.getModel === 'function' &&
        !window.matchMedia('(prefers-reduced-motion: reduce)').matches) animateExpandedAxes(chart);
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
  function renderFps(chart, rows, zoom, idxArr, xAxis) {
    var fps = series(rows, function (r) { return r.fps ? r.fps.fps : null; }, idxArr);
    var jank = series(rows, function (r) {
      var v = fpsMetric(r, 'jank_rate');
      return v != null ? v * 100 : null;
    }, idxArr);
    var windowed = hasFpsWindowSummary(rows);
    // FPS y 轴上限 = 实际数据最高帧率向上取 20 的倍数（不设 120 地板）：
    // 设备能跑多少就显示多少——60Hz 划到 60，120Hz 划到 120，144Hz 划到 160，更高同理
    var top = max(fps) || 60;
    var maxFps = Math.max(30, Math.ceil(top / 20) * 20);
    var step = Math.round(maxFps / 4 / 5) * 5 || 10;
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis,
      series: [
        { name: 'FPS', data: fps, valueFormatter: formatFps, yAxisIndex: 0, color: COLORS.fps, lineStyle: { width: 1.6, color: COLORS.fps } },
        { name: windowed ? 'Jank%(短窗合并)' : 'Jank%', data: jank, yAxisIndex: 1, color: COLORS.jank, lineStyle: { width: 1.2, color: COLORS.jank } },
      ],
      yAxis: [
        { type: 'value', min: 0, max: maxFps, interval: step, axisLabel: { fontSize: 10 } },
        { type: 'value', name: 'Jank%', nameLocation: 'middle', nameGap: 36,
          min: 0, max: 100, axisLabel: { fontSize: 10 }, splitLine: { show: false } },
      ],
    }, {replaceMerge:['series']});
  }

  function renderFrameTime(chart, rows, zoom, idxArr, xAxis) {
    var p50 = series(rows, function (r) { return r.fps ? r.fps.frame_p50_ms : null; }, idxArr);
    var p95 = series(rows, function (r) { return fpsMetric(r, 'frame_p95_ms'); }, idxArr);
    var mx = series(rows, function (r) { return fpsMetric(r, 'frame_max_ms'); }, idxArr);
    var windowed = hasFpsWindowSummary(rows);
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis,
      yAxis: { type: 'value', name: 'ms', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: [
        { name: 'P50', data: p50, color: COLORS.p50, lineStyle: { width: 1.4, color: COLORS.p50 } },
        { name: windowed ? 'P95(短窗峰值)' : 'P95', data: p95, color: COLORS.p95, lineStyle: { width: 1.6, color: COLORS.p95 } },
        { name: windowed ? 'Max(短窗峰值)' : 'Max', data: mx, color: COLORS.max, lineStyle: { width: 1.2, color: COLORS.max } },
      ],
    });
  }

  function renderCpu(chart, rows, zoom, idxArr, xAxis) {
    var total = series(rows, function (r) { return r.cpu ? r.cpu.cpu_total_pct : null; }, idxArr);
    var proc = series(rows, function (r) { return r.cpu ? r.cpu.cpu_proc_pct : null; }, idxArr);
    // v41：进程占整机% = cpu_proc_pct ÷ 核数。核数从 /api/status（实时）或 jsonl
    // meta 行（历史）取得；未知时不渲染该曲线（setCores 未注入 / meta 缺失）。
    var procOfTotal = _cores
      ? series(rows, function (r) {
          var p = r.cpu ? r.cpu.cpu_proc_pct : null;
          return (typeof p === 'number' && isFinite(p)) ? Math.round(p / _cores * 100) / 100 : null;
        }, idxArr)
      : null;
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
      zoom: zoom, xAxis: xAxis,
      yAxis: { type: 'value', name: '%', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: seriesList,
    });
  }

  function renderMem(chart, rows, zoom, idxArr, xAxis) {
    var pss = series(rows, function (r) {
      return r.mem && r.mem.pss_kb != null ? Math.round(r.mem.pss_kb / 1024 * 10) / 10 : null;
    }, idxArr);
    var rss = series(rows, function (r) {
      return r.mem && r.mem.vmrss_kb != null ? Math.round(r.mem.vmrss_kb / 1024 * 10) / 10 : null;
    }, idxArr);
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis,
      yAxis: { type: 'value', name: 'MB', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: [
        { name: 'PSS MB', data: pss, color: COLORS.pss, lineStyle: { width: 1.6, color: COLORS.pss } },
        { name: 'RSS MB', data: rss, color: COLORS.rss, lineStyle: { width: 2.2, color: COLORS.rss } },
      ],
    });
  }

  function renderNet(chart, rows, zoom, idxArr, xAxis) {
    var rx = series(rows, function (r) { return r.net ? r.net.rx_kbps : null; }, idxArr);
    var tx = series(rows, function (r) { return r.net ? r.net.tx_kbps : null; }, idxArr);
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis,
      yAxis: { type: 'value', name: 'KB/s', nameLocation: 'middle', nameGap: 36,
               min: 0, axisLabel: { fontSize: 10 } },
      series: [
        { name: '下行↓', rateDirection:'下行', data: rx, color: COLORS.rx, lineStyle: { width: 1.6, color: COLORS.rx } },
        { name: '上行↑', rateDirection:'上行', data: tx, color: COLORS.tx, lineStyle: { width: 1.6, color: COLORS.tx } },
      ],
    });
  }

  function renderTemp(chart, rows, zoom, idxArr, xAxis) {
    var temp = series(rows, function (r) { return r.therm ? r.therm.temp_c : null; }, idxArr);
    var power = series(rows, function (r) { return r.therm ? r.therm.power_w : null; }, idxArr);
    // v48（UI优化 2.3）：温度下界按数据自适应——原固定 25 在冬天/散热好的机型上
    // 会把曲线截断贴底；取数据最小值-2，无数据回退 25
    var tMin = min(temp);
    var tempAxisMin = (tMin != null) ? Math.floor(tMin - 2) : 25;
    renderMetric(chart, {
      zoom: zoom, xAxis: xAxis,
      yAxis: [
        { type: 'value', name: '°C', nameLocation: 'middle', nameGap: 36,
          min: tempAxisMin, axisLabel: { fontSize: 10 } },
        { type: 'value', name: 'W', nameLocation: 'middle', nameGap: 36,
          min: 0, axisLabel: { fontSize: 10 }, splitLine: { show: false } },
      ],
      series: [
        { name: '温度°C', data: temp, yAxisIndex: 0, color: COLORS.temp, lineStyle: { width: 1.6, color: COLORS.temp } },
        { name: '功率W', data: power, yAxisIndex: 1, color: COLORS.power, lineStyle: { width: 1.2, color: COLORS.power } },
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
      return rangeStatsLine(label,values,unit);
    }
    if (key==='fps') {
      var result=[line('FPS','fps','fps','fps')];
      var frames=0, janks=0;
      rows.forEach(function(r) {
        var w=r.fps_window_summary;
        if (w && Number.isFinite(w.jank_count) && w.jank_total>0) { janks+=w.jank_count; frames+=w.jank_total; }
      });
      result.push(frames?'Jank　合计 '+janks+' 次　'+(100*janks/frames).toFixed(2)+'%':
        line('Jank','fps','jank_rate','%',0.01));
      return result;
    }
    var fields={
      frametime:[['P50','fps','frame_p50_ms','ms'],['P95','fps','frame_p95_ms','ms'],['Max','fps','frame_max_ms','ms']],
      cpu:[['进程','cpu','cpu_proc_pct','%'],['整机','cpu','cpu_total_pct','%']],
      mem:[['PSS','mem','pss_kb','MB',1024],['RSS','mem','vmrss_kb','MB',1024]],
      net:[['下行','net','rx_kbps','KB/s'],['上行','net','tx_kbps','KB/s']],
      temp:[['温度','therm','temp_c','°C'],['功率','therm','power_w','W']]
    };
    if (key==='cpu' && _cores) fields.cpu.push(['进程占整机','cpu','cpu_proc_pct','%',_cores]);
    return fields[key].map(function(f){return line.apply(null,f);});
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
    var fpsVisible = hasData(rows, function (r) { return r.fps ? r.fps.fps : null; });
    var frameVisible = hasData(rows, function (r) { return r.fps ? r.fps.frame_p95_ms : null; });
    var cpuVisible = hasData(rows, function (r) { return r.cpu ? r.cpu.cpu_total_pct : null; });
    var memVisible = hasData(rows, function (r) { return r.mem ? r.mem.pss_kb : null; });
    var netVisible = hasData(rows, function (r) {
      if (!r.net) return null;
      return r.net.rx_kbps != null ? r.net.rx_kbps : r.net.tx_kbps;
    });
    var tempVisible = hasData(rows, function (r) { return r.therm ? r.therm.temp_c : null; });

    setCardVisible('chart-fps', fpsVisible);
    setCardVisible('chart-frametime', frameVisible);
    setCardVisible('chart-cpu', cpuVisible);
    setCardVisible('chart-mem', memVisible);
    setCardVisible('chart-net', netVisible);
    setCardVisible('chart-temp', tempVisible);

    var xAxis = androidTimeAxis(rows, idxArr);
    if (fpsVisible && charts.fps) renderFps(charts.fps, rows, zoom, idxArr, xAxis);
    if (frameVisible && charts.frametime) renderFrameTime(charts.frametime, rows, zoom, idxArr, xAxis);
    if (cpuVisible && charts.cpu) renderCpu(charts.cpu, rows, zoom, idxArr, xAxis);
    if (memVisible && charts.mem) renderMem(charts.mem, rows, zoom, idxArr, xAxis);
    if (netVisible && charts.net) renderNet(charts.net, rows, zoom, idxArr, xAxis);
    if (tempVisible && charts.temp) renderTemp(charts.temp, rows, zoom, idxArr, xAxis);

    // 只操作当前可见图表。ECharts 在 display:none 的 0×0 容器上重建类目轴时
    // 可能拿不到 coordinateSystem 并抛错，进而中断后续统计/汇总/完整度渲染。
    var visibleChartIds = [];
    if (fpsVisible) visibleChartIds.push('fps');
    if (frameVisible) visibleChartIds.push('frametime');
    if (cpuVisible) visibleChartIds.push('cpu');
    if (memVisible) visibleChartIds.push('mem');
    if (netVisible) visibleChartIds.push('net');
    if (tempVisible) visibleChartIds.push('temp');


    // 关键：仅在尺寸变化时 resize，按当前容器实际宽度铺满（容器从隐藏转显示 / 窗口变化时
    // 若不 resize，echarts 会沿用旧宽度导致曲线只占左半边、右侧空白）
    visibleChartIds.forEach(function (k) {
      var c = charts[k];
      if (!c) return;
      c.__rangeSource = {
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
          return androidRangeLines(k,rows.filter(function(r){var t=r.t_ms/1000;return t>=a && t<=b;}));
        }
      };
      var el = c.getDom && c.getDom();
      if (!el || c.getWidth() !== el.clientWidth || c.getHeight() !== el.clientHeight) c.resize();
    });
  }

  // ---------------- 统计栏 ----------------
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
    put('stat-temp', '温度 ' + statText(freshSeries(rows, 'therm', function (r) { return r.therm ? r.therm.temp_c : null; }), '°C', 1));
  }

  // ---------------- 统计汇总 ----------------
  function androidJankDurations(rows) {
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

  function renderSummary(elId, stats) {
    var el = document.getElementById(elId);
    if (!el || !stats) return;
    el.title=frameTailHint(stats.frame_tails);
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
    // Jank：<1% 绿 / 1~5% 黄 / >5% 红
    function jankGrade(v) {
      if (v == null) return '';
      if (v < 1) return 'kpi-good';
      if (v <= 5) return 'kpi-warn';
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
    var items = orderedReportItems([
      stat('fps','mean','平均帧率',stats.fps_avg,1,'/ 满帧 ' + hz,fpsGrade(stats.fps_avg),true),
      stat('fps','min','最低帧率(除静止)',fpsMinActive,1,'FPS'),
      stat('jank','sum','Jank · 本次累计',stats.jank_count,0,'次'),
      stat('big_jank','sum','BigJank · 本次累计',stats.big_jank_count,0,'次'),
      stat('jank_rate','mean',stats.jank_frame_weighted ? '卡顿率（帧加权）' : '卡顿率（均值）',stats.jank_avg,2,'%',jankGrade(stats.jank_avg),true),
      stat('stutter','weighted_mean','Stutter · 卡顿时长占比',stats.stutter_pct,2,'%'),
      stat('frame_p95_ms','p95','帧时间 P95',stats.frame_tails.p95_ms,1,'ms',ftGrade(stats.frame_tails.p95_ms),true),
      stat('low1','low1','1% Low',stats.frame_tails.low1,1,'FPS','',true),
      stat('low5','low5','5% Low',stats.frame_tails.low5,1,'FPS','',true),
      stat('cpu_process_pct','mean','平均进程CPU',stats.cpu_avg,1,'%'),
      stat('mem_pss_kb','max','峰值内存',stats.pss_peak,1,'MB (PSS)'),
      stat('mem_pss_kb','mean','平均内存',stats.pss_avg,1,'MB (PSS)'),
      stat('therm_temp_c','mean','平均温度',stats.temp_avg,1,'°C',tempGrade(stats.temp_avg))
    ]);
    el.innerHTML = items.map(summaryCardHtml).join('');
    el.hidden = !items.length;
    // v49（需求 A）：删除"采集时长"元信息卡——时长/点数已移到报告标题行
    // （report.html selectRun 内拼入 meta-primary），汇总卡区不再显示，避免换行难看。
  }

  // ---------------- 数据完整度：缺数率 / 缺数原因 / 缺数区间（v61，2026-09-11 事故复盘） ----------------
  // 背景：run 20260911_162353 因主机 adb 通道瞬时失败，63 个采样点里 51 点取不到 FPS，
  // 而报告只呈现"曲线空白"——看不出缺了多少、为什么缺、缺在哪一段，只能人工反查设备日志。
  // 这里逐指标统计无值点（错误码分布 = 缺数原因）与连续缺数区间，报告顶部明示；
  // computeCompleteness 为纯函数，导出供 tests/test_nearest_cat.js 断言。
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
      data.push([{ xAxis: a }, { xAxis: b }]);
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
  // （见 tests/test_nearest_cat.js）。times 必须是递增的 t_ms 数组。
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

  function renderEvents(charts, rows, events) {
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
        if (idx === 0) o.label = m.label;   // 仅首图带标签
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
    var heading=append('h2','',header);
    heading.textContent=spec.title;
    if(spec.help){
      var help=append('span','h2-q',heading);
      help.textContent='?';help.title=spec.help;
    }
    var value=append('div','stat-line',header);
    if(spec.statId)value.id=spec.statId;
    var plot=append('div','chart',card);plot.id=spec.plotId;
    return {card:card,heading:heading,value:value,plot:plot};
  }

  window.PerfCharts = {
    rangeStatsLine: rangeStatsLine,
    formatFps: formatFps,
    isFpsUnit: isFpsUnit,
    clearChartRange: clearChartRange,
    createMetricCard:createMetricCard,
    sampleCpuSeries: sampleCpuSeries,
    recentLivePoints: recentLivePoints,
    createLiveBuffer: createLiveBuffer,
    makeChart: makeChart,
    metricOption: metricOption,
    metricSignature: metricSignature,
    isProcessDiskRate: diskRate,
    renderMetric: renderMetric,
    metricStatsText: statText,
    frameTails: frameTails, frameTailHint: frameTailHint,
    valueStats: valueStats,
    renderSummaryCards: renderSummaryCards,
    orderedReportItems: orderedReportItems,
    summaryCardHtml: summaryCardHtml,
    eventDelta: eventDelta,
    pinSnapshotHtml: pinSnapshotHtml,
    revealHistoryLabels: revealHistoryLabels,
    pinClickTarget: pinClickTarget,
    createSliderElements: createSliderElements,
    moveTimeRange: moveTimeRange,
    centerTimeRange: centerTimeRange,
    paintTimeRange: paintTimeRange,
    initSortable: initSortable,
    enableLink: enableLink,
    enableClickPin: enableClickPin,
    clearPin: _pinUnlockAll,
    createTimeSliders: createTimeSliders,
    clearTimeSliders: clearTimeSliders,
    renderEvents: renderEvents,
    renderAnnotations: renderAnnotations,
    renderAnnotationList: renderAnnotationList,
    renderLabelTimeline: renderLabelTimeline,
    annotationMarkAreas: annotationMarkAreas,
    nearestCat: nearestCat,   // 纯函数，导出供 tests/test_nearest_cat.js 断言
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
    updateStats: updateStats,
    computeStats: computeStats,
    androidJankDurations: androidJankDurations,
    renderSummary: renderSummary,
    // v61：数据完整度（缺数率/原因/区间）+ 图上缺数灰带
    computeCompleteness: computeCompleteness,
    renderCompleteness: renderCompleteness,
    markCompleteness: markCompleteness,
    completenessGrade: completenessGrade,
    _reasonText: _reasonText,   // 纯函数，供错误码文案回归测试
    fpsQualityNote: fpsQualityNote, // FPS 低置信/钳制注记（纯函数）
    axisTooltipHtml: axisTooltipHtml, // 跨图联动时按 dataIndex 重建完整序列 tooltip
    _statText: statText,
  };
})();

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
      if (mode!=='live') row('BigJank / Stutter','Android 总览把已判为 Jank 且严格超过 125 ms 的呈现间隔计为 BigJank，次数已包含在 Jank 中。卡顿率按间隔个数计算，Stutter 是所有 Jank 间隔的时长之和除以全部有效呈现间隔的时长之和。只有逐帧间隔与短窗计数可核对时才显示这两项。仅有 gfxinfo 计数、缺少逐帧证据或混合目标的报告会跳过。');
      row('CPU 与内存','进程 CPU 以单核满载为 100%，进程占整机容量再除以核数。整机 CPU 统计所有核的忙碌比例。PSS 按比例分摊共享内存，RSS 为目标进程的驻留内存。微信小游戏跟随选定的 appbrand 进程。');
      row('温度与网络','温度总览显示电池传感器读数。网络速率汇总设备可见的非回环接口，包含其他应用流量及经这些接口传输的无线调试流量。');
      row('报告统计','新报告按各指标的新样本计算均值，排除重复引用；卡顿率按卡顿间隔总数除以有效间隔总数。旧报告缺少新鲜度或计数字段时按已有报告点统计。帧时间趋势使用新增帧的短窗分位数。');
    }else if(platform==='ios'){
      row('FPS','CoreProfile 使用系统图形事件的设备时间戳，窗口 FPS 为间隔数除以总时长，全程按有效窗长加权。Activity 对象 FPS 按对应进程、图形对象分别计算。旧 CoreAnimation 读数属于整屏，微信宿主队列读数是队列采样参考。');
      row('Jank / BigJank / Stutter','CoreProfile 当前间隔同时超过前三个间隔均值的 2 倍和 83⅓ ms 时计 Jank，同时超过 3 倍和 125 ms 时计 BigJank。Jank 次数已包含 BigJank。Stutter 是卡顿间隔时长占有效观测总时长的百分比。');
      row('CPU 与内存','进程 CPU 以单核满载为 100%。占整机容量的进程百分比再除以设备逻辑核数。整机 CPU 展示与逐核负载核对后的系统忙碌比例。内存主项为目标进程的物理占用（physFootprint），驻留、私有及共享内存分别统计。线程数为同一目标进程的瞬时计数。');
      row('温度与网络','温度来自独立的电池温度观测。进程网络速率用上下行累计字节的增量除以实际间隔；微信网络计数跟随已核验的宿主进程。GPU 和系统图形节奏各有自己的设备范围。');
      row('进程磁盘','同一进程实例的累计读、写字节分别按设备进程年龄的时间差换算。首次取数、实例变化或计数回退时重新建立基线。图表以 MB/s 显示（1 MB = 1,000,000 字节），CSV 保留 bytes/s。');
    }else{
      var game=descriptors && descriptors.fps && descriptors.fps.source==='RenderService.wagame_buffer';
      row(game?'游戏图层 FPS':'FPS',game?'使用同一可见小游戏图层及缓冲队列，相邻读取间新增帧数除以实测时长。平均帧率按有效窗长加权，确认的零帧窗计入，缺少窗长时均值显示缺测。':'普通应用使用 SmartPerf 的 fps 字段，历史均值按有效观测计算。');
      row('Jank / BigJank',game?'游戏图层使用同一图层和队列相邻读取中可核验的连续呈现时间戳。新增间隔达到 100 ms 计 Jank，达到 300 ms 同时计 BigJank。缺少连续间隔时保留缺测。旧报告的计数以指标声明的来源为准。':'普通应用使用 SmartPerf 每轮 fpsJitters 的有效间隔。达到 100 ms 计 Jank，达到 300 ms 同时计 BigJank。无可靠间隔的窗口保留缺测。');
      row('CPU 与内存','SmartPerf 上报被测进程 CPU 百分比，分母尚未确认；整机与各核在 CPU 明细图查看。进程 PSS 包含按比例分摊的共享内存。微信根据实例证据标明宿主或子进程；同一宿主可能承载其他工作。SmartPerf 内存原始 kB 除以 1024 后显示为 MB。');
      row('温度与网络','温度总览使用电池读数；SoC 与机身传感器在明细图中分别显示。网络为整机上下行速率，设备原生 bytes/s 除以 1024 显示为 KB/s。GPU 频率和 GPU 负载分别读数。');
      row('进程磁盘','跟随已核验的进程实例，读、写分别以累计字节差除以设备实际采样间隔，并核验主机到达间隔。权限不足、实例变化或时钟不可信时留空。图表以 MB/s 显示（1 MB = 1,000,000 字节），CSV 保留 bytes/s。');
    }
    row('帧时间 P95 / 1% Low / 5% Low','顶部 P95 取全程有效逐帧间隔的第 95 百分位；Low 将最慢对应比例间隔的平均耗时折算为 FPS。少于 100 个间隔显示缺测，100～999 个标低置信，跨断档不拼接。');
    row('读数与缺测',mode==='live'?'当前观测随各数据源独立更新。会话累计覆盖开始以来的有效窗口；曲线只绘制最近一段。— 表示缺少有效观测，数值 0 表示实际测得零。':'顶部统计整份报告的有效观测，缩放只改变绘图区间。— 表示缺少有效观测，数值 0 表示实际测得零。');
    row('图表操作','悬停联动，点击锁定读数；再次点击同一时刻、双击或按 Esc 解锁。点击图例切换曲线，拖动卡片调整顺序。'+(mode==='live'?'':'拖动顶部时间条两端缩放，拖动中间平移。'));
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

// Shared metric cards: presentation only, never reuse Android KPI formulas.
(function () {
  var titles = {
    fps:'帧率', cpu_process_pct:'进程 CPU', cpu_total_pct:'整机 CPU',
    'cpu.process_percent_of_core':'进程 CPU（单核100%）', 'cpu.process_percent_of_device_capacity':'进程占整机%',
    mem_pss_kb:'PSS 内存', 'memory.phys_footprint_bytes':'进程物理占用',
    'memory.resident_bytes':'进程驻留内存', 'memory.virtual_bytes':'进程虚拟内存',
    'memory.compressed_bytes':'进程压缩内存', 'memory.anonymous_bytes':'进程匿名内存',
    'memory.resident_private_bytes':'进程私有驻留内存', 'memory.resident_shared_bytes':'进程共享驻留内存',
    'memory.purgeable_bytes':'进程可清理内存', 'memory.anonymous_peak_bytes':'进程匿名内存原生峰值',
    'memory.wired_bytes':'进程 Wired 内存',
    'io.process_disk_read_bytes':'磁盘读原生字节计数', 'io.process_disk_written_bytes':'磁盘写原生字节计数',
    'io.process_disk_read_bytes_per_second':'磁盘读取', 'io.process_disk_write_bytes_per_second':'磁盘写入',
    'process.thread_count':'进程线程数', 'cpu.system_total_pct':'整机 CPU',
    sys_mem_available_kb:'系统可用内存',sys_mem_free_kb:'系统空闲内存',sys_mem_total_kb:'系统总内存',
    mem_gpu_kb:'进程 GPU 内存',mem_graphic_kb:'进程图形内存',
    mem_native_heap_kb:'Native 堆 PSS',mem_arkts_heap_kb:'ArkTS 堆 PSS',
    mem_swap_pss_kb:'Swap PSS',mem_swap_kb:'Swap',
    mem_heap_size_kb:'堆容量',mem_heap_alloc_kb:'堆已分配',mem_heap_free_kb:'堆空闲',
    gpu_cur_freq:'GPU 频率',therm_battery_c:'电池温度',
    net_down_delta:'网络接收增量', net_up_delta:'网络发送增量',
    'network.process_rx_bytes':'进程网络累计接收', 'network.process_tx_bytes':'进程网络累计发送',
    'temperature.battery_c':'电池温度', therm_soc_c:'SoC 温度', therm_shell_back_c:'机身背面温度',
    therm_shell_front_c:'机身正面温度',therm_shell_frame_c:'机身边框温度',
    therm_system_h_c:'系统传感器温度',gpu_load:'GPU 负载',
    'gpu.device_utilization':'GPU设备利用率候选', 'gpu.renderer_utilization':'GPU Renderer候选', 'gpu.tiler_utilization':'GPU Tiler候选'
  };
  var keys = Object.keys(titles), owners = new Map();
  // Views travel with metric observations: historical and offline reports do
  // not depend on the currently installed adapter or a mutable global catalog.
  var batteryView = {version:1,label:'电池温度',group:'温度',color:'#ffab40',summary:['mean','max']};
  var builtinViews = {'temperature.battery_c':batteryView, therm_battery_c:batteryView};
  function gameLayerFps(metric) {
    return metric && metric.source==='RenderService.wagame_buffer' && metric.scope==='game_render_layer' && metric.unit==='fps';
  }
  var gameJankKeys=['jank.game_frame_intervals','jank.game_frame_intervals_big'];
  var smartPerfJankKeys=['jank.sp_frame_intervals','jank.sp_frame_intervals_big'];
  function harmonyJankKeys(descriptors) {
    var fps=descriptors.fps || {};
    if(gameLayerFps(fps) || gameJankKeys.some(k=>descriptors[k]))return gameJankKeys;
    if(fps.source==='SP_daemon.fps' || smartPerfJankKeys.some(k=>descriptors[k]))return smartPerfJankKeys;
    return [];
  }
  function metricView(key, metric) {
    // Older Harmony reports may carry their own view definitions for retired sensors.
    if(key==='therm_gpu_c'||key==='therm_cluster0_c'||key==='therm_npu_c')return null;
    var v=metric && metric.view || builtinViews[key];
    if(!v || v.version!==1 || typeof v.label!=='string' || !v.label.length || v.label.length>120 ||
       typeof v.group!=='string' || !v.group.length || v.group.length>120 ||
       !/^#[0-9a-fA-F]{6}$/.test(v.color) || !Array.isArray(v.summary) || v.summary.length>3 ||
       v.summary.some(function(s,i){return ['mean','min','max','sum','weighted_mean'].indexOf(s)<0 || v.summary.indexOf(s)!==i;}))return null;
    var frameLabels={'fps.coreprofile_system_graphics':'FPS','jank.coreprofile_system_graphics':'Jank',
      'jank.coreprofile_system_graphics_big':'BigJank','stutter.coreprofile_system_graphics':'Stutter'};
    if(diskRate(key))return Object.assign({},v,{group:'进程磁盘读写速率'});
    return frameLabels[key]?Object.assign({},v,{label:frameLabels[key]}):v;
  }
  function registeredKeys(descriptors) {
    return Object.keys(descriptors).filter(function(k){return !!metricView(k,descriptors[k]);});
  }
  function viewGroups(descriptors, groups) {
    var registered=registeredKeys(descriptors), result=groups.map(function(g){
      var kept=g[1].map(function(k,i){return {key:k,color:g[2][i]};}).filter(function(x){return registered.indexOf(x.key)<0;});
      return [g[0],kept.map(function(x){return x.key;}),kept.map(function(x){return x.color;})];
    });
    registered.forEach(function(k){var v=metricView(k,descriptors[k]),g=result.find(function(g){return g[0]===v.group;});
      if(!g){g=[v.group,[],[]];result.push(g);}g[1].push(k);g[2].push(v.color);});
    return result.filter(function(g){return g[1].length;});
  }
  function objectKeys(descriptors) {
    return Object.keys(descriptors).filter(function(k){return /^fps\.object_[a-f0-9]{12}$/.test(k);}).sort().slice(0,64);
  }
  function requestKeys(descriptors, selected) {
    // The status endpoint accepts 64 keys. Keep all active object streams before optional metrics.
    return [selected].concat(objectKeys(descriptors || {}),registeredKeys(descriptors || {}),keys).filter(function(k,i,a){return k && a.indexOf(k)===i;}).slice(0,64);
  }
  function observedPoints(points,key) {
    return points.filter(function(p){return p.observation_mode!=='metric_update'||Object.prototype.hasOwnProperty.call(p.values,key);});
  }
  function processOwner(metric) {
    var scope=metric && metric.scope;
    if(scope==='wechat_host_process' || scope==='wechat_host_process_unattributed')return '微信主进程';
    if(metric && metric.attribution_varied && (scope==='wechat_render_subprocess'||scope==='wechat_process_unattributed'))return '微信子进程';
    if(scope==='wechat_render_subprocess')return '微信渲染子进程';
    if(scope==='wechat_process_unattributed')return '微信子进程（归属未确认）';
    return '';
  }
  function attributedLabel(label,metric) {
    var owner=processOwner(metric);
    return owner ? label+' · '+owner : label;
  }
  function gamePssLabel(metric, prefix, current) {
    var owner=processOwner(metric);
    if(!owner)return null;
    var confirmed=(metric.scope==='wechat_host_process' || metric.scope==='wechat_render_subprocess') &&
      (metric.scope_reason==='render_service_producer_pid' || metric.scope_reason==='live_binder_flush_correlation');
    if(confirmed && (current || !metric.attribution_varied))return prefix+'小游戏进程内存（PSS）';
    return prefix+(metric.scope.startsWith('wechat_host')?'微信主进程':'微信子进程')+'内存（PSS）';
  }
  function metricName(key,m,descriptors) {
    if(key==='mem_pss_kb' && processOwner(m))return gamePssLabel(m,'',false);
    return attributedLabel(metricBaseName(key,m,descriptors),m);
  }
  function metricBaseName(key,m,descriptors) {
    var view=metricView(key,m);if(view)return view.label;
    if(/^fps\.object_[a-f0-9]{12}$/.test(key)){
      if(m&&m.label&&!/PID|[a-f0-9]{6}$/i.test(m.label))return m.label;
      var objects=objectKeys(descriptors||{});
      return objects.length>1?'应用 FPS（图形对象 '+(objects.indexOf(key)+1)+'）':'应用 FPS';
    }
    if(key.indexOf('gpu.')===0&&m&&m.unit==='%'&&m.statistic==='source_utilization_percent')
      return {'gpu.device_utilization':'GPU设备利用率（整机）','gpu.renderer_utilization':'GPU Renderer（整机引擎）','gpu.tiler_utilization':'GPU Tiler（整机引擎）'}[key]||key;
    if(key==='fps'&&m&&m.scope==='display')return String(m.source||'').includes('CoreAnimationFramesPerSecond')?'CoreAnimation FPS（参考）':'FPS（全屏）';
    if(key==='fps'&&m&&m.scope==='unknown')return 'FPS';
    if(m&&m.statistic==='native_rate'&&m.unit==='bytes/s'&&(key==='net_down_delta'||key==='net_up_delta'))return key==='net_down_delta'?'网络下行':'网络上行';
    if(m&&m.statistic==='counter_rate'&&(key==='network.process_rx_bytes'||key==='network.process_tx_bytes'))return key==='network.process_rx_bytes'?'下行':'上行';
    return titles[key]||key;
  }
  function scopeLabel(scope) {
    return {process:'进程',device:'整机',system:'系统',display:'全屏',engine:'图形引擎',unknown:'范围未确认'}[scope]||scope||'范围未确认';
  }
  function data(points, key, origin, unit) {
    points=observedPoints(points,key);
    var scale = {ns:1e9,us:1e6,ms:1e3,s:1}[unit] || 1, gaps=[];
    for(var i=1;i<points.length;i++)if(points[i].time>points[i-1].time)gaps.push(points[i].time-points[i-1].time);
    gaps.sort(function(a,b){return a-b;});
    var threshold=gaps.length?gaps[Math.floor(gaps.length/2)]*3:Infinity, rows=[];
    points.forEach(function(p,i){
      if(i&&p.time-points[i-1].time>threshold)rows.push([(points[i-1].time-origin)/scale,null]);
      var value=p.values[key];
      rows.push([(p.time-origin)/scale,typeof value==='number'&&isFinite(value)?value:null]);
    });
    return rows;
  }
  var nextId = 0;
  var metricGroups = [
    ['FPS', ['fps'], ['#4fc3f7']],
    ['CPU 占用', ['cpu_process_pct','cpu_total_pct','cpu.process_percent_of_core','cpu.process_percent_of_device_capacity','cpu.system_total_pct'], ['#ffd54f','#81c784','#ffd54f','#ba68c8','#81c784']],
    ['进程线程数', ['process.thread_count'], ['#4db6ac']],
    ['内存', ['mem_pss_kb','memory.phys_footprint_bytes'], ['#ba68c8','#ffca28']],
    ['进程驻留内存', ['memory.resident_bytes','memory.resident_private_bytes','memory.resident_shared_bytes'], ['#ffca28','#ba68c8','#80deea']],
    ['进程虚拟内存', ['memory.virtual_bytes'], ['#b39ddb']],
    ['进程内存细分', ['memory.compressed_bytes','memory.anonymous_bytes','memory.purgeable_bytes'], ['#80cbc4','#ffab40','#f48fb1']],
    ['原生峰值与 Wired 内存', ['memory.anonymous_peak_bytes','memory.wired_bytes'], ['#ef9a9a','#81c784']],
    ['磁盘原生字节计数（非速率）', ['io.process_disk_read_bytes','io.process_disk_written_bytes'], ['#4dd0e1','#f06292']],
    ['进程磁盘读写速率', ['io.process_disk_read_bytes_per_second','io.process_disk_write_bytes_per_second'], ['#4dd0e1','#f06292']],
    ['系统内存', ['sys_mem_available_kb','sys_mem_free_kb'], ['#81c784','#4fc3f7']],
    ['图形内存', ['mem_gpu_kb','mem_graphic_kb'], ['#ce93d8','#80deea']],
    ['堆内存', ['mem_native_heap_kb','mem_arkts_heap_kb'], ['#ffab40','#80cbc4']],
    ['堆分配', ['mem_heap_size_kb','mem_heap_alloc_kb','mem_heap_free_kb'], ['#b39ddb','#ffab40','#80cbc4']],
    ['交换内存', ['mem_swap_pss_kb','mem_swap_kb'], ['#f48fb1','#b39ddb']],
    ['进程网络累计字节（非速率）', ['network.process_rx_bytes','network.process_tx_bytes'], ['#4dd0e1','#f06292']],
    ['网络流量', ['net_down_delta','net_up_delta'], ['#4dd0e1','#f06292']],
    ['温度', ['therm_soc_c','therm_shell_back_c','therm_shell_front_c','therm_battery_c','temperature.battery_c'], ['#ff7043','#aed581','#4fc3f7','#ffab40','#ffab40']],
    ['其他温度传感器', ['therm_shell_frame_c','therm_system_h_c'], ['#ffab40','#80cbc4']],
    ['GPU 频率', ['gpu_cur_freq'], ['#80cbc4']],
    ['GPU 负载', ['gpu_load','gpu.device_utilization','gpu.renderer_utilization','gpu.tiler_utilization'], ['#b39ddb','#80cbc4','#ffab40','#f48fb1']]
  ];
  function finite(v) { return typeof v==='number' && isFinite(v); }
  function smartPerfMemory(m) { return m.unit==='kB' && String(m.source||'').indexOf('SP_daemon.')===0; }
  var diskRate=window.PerfCharts.isProcessDiskRate;
  var formatFps=window.PerfCharts.formatFps;
  var isFpsUnit=window.PerfCharts.isFpsUnit;
  var diskReasons={
    permission_denied:'设备拒绝读取进程磁盘计数',
    process_disk_first_window:'等待下一次进程磁盘计数',
    process_disk_counter_unavailable:'设备未提供磁盘计数',
    process_disk_not_observed:'尚未收到磁盘观测',
    process_disk_window_discontinuity:'采样窗口中断',
    process_disk_counter_reset:'磁盘计数已重置',
    process_disk_wall_arrival_unverified:'缺少有效的主机接收时间，无法校验设备采样间隔',
    process_disk_wall_delta_unverified:'设备采样间隔与主机接收间隔的校验未通过',
    process_disk_storage_target_unverified:'存储统计中的目标进程号未确认',
    process_disk_storage_counters_unverified:'目标进程的磁盘读写计数未通过校验',
    process_disk_storage_source_unknown:'设备返回的磁盘计数来源未知',
    process_disk_source_changed:'磁盘计数来源或时钟已切换，等待下一次观测',
    target_instance_changed:'目标进程实例已变化',
    target_instance_unverified:'目标进程实例尚未确认',
    timeout:'读取超时',
    'Native cumulative disk counter unavailable':'设备未提供有效的磁盘计数',
    'Verified process instance or device sampling clock unavailable':'缺少已确认的进程实例或设备采样时钟',
    'No adjacent cumulative disk baseline':'等待相邻的磁盘计数',
    'Selected process instance changed':'目标进程实例已变化',
    'Device Sysmon sampling window is discontinuous':'设备采样窗口中断',
    'Native cumulative disk counter regressed':'磁盘计数已回退'
  };
  function diskMissingReason(m,changed) {
    if(changed)return '会话内指标口径发生变化';
    if(!m.unit||m.unit==='unknown')return '单位未确认';
    var reason=[m.reason_code,m.quality&&m.quality.reason,m.window&&m.window.reason,m.reason]
      .find(function(v){return typeof v==='string'&&v.trim()&&v!=='unknown';});
    return reason?(Object.hasOwn(diskReasons,reason)?diskReasons[reason]:reason.slice(0,240)):'当前窗口无有效观测';
  }
  var diskRateFormat = new Intl.NumberFormat('zh-CN', {maximumSignificantDigits:4});
  function formatDiskRate(value) { return diskRateFormat.format(value); }
  function displayUnit(m,key) {
    if(m.unit==='count' && (gameJankKeys.includes(key)||smartPerfJankKeys.includes(key)))return '次';
    if(diskRate(key)&&m.unit==='bytes/s')return 'MB/s';
    if(key==='process.thread_count'&&m.unit==='count')return '个';
    return m.unit==='Hz'&&m.source==='SP_daemon.gpuFrequency' ? 'MHz' : m.unit==='bytes/s'&&m.statistic==='native_rate' ? 'KB/s' : smartPerfMemory(m) ? 'MB' : m.unit==='ratio' ? '%' : (m.unit==='c'||m.unit==='C') ? '°C' : m.unit==='bytes'&&m.statistic==='cumulative_counter' ? 'bytes' : m.unit==='KiB' || m.unit==='bytes' ? 'MiB' : m.unit; }
  function factor(m,key) {
    if(diskRate(key)&&m.unit==='bytes/s')return 1000000;
    return m.unit==='Hz'&&m.source==='SP_daemon.gpuFrequency' ? 1000000 : m.unit==='bytes/s'&&m.statistic==='native_rate' ? 1024 : smartPerfMemory(m) ? 1024 : m.unit==='ratio' ? .01 : m.unit==='bytes'&&m.statistic==='cumulative_counter' ? 1 : m.unit==='KiB' ? 1024 : m.unit==='bytes' ? 1048576 : 1; }
  function fmt(v,unit) {
    if(isFpsUnit(unit))return formatFps(v);
    return finite(v) ? Number(v.toFixed(2)).toLocaleString() : '—';
  }
  function systemMemory(m) { return smartPerfMemory(m)&&/^SP_daemon\.mem(Total|Free|Available)$/.test(m.source); }
  function memoryText(mb) { return finite(mb) ? fmt(mb>=1024?mb/1024:mb)+' '+(mb>=1024?'GB':'MB') : '—'; }
  function displayText(v,m,key) { var value=finite(v)?v/factor(m,key):null;if(systemMemory(m))return memoryText(value);
    if(!finite(value))return '—';
    return (diskRate(key)?formatDiskRate(value):fmt(value,m.unit))+' '+displayUnit(m,key); }
  function rangeStats(key,metric,descriptors,points) {
    var view=metricView(key,metric),rules=view?view.summary:[];
    var weighted=(key==='fps' && gameLayerFps(metric)) || rules.includes('weighted_mean');
    var mode=rules.includes('sum')?'sum':weighted?'weighted_mean':'mean';
    return window.PerfCharts.rangeStatsLine(metricName(key,metric,descriptors),
      points.map(function(p){var v=p.values[key];return finite(v)?v/factor(metric,key):null;}),
      metric.unit==='count'&&key!=='process.thread_count'?'次':displayUnit(metric,key),mode,
      mode==='weighted_mean'?points.map(function(p){return (p.weights||{})[key];}):null,
      diskRate(key)?formatDiskRate:null);
  }
  function summaryItems(descriptors,points,changed) {
    var cache={},items=[];changed=changed||[];
    function stats(key) {
      if(cache[key])return cache[key];
      var m=descriptors[key];
      if(!m||!m.unit||m.unit==='unknown'||changed.indexOf(key)>=0)return null;
      var result=window.PerfCharts.valueStats(points.map(function(p){var v=p.values[key];return finite(v)?v/factor(m,key):null;}));
      var total=0,weight=0,weighted=0,missingWeight=false;
      points.forEach(function(p){var v=p.values[key],w=(p.weights||{})[key];if(!finite(v))return;
        total+=v/factor(m,key);
        if(finite(w)&&w>0){weighted+=v/factor(m,key)*w;weight+=w;}else missingWeight=true;
      });
      result.sum=total;
      result.weighted_mean=weight>0&&!missingWeight?weighted/weight:null;
      return result.count ? (cache[key]=result) : null;
    }
    function add(key,field,label,hero,registered) {
      if(metricView(key,descriptors[key])&&!registered)return;
      var value=stats(key);if(!value||!finite(value[field]))return;
      var pssLabel=key==='mem_pss_kb' && gamePssLabel(descriptors[key],field==='max'?'峰值':'平均',false);
      var unit=descriptors[key].unit;
      var display=isFpsUnit(unit) ? formatFps(value[field])
        : diskRate(key)?formatDiskRate(value[field]):Number(value[field].toFixed(unit==='ratio'?2:1)).toLocaleString();
      items.push({key:key,field:field,numericValue:value[field],signature:window.PerfCharts.metricSignature(descriptors[key],key),label:pssLabel||attributedLabel(label,descriptors[key]),value:display,unit:displayUnit(descriptors[key],key),hero:!!hero});
    }
    var cpu=['cpu_process_pct','cpu.process_percent_of_core'].find(function(k){return stats(k);});
    var memory=['mem_pss_kb','memory.phys_footprint_bytes','memory.resident_bytes'].find(function(k){return stats(k);});
    objectKeys(descriptors).forEach(function(key){
      var label=metricBaseName(key,descriptors[key],descriptors);
      add(key,'mean',label+' · 平均',true);
      add(key,'min',label+' · 最低观测');

    });
    var fpsScope=descriptors.fps&&descriptors.fps.scope, fpsSuffix=fpsScope==='display'?(String(descriptors.fps.source||'').includes('CoreAnimationFramesPerSecond')?'（CoreAnimation参考）':'（全屏）'):'';
    if(gameLayerFps(descriptors.fps)){
      // Archived game-layer views can declare an empty summary while carrying exact window weights.
      add('fps','weighted_mean','平均帧率（游戏图层）',true,true);
    }else{
      add('fps','mean','平均帧率'+fpsSuffix,true);
      add('fps','min',fpsScope==='display'?'最低帧率（全屏观测）':'最低帧率（观测）'+fpsSuffix);
    }
    if(cpu)add(cpu,'mean',cpu==='cpu.process_percent_of_core'?'平均进程CPU（单核100%）':'平均进程CPU',true);
    if(memory){var name=memory==='mem_pss_kb'?'PSS':memory==='memory.phys_footprint_bytes'?'物理占用':'驻留';
      add(memory,'max','峰值内存（'+name+'）',true);add(memory,'mean','平均内存（'+name+'）');}
    registeredKeys(descriptors).forEach(function(k){var v=metricView(k,descriptors[k]);
      if(k==='therm_battery_c' || k==='temperature.battery_c'){
        add(k,'mean','平均温度',false,true);
        return;
      }
      if((k==='fps' && gameLayerFps(descriptors[k])) || k==='cpu_total_pct' || k==='cpu.system_total_pct' ||
         (k.startsWith('therm_') && k!=='therm_battery_c'))return;
      v.summary.forEach(function(s){add(k,s,v.label+' · '+({mean:'平均',min:'最低',max:'最高',sum:'合计',weighted_mean:'时长加权平均'}[s]),false,true);});});
    return items;
  }
  function node(tag, cls, text, parent) {
    var e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;if(parent)parent.appendChild(e);return e;
  }
  function frameTailCards(tails) {
    return [
      {key:'frame_p95_ms',label:'帧时间 P95',numericValue:tails.p95_ms,value:fmt(tails.p95_ms),unit:'ms'},
      {key:'low1',label:'1% Low',numericValue:tails.low1,value:formatFps(tails.low1),unit:'FPS'},
      {key:'low5',label:'5% Low',numericValue:tails.low5,value:formatFps(tails.low5),unit:'FPS'}
    ];
  }
  function overviewItems(descriptors, points, changed, history, aggregates, platform, tails) {
    changed=changed||[];
    var jankKeys=platform==='harmonyos'?harmonyJankKeys(descriptors):[];
    function includeMissingJank(items) {
      jankKeys.forEach(function(key,i){
        if(!items.some(item=>item.key===key))items.push({key:key,label:(i?'BigJank':'Jank')+(history?' · 合计':''),
          value:'—',unit:'次',note:'无有效计数'});
      });
    }
    if(history){
      return window.PerfCharts.orderedReportItems(summaryItems(descriptors,points,changed)
        .concat(frameTailCards(tails || window.PerfCharts.frameTails(points))));
    }
    var result=[];
    function add(key,label,note,sessionFpsMean) {
      var m=descriptors[key];if(!m || changed.indexOf(key)>=0 || !m.unit || m.unit==='unknown')return;
      var view=metricView(key,m),mode=view && (view.summary.includes('sum')?'sum':view.summary.includes('weighted_mean')?'weighted_mean':null);
      var v=m.value, eventCount=null;
      if(sessionFpsMean){
        var fpsAggregate=aggregates&&aggregates[key];
        v=fpsAggregate && fpsAggregate.weight>0 && !fpsAggregate.missing_weights
          ? fpsAggregate.weighted_sum/fpsAggregate.weight : null;
      }else if(mode==='sum' || (mode==='weighted_mean' && m.unit==='ratio')){
        var a=aggregates&&aggregates[key];
        v=a&&a.count>0 ? mode==='sum'?a.sum:!a.missing_weights&&a.weight>0?a.weighted_sum/a.weight:null : null;
        note=aggregates?(mode==='sum'?'本次累计':'本次累计占比'):'会话累计不可用';
        eventCount=a&&a.count>0 ? mode==='sum'?a.sum:a.positive_count : null;
      }
      // Rate descriptors are computed from counter differences, never show bytes as KB/s.
      if(m.statistic==='counter_rate'){
        var observed=observedPoints(points,key);v=observed.length?observed[observed.length-1].values[key]:null;
      }
      var pssLabel=key==='mem_pss_kb' && gamePssLabel(m,'',true);
      result.push({key:key,label:pssLabel||(label?attributedLabel(label,m):metricName(key,m,descriptors)),value:fmt(finite(v)?v/factor(m,key):null,m.unit),
        unit:displayUnit(m,key),note:note||'当前观测',eventCount:eventCount});
    }
    ['fps.coreprofile_system_graphics','jank.coreprofile_system_graphics','jank.coreprofile_system_graphics_big','stutter.coreprofile_system_graphics'].forEach(function(k){add(k);});
    if(!descriptors['fps.coreprofile_system_graphics']){
      objectKeys(descriptors).slice(0,1).forEach(function(k){add(k);});
      if(!objectKeys(descriptors).length){
        add('fps');
        if(gameLayerFps(descriptors.fps))add('fps','平均帧率（游戏图层）','本次会话 · 时长加权',true);
      }
    }
    smartPerfJankKeys.concat(gameJankKeys).forEach(function(k){add(k);});
    includeMissingJank(result);
    add(descriptors['cpu.process_percent_of_core']?'cpu.process_percent_of_core':'cpu_process_pct','进程 CPU');
    add(descriptors['memory.phys_footprint_bytes']?'memory.phys_footprint_bytes':descriptors.mem_pss_kb?'mem_pss_kb':'memory.resident_bytes');
    add('network.process_rx_bytes','网络接收');
    add('gpu_load','GPU');
    add(descriptors.therm_battery_c?'therm_battery_c':'temperature.battery_c','温度');
    ['net_down_delta','net_up_delta'].forEach(function(k){if(descriptors[k]&&descriptors[k].statistic==='native_rate')add(k);});
    if(!result.length)return summaryItems(descriptors,points,changed);
    return result;
  }
  function dispose(root) {
    window.PerfCharts.clearChartRange();
    var old=owners.get(root);
    if(old && old.closeHelp)old.closeHelp();
    if(old) { old.disposed=true;if(old.visibility)old.visibility.disconnect();if(old.cancelDrag)old.cancelDrag();old.cards.forEach(function(c){if(c.chart)c.chart.dispose();});echarts.disconnect(old.group); }
    owners.delete(root);
  }
  // Annotation sidecars use elapsed milliseconds, with the same source origin as plots.
  function labelRows(points, origin, unit) {
    var scale={ns:1e6,us:1e3,ms:1,s:.001}[unit];
    if(!scale || !finite(origin))return [];
    return points.filter(function(p){return finite(p.time)&&p.time>=origin;})
      .map(function(p){return {t_ms:(p.time-origin)/scale};}).sort(function(a,b){return a.t_ms-b.t_ms;});
  }
  function drawLabels(state) {
    if(state.networkTrack && !state.disposed)window.PerfNetworkStatus.timeline(state.networkTrack,state.networkObservations||[],state.points||[],state.origin,state.unit,state.start,state.end);
    if(!state.labels || state.disposed)return;
    var rows=labelRows(state.points||[],state.origin,state.unit),bounds;
    if(rows.length){var first=rows[0].t_ms,last=rows[rows.length-1].t_ms;
      bounds=[first+(last-first)*state.start/100,first+(last-first)*state.end/100];}
    window.PerfCharts.renderLabelTimeline(state.labelId,rows,state.annotations||[],{
      timeBounds:bounds,alignChartId:state.cards.length?state.cards[0].plot.id:null,
      onPin:state.labelHistory?null:function(){
        if(rows.length)saveLabel(state,{action:'pin',at_ms:Math.floor(rows[rows.length-1].t_ms)});
      },
      onRename:function(item,text){saveLabel(state,{action:'rename',id:item.id,text:text});}
    });
  }
  function saveLabel(state,params) {
    if(state.labelBusy||state.disposed)return;
    state.labelBusy=true;state.labelNote.textContent='';
    var qs=new URLSearchParams(Object.assign({name:state.labelSession},params));
    fetch('/api/annotations?'+qs.toString(),{method:'POST'}).then(function(r){return r.json();}).then(function(res){
      if(state.disposed)return;
      if(!res.ok)throw new Error(res.error||'保存失败');
      state.annotations=res.annotations;state.labelNote.textContent='';drawLabels(state);
    }).catch(function(e){if(!state.disposed)state.labelNote.textContent='Label 保存失败：'+e.message;})
      .finally(function(){state.labelBusy=false;});
  }
  function makeLabels(state,root,session,history) {
    var panel=node('div','annotation-panel',null,root);panel.setAttribute('aria-label','彩色场景分段');
    state.labels=node('div','label-timeline',null,panel);state.labelId=state.group+'-labels';state.labels.id=state.labelId;
    state.labelNote=node('div','annotation-hint',null,panel);
    if(history)state.labels.classList.add('label-pending');
    state.labelHistory=history;state.labelSession=session;state.annotations=[];state.labelBusy=true;
    fetch('/api/annotations?name='+encodeURIComponent(session)).then(function(r){if(!r.ok)throw new Error('读取失败');return r.json();})
      .then(function(items){if(state.disposed)return;state.annotations=Array.isArray(items)?items:[];state.labelBusy=false;drawLabels(state);
        if(history)window.PerfCharts.revealHistoryLabels(state.labels,function(){return !state.disposed;});
      })
      .catch(function(){if(!state.disposed){state.labels.classList.remove('label-pending');state.labelNote.textContent='Label 读取失败，请刷新后重试';}});
  }
  function setPin(state, time, clicked) {
    var previous=state.pinTime;
    if(!state.points.length || time<state.points[0].time || time>state.points[state.points.length-1].time)time=null;
    var point=null, distance=Infinity;
    if(time!==null)state.points.forEach(function(p){var d=Math.abs(p.time-time);if(d<distance){point=p;distance=d;}});
    if(clicked && point && window.PerfCharts.pinClickTarget(previous,point.time)===null)point=null;
    state.pinTime=point ? point.time : null;
    var groups=[];
    if(point)state.cards.forEach(function(c){if(c.card.hidden||!c.drawable.length)return;
      groups.push({name:c.title,text:c.drawable.map(function(item){var m=state.descriptors[item.key],v=point.values[item.key];
        return metricName(item.key,m,state.descriptors)+' '+(point.observation_mode==='metric_update'&&!Object.prototype.hasOwnProperty.call(point.values,item.key)?'本事件未采样':displayText(v,m,item.key));}).join(' · ')});});
    var snapshot=point?{t:fmt((point.time-state.origin)/state.scale)+' '+state.timeLabel,groups:groups}:null;
    if(state.labelHistory && window.PerfCharts.presentHistoryPin && previous!==state.pinTime){
      window.PerfCharts.presentHistoryPin(snapshot,state.snapshot,'#platform-report .chart',null);
    }else{
      state.snapshot.classList.toggle('show',!!point);
      state.snapshot.hidden=!point;
      state.snapshot.innerHTML=window.PerfCharts.pinSnapshotHtml(snapshot);
    }
    state.cards.forEach(function(c){if(c.chart)c.chart.setOption({series:c.drawable.map(function(item){return {id:item.key,markLine:{silent:true,symbol:'none',animation:false,label:{show:false},lineStyle:{color:'#4fc3f7',width:2,type:'solid'},data:point?[{xAxis:(point.time-state.origin)/state.scale}]:[]}};})});});
  }
  function sliderUI(state) {
    window.PerfCharts.paintTimeRange(state.start,state.end,{selection:state.selection,left:state.leftHandle,right:state.rightHandle});
    state.slider.setAttribute('aria-valuetext',fmt(state.start)+'% 至 '+fmt(state.end)+'%');
  }
  function zoom(state,start,end) {
    state.start=Math.max(0,Math.min(95,start));state.end=Math.max(state.start+5,Math.min(100,end));sliderUI(state);
    state.cards.forEach(function(c){if(c.chart)c.chart.dispatchAction({type:'dataZoom',start:state.start,end:state.end,escapeConnect:true},{silent:true});});
    drawLabels(state);
  }
  function makeSlider(state, root) {
    var bar=node('div','global-slider-wrap slider-show platform-time-slider',null,root);
    node('div','drag-hint','拖两端缩放 · 拖中间平移 · 悬停联动 · 点击图表锁定观测',bar);
    var parts=window.PerfCharts.createSliderElements();state.slider=parts.root;bar.appendChild(state.slider);
    state.slider.tabIndex=0;state.slider.setAttribute('role','group');state.slider.setAttribute('aria-label','报告时间范围，方向键平移，减号缩小范围，加号扩大范围，Home复位');
    state.wave=parts.wave;state.selection=parts.selection;state.leftHandle=parts.left;state.rightHandle=parts.right;
    state.slider.onpointerdown=function(e){
      if(e.isPrimary===false || e.button!==0)return;e.preventDefault();
      var rect=state.slider.getBoundingClientRect();if(!rect.width)return;
      if(state.cancelDrag)state.cancelDrag();
      var pct=Math.max(0,Math.min(100,(e.clientX-rect.left)/rect.width*100)),mode='move';
      if(Math.abs(pct-state.start)<=2.5)mode='resizeL';else if(Math.abs(pct-state.end)<=2.5)mode='resizeR';
      else if(pct<state.start||pct>state.end){var centered=window.PerfCharts.centerTimeRange(state.start,state.end,pct);zoom(state,centered.start,centered.end);}
      var start=state.start,end=state.end,frame=null,latestX=null;
      function applyPosition(){
        frame=null;
        if(latestX===null)return;
        var r=state.slider.getBoundingClientRect(),x=latestX;latestX=null;
        if(!r.width)return;
        var delta=Math.max(0,Math.min(100,(x-r.left)/r.width*100))-pct;
        var range=window.PerfCharts.moveTimeRange(start,end,mode,delta);
        if(range.start!==state.start||range.end!==state.end)zoom(state,range.start,range.end);
      }
      function move(ev){
        if(ev.pointerId!==e.pointerId)return;
        latestX=ev.clientX;
        if(frame===null)frame=requestAnimationFrame(applyPosition);
      }
      function detach(){
        if(frame!==null)cancelAnimationFrame(frame);
        frame=null;state.cancelDrag=null;
        document.removeEventListener('pointermove',move);
        document.removeEventListener('pointerup',finish);
        document.removeEventListener('pointercancel',finish);
      }
      function finish(ev){
        if(ev.pointerId!==e.pointerId)return;
        if(ev.type==='pointerup')latestX=ev.clientX;
        detach();applyPosition();
      }
      state.cancelDrag=detach;
      document.addEventListener('pointermove',move);
      document.addEventListener('pointerup',finish);
      document.addEventListener('pointercancel',finish);
    };
    state.slider.onkeydown=function(e){var width=state.end-state.start,delta=width*.1,start=state.start;
      if(e.key==='Home')zoom(state,0,100);
      else if(e.key==='ArrowLeft'||e.key==='ArrowRight'){start=Math.max(0,Math.min(100-width,start+(e.key==='ArrowLeft'?-delta:delta)));zoom(state,start,start+width);}
      else if(e.key==='-'||e.key==='+'||e.key==='='){var center=(state.start+state.end)/2;var w=Math.min(100,Math.max(5,width*(e.key==='-'?.8:1.25)));start=Math.max(0,Math.min(100-w,center-w/2));zoom(state,start,start+w);}
      else return;e.preventDefault();};sliderUI(state);
  }
  function drawWave(state) {
    if(!state.wave)return;var width=state.slider.clientWidth,height=state.slider.clientHeight;if(!width||!height)return;
    var ratio=window.devicePixelRatio||1;state.wave.width=width*ratio;state.wave.height=height*ratio;
    var ctx=state.wave.getContext('2d');ctx.scale(ratio,ratio);ctx.clearRect(0,0,width,height);
    var key=keys.concat(objectKeys(state.descriptors)).find(function(k){return state.points.some(function(p){return finite(p.values[k]);});});if(!key)return;
    var lo=Infinity,hi=-Infinity;state.points.forEach(function(p){var v=p.values[key];if(finite(v)){lo=Math.min(lo,v);hi=Math.max(hi,v);}});
    var rows=data(state.points,key,state.origin,state.unit),span=state.points.length?(state.points[state.points.length-1].time-state.points[0].time)/state.scale:0;
    var min=state.points.length?(state.points[0].time-state.origin)/state.scale:0,first=true;
    ctx.beginPath();rows.forEach(function(row){if(!finite(row[1])){first=true;return;}var x=(row[0]-min)/(span||1)*width,y=height-2-(row[1]-lo)/(hi-lo||1)*(height-4);if(first){ctx.moveTo(x,y);first=false;}else ctx.lineTo(x,y);});
    ctx.strokeStyle='rgba(79,195,247,.55)';ctx.lineWidth=1;ctx.stroke();
  }
  function iosChartData(descriptors,points,unit) {
    var desc=Object.assign({},descriptors),scale={ns:1e9,us:1e6,ms:1000,s:1}[unit];
    Object.keys(desc).forEach(function(k){
      if(desc[k].view&&metricView(k,desc[k]))return;
      // Legacy CoreAnimation FPS is not a validated high-refresh display counter.
      // Keep raw observations and other graphics metrics, but omit this curve.
      if(desc[k].scope==='display' && String(desc[k].source||'').includes('CoreAnimationFramesPerSecond'))delete desc[k];
      if((k.startsWith('io.process_disk_')&&!diskRate(k)) || (k.startsWith('memory.') && !['memory.resident_bytes','memory.phys_footprint_bytes'].includes(k)))delete desc[k];
    });
    var counters=['network.process_rx_bytes','network.process_tx_bytes'].filter(function(k){return desc[k];});
    if(!counters.length)return {desc:desc,points:points};
    counters.forEach(function(k){
      var m=desc[k];
      if(m.unit==='bytes'&&m.statistic==='cumulative_counter'&&scale)
        desc[k]=Object.assign({},m,{unit:'KB/s',statistic:'counter_rate'});
      else delete desc[k];
    });
    // The device may report less frequently than requested. A valid rate is
    // the average over the measured interval, not over a nominal one second.
    var gaps={},prev={};
    counters.forEach(function(k){
      var times=observedPoints(points,k).map(function(p){return p.time;});
      var intervals=times.slice(1).map(function(t,i){return (t-times[i])/scale;}).filter(function(t){return t>0;}).sort(function(a,b){return a-b;});
      gaps[k]=intervals.length?intervals[Math.floor(intervals.length/2)]*3:0;
    });
    return {desc:desc,points:points.map(function(p){
      var values=null;
      counters.forEach(function(k){
        if(!Object.prototype.hasOwnProperty.call(p.values,k))return;
        if(!values)values=Object.assign({},p.values);
        var n=p.values[k],last=prev[k],dt=last?(p.time-last.time)/scale:0;
        values[k]=desc[k]&&last&&dt>0&&dt<=gaps[k]&&finite(n)&&n>=last.n?(n-last.n)/1024/dt:null;
        prev[k]=finite(n)&&n>=0?{time:p.time,n:n}:null;
      });
      return values?Object.assign({},p,{values:values}):p;
    })};
  }
  function render(root, descriptors, points, origin, unit, changed, history, session, platform, labels, networkObservations, aggregates) {
    var groups=metricGroups;
    var jankKeys=platform==='harmonyos'?harmonyJankKeys(descriptors):[];
    if(platform==='ios'){
      var view=iosChartData(descriptors,points,unit);descriptors=view.desc;points=view.points;
      groups=metricGroups.filter(function(g){return g[0]!=='进程驻留内存';}).map(function(g){
        if(g[0]==='内存')return ['进程内存',['memory.phys_footprint_bytes','memory.resident_bytes'],['#ffca28','#80deea']];
        if(g[1][0]==='network.process_rx_bytes')return ['进程网络速率',g[1],g[2]];
        return g;
      });
    }
    groups=viewGroups(descriptors,groups);
    groups.sort(function(a,b){
      function rank(g){return g[1].some(function(k){return k.indexOf('fps')===0;})?0:g[1].some(function(k){return /^(jank|stutter)\./.test(k);})?1:2;}
      return rank(a)-rank(b);
    });
    var objects=objectKeys(descriptors), active=keys.filter(function(k){return descriptors[k];}).concat(objects,registeredKeys(descriptors)).filter(function(k,i,a){return a.indexOf(k)===i;});
    var signature=session+'|'+jankKeys.join(',')+'|'+active.map(function(k){return k+':'+descriptors[k].unit+':'+descriptors[k].scope+':'+!!descriptors[k].attribution_varied+':'+JSON.stringify(metricView(k,descriptors[k]));}).join('|'), state=owners.get(root);
    if(!state || state.signature!==signature){
      dispose(root);root.textContent='';state={signature:signature,cards:[],group:'platform-'+(++nextId),start:0,end:100,pinTime:null};owners.set(root,state);
      var summaryClass=history && platform==='harmonyos'?'summary harmony-report-summary':
        jankKeys.length?'summary harmony-frame-summary':'summary';
      var summary=node('div',summaryClass,null,root);state.summary=summary;
      var timeline = history ? node('div','platform-history-timeline',null,root) : root;
      state.snapshot=node('div','pin-snapshot platform-pin-snapshot',null,timeline);state.snapshot.hidden=true;
      if(history)makeSlider(state,timeline);
      if(labels&&session)makeLabels(state,timeline,session,history);
      if(history)state.networkTrack=node('div','network-change-track',null,root);
      var help=node('div','platform-chart-help',null,root);
      state.closeHelp=window.PerfMetricHelp.mount(help,platform,history?'history':'live',descriptors);
      var plotRoot=node('div','platform-chart-stack',null,root);
      state.unavailable=node('details','platform-unavailable',null,root);
      state.unavailableTitle=node('summary',null,null,state.unavailable);
      state.unavailableBody=node('div',null,null,state.unavailable);
      objects.filter(function(k){return !metricView(k,descriptors[k]);}).map(function(k){return [metricName(k,descriptors[k],descriptors),[k],['#4fc3f7']];}).concat(groups).forEach(function(group){
        var byUnit={};group[1].forEach(function(k,i){if(descriptors[k]){var u=displayUnit(descriptors[k],k)||'unknown';(byUnit[u]||(byUnit[u]=[])).push({key:k,color:group[2][i]});}});
        Object.keys(byUnit).forEach(function(u){
          var id='platform-'+(history?'history':'live')+'-'+byUnit[u][0].key.replace(/[^a-z0-9_-]/gi,'_');
          var parts=window.PerfCharts.createMetricCard(plotRoot,{
            id:id,plotId:id+'-plot',cardClass:'chart-card platform-metric-card',
            title:group[0]+(Object.keys(byUnit).length>1?' · '+u:'')
          });
          var card=parts.card,heading=parts.heading,value=parts.value,plot=parts.plot;
          var diskNote=byUnit[u].every(function(item){return diskRate(item.key);})?node('p','platform-chart-note',null,card):null;
          state.cards.push({items:byUnit[u],unit:u,title:group[0],heading:heading,card:card,value:value,plot:plot,chart:null,diskNote:diskNote});
        });
      });
      var adjacentJank=null;
      if(jankKeys.length){
        var fpsCard=state.cards.find(c=>c.items.some(item=>item.key==='fps'));
        var jankCard=state.cards.find(c=>c.items.some(item=>jankKeys.includes(item.key)));
        if(!jankCard){
          // The old recording identified the FPS source but did not store counts or usable intervals.
          var id='platform-'+(history?'history':'live')+'-'+jankKeys[0].replace(/\./g,'_');
          jankCard=window.PerfCharts.createMetricCard(plotRoot,{
            id:id,plotId:id+'-plot',cardClass:'chart-card platform-metric-card',title:'卡顿'});
          jankCard.items=[];state.cards.push(jankCard);
        }
        jankCard.heading.textContent='卡顿（Jank / BigJank）';
        jankCard.jankNote=node('p','platform-chart-note',null,jankCard.card);
        if(fpsCard){
          adjacentJank={predecessor:fpsCard.card,card:jankCard.card};
          fpsCard.card.after(jankCard.card);
        }
      }
      if ((!history || state.labelHistory) && typeof IntersectionObserver === 'function') {
        var byCard = new Map(state.cards.map(function(c){return [c.card,c];}));
        state.visibility = new IntersectionObserver(function(entries){
          if (state.disposed) return;
          var drewCard=false;
          entries.forEach(function(entry){
            var card=byCard.get(entry.target);
            card.inView=entry.isIntersecting;
            if(card.inView && card.pendingDraw){
              var draw=card.pendingDraw;
              card.pendingDraw=null;
              draw();
              if(history && (state.start!==0 || state.end!==100))
                card.chart.dispatchAction({type:'dataZoom',start:state.start,end:state.end,escapeConnect:true},{silent:true});
              drewCard=true;
            }
          });
          if(drewCard && history)drawLabels(state);
          if(drewCard && state.pinTime!=null)setPin(state,state.pinTime);
        }, {rootMargin:'200px'});
        state.cards.forEach(function(c){if(history)c.inView=false;state.visibility.observe(c.card);});
      }
      window.PerfCharts.initSortable(plotRoot,'platform-main',adjacentJank);
    }
    state.points=points;state.descriptors=descriptors;state.origin=origin;state.unit=unit;state.changed=changed;
    state.scale={ns:1e9,us:1e6,ms:1e3,s:1}[unit]||1;state.timeLabel=({ns:1,us:1,ms:1,s:1}[unit]?'秒':unit||'源时间差');
    var observedCounts=Object.create(null);
    points.forEach(function(p){Object.keys(p.values).forEach(function(k){
      if(finite(p.values[k]))observedCounts[k]=(observedCounts[k]||0)+1;
    });});
    var unavailable=[];
    active.forEach(function(k){
      if(diskRate(k)||jankKeys.includes(k))return;
      var m=descriptors[k];
      var has=observedCounts[k];
      if(!has || !m.unit || m.unit==='unknown' || changed.indexOf(k)>=0)
        unavailable.push(metricName(k,m)+'：'+(!has?'当前窗口无有效观测':changed.indexOf(k)>=0?'会话内口径发生变化':'单位未确认')+
          (m.availability?'；可用性 '+m.availability:'')+(typeof m.reason==='string'?'；'+m.reason.slice(0,512):''));
    });
    var tails=history?window.PerfCharts.frameTails(points):aggregates&&aggregates.frame_tails||window.PerfCharts.frameTails([]);
    var items=overviewItems(descriptors,points,changed,history,aggregates,platform,tails);
    if(!history){
      var tailIndex=jankKeys.length?items.findLastIndex(item=>jankKeys.includes(item.key))+1:Math.min(items.length,1);
      items.splice(tailIndex,0,...frameTailCards(tails));
    }
    window.PerfCharts.renderSummaryCards(state.summary,items,session);
    state.summary.hidden=!items.length;
    state.summary.title=[history?'整份报告汇总；缩放只改变曲线范围':'当前观测与本次会话累计；新卡顿短暂高亮，缺测不补零',window.PerfCharts.frameTailHint(tails)].filter(Boolean).join(' · ');
    state.unavailable.hidden=!unavailable.length;
    state.unavailableTitle.textContent=unavailable.length+' 项指标暂无曲线 · 查看原因';
    state.unavailableBody.textContent=unavailable.join('；');
    state.cards.forEach(function(c){
      var drawable=c.items.filter(function(item){var m=descriptors[item.key];return m.unit&&m.unit!=='unknown'&&changed.indexOf(item.key)<0&&observedCounts[item.key];});
      c.drawable=drawable;
      c.card.hidden=!drawable.length&&!c.diskNote&&!c.jankNote;
      if(c.jankNote){
        var missing=jankKeys.filter(key=>!drawable.some(item=>item.key===key));
        c.jankNote.hidden=!missing.length;
        var names=missing.map(key=>key.endsWith('_big')?'BigJank':'Jank').join(' / ');
        c.jankNote.textContent=missing.length?names+' 暂无数据 · '+
          (missing.some(key=>changed.includes(key))?'会话内指标口径发生变化':'当前范围没有可核验的帧间隔计数'):'';
        c.plot.hidden=c.value.hidden=!drawable.length;
      }
      if(c.diskNote){
        var missing=c.items.filter(function(item){return !drawable.includes(item);});
        var reasons=missing.map(function(item){return diskMissingReason(descriptors[item.key],changed.includes(item.key));});
        c.diskNote.hidden=!missing.length;
        c.diskNote.textContent=missing.length===2&&reasons[0]===reasons[1]?'读写均无数据 · '+reasons[0]:missing.map(function(item,i){
          return metricName(item.key,descriptors[item.key],descriptors)+'无数据 · '+reasons[i];
        }).join('；');
        c.plot.hidden=!drawable.length;
        c.value.hidden=!drawable.length;
      }
      c.pendingDraw=null;
      if(c.title==='FPS')c.heading.textContent=metricName('fps',descriptors.fps);
      if(!drawable.length){if(c.chart){c.chart.dispose();c.chart=null;}return;}
      function drawCard(){
        var statsItems=c.jankNote?drawable:drawable.slice(0,1);
        c.value.textContent=statsItems.map(function(item){var m=descriptors[item.key];
          if(c.jankNote || (item.key==='fps' && gameLayerFps(m)))return rangeStats(item.key,m,descriptors,points);
          var view=metricView(item.key,m);
          if(view&&view.summary.some(function(s){return s==='sum'||s==='weighted_mean';})){
            var selected={};selected[item.key]=m;
            return summaryItems(selected,points,changed).map(function(s){return s.label+' '+s.value+' '+s.unit;}).join(' · ');
          }
          var values=points.map(function(p){var v=p.values[item.key];return finite(v)?v/factor(m,item.key):null;});
          var statsText=window.PerfCharts.metricStatsText(values,' '+displayUnit(m,item.key),1,diskRate(item.key)?formatDiskRate:null);

          if(systemMemory(m)){var st=window.PerfCharts.valueStats(values);statsText='平均 '+memoryText(st.mean)+' · 最低 '+memoryText(st.min)+' · 最高 '+memoryText(st.max);}
          if(m.unit==='fps')statsText=statsText.split(' · P95')[0];
          return metricName(item.key,m,descriptors)+' '+statsText;}).join('  /  ');
        c.value.title=c.jankNote?'统计栏汇总当前曲线中的有效窗口。BigJank 已计入 Jank。':
          '统计栏为首个有效指标，按指标声明汇总；其他序列见图例、悬停和原始观测统计。';
        if(!c.chart){
          c.chart=window.PerfCharts.makeChart(c.plot.id,state.group);
          c.chart.getZr().on('click',function(e){if(!c.chart.containPixel({gridIndex:0},[e.offsetX,e.offsetY]))return;
            var value=c.chart.convertFromPixel({xAxisIndex:0},e.offsetX);setPin(state,state.origin+value*state.scale,true);});
          c.chart.getZr().on('dblclick',function(){setPin(state,null);});
          c.chart.on('datazoom',function(e){
            var range=e.batch?e.batch[0]:e;
            if(!state.slider||!finite(range.start)||!finite(range.end))return;
            if(range.start===state.start&&range.end===state.end)return;
            state.start=range.start;state.end=range.end;sliderUI(state);drawLabels(state);
          });
        }
        var scale={ns:1e9,us:1e6,ms:1e3,s:1}[unit]||1;
        c.chart.__rangeSource = {
          origin:state.origin/state.scale,
          pixel:function(sec) {return c.chart.convertToPixel({xAxisIndex:0},sec);},
          seconds:function(x) {return c.chart.convertFromPixel({xAxisIndex:0},x);},
          lines:function(a,b) {
            var selected=state.points.filter(function(p){var t=(p.time-state.origin)/state.scale;return t>=a && t<=b;});
            return c.drawable.map(function(item){return rangeStats(item.key,state.descriptors[item.key],state.descriptors,selected);});
          }
        };
        window.PerfCharts.renderMetric(c.chart, {
          zoom: history, live: !history,
          xAxis: {type:'value',splitLine:{show:false},name:state.timeLabel,nameTextStyle:{fontSize:10},axisLabel:{fontSize:10,formatter:fmt},min:points.length?(points[0].time-origin)/scale:0,max:points.length>1?(points[points.length-1].time-origin)/scale:(points.length?(points[0].time-origin)/scale:0)+1},
          yAxis: {type:'value',name:c.title==='系统内存'?'':c.unit,nameLocation:'middle',nameGap:36,min:0,axisLabel:{fontSize:10,formatter:c.title==='系统内存'?memoryText:undefined}},
          series: drawable.flatMap(function(item){var m=descriptors[item.key];var line={
            id:item.key,name:metricName(item.key,m,descriptors),
            valueFormatter:isFpsUnit(m.unit)?formatFps:diskRate(item.key)?function(v){return formatDiskRate(v)+' '+c.unit;}:systemMemory(m)?memoryText:undefined,
            showSymbol:observedCounts[item.key]===1,symbolSize:6,
            color:item.color,
            data:data(points,item.key,origin,unit).map(function(row){return [row[0],finite(row[1])?row[1]/factor(m,item.key):null];})
          };
            if(displayUnit(m,item.key)==='KB/s'){
              if(item.key==='network.process_rx_bytes'||item.key==='net_down_delta')line.rateDirection='下行';
              if(item.key==='network.process_tx_bytes'||item.key==='net_up_delta')line.rateDirection='上行';
            }
            return [line];
          })
        }, {replaceMerge:['series']});
        if(!c.chart.getWidth || c.chart.getWidth()!==c.plot.clientWidth || c.chart.getHeight()!==c.plot.clientHeight)c.chart.resize();
      }
      if(c.inView===false)c.pendingDraw=drawCard;
      else drawCard();
    });
    state.networkObservations=networkObservations||[];
    if(history){zoom(state,state.start,state.end);drawWave(state);}else drawLabels(state);
    if(state.pinTime!=null)setPin(state,state.pinTime);
    window.PerfCharts.enableLink(state.group);
  }
  if(window.addEventListener)window.addEventListener('resize',function(){owners.forEach(function(state){drawWave(state);setPin(state,state.pinTime);drawLabels(state);});});
  if(window.addEventListener)window.addEventListener('keydown',function(e){if(e.key==='Escape')owners.forEach(function(s){if(s.pinTime!==null)setPin(s,null);});});
  window.PerfPlatformCards={displayText:displayText,displayUnit:displayUnit,factor:factor,metricView:metricView,viewGroups:viewGroups,labelRows:labelRows,iosChartData:iosChartData,keys:keys,requestKeys:requestKeys,render:render,dispose:dispose,data:data,summaryItems:summaryItems,overviewItems:overviewItems,metricName:metricName};
})();
// One projection for historical rows and embedded offline samples. Legacy
// auxiliary envelopes are handled here, never by individual report pages.
(function () {
  function eventSamples(row) {
    var p=row.payload||{};
    return row.event==='sample_batch'||(row.event==='diagnostic'&&p.kind==='ios_temperature_point_v1') ? p.samples||[] : [];
  }
  function waitingForGameFrame(key, metric) {
    return key==='fps' && metric.source==='RenderService.wagame_buffer' &&
      metric.value===null && metric.reason_code==='waiting_for_window';
  }
  function fromSamples(samples, meta) {
    var descriptors={}, signatures={}, changed=[];
    var templates=meta && meta.chart_metric_templates, templateSignatures=[];
    var points=samples.map(function(s){var values={},weights={},mode=s.observation_mode;Object.keys(s.metrics).forEach(function(k){
      var m=s.metrics[k], templateIndex=null;
      if(templates && Array.isArray(m)){
        templateIndex=m[0];
        m=s.metrics[k]=Object.assign({},templates[templateIndex],m[1]);
      }
      var targetInstance=s.target && s.target.recording_process_instance,signatureMetric=m;
      // Older recordings polled an independent frame reader on every resource round.
      if(waitingForGameFrame(k,m)){mode='metric_update';return;}
      if(typeof targetInstance==='string' && targetInstance &&
         ['wechat_host_process','wechat_host_process_unattributed','wechat_render_subprocess','wechat_process_unattributed'].includes(m.scope)){
        signatureMetric=Object.assign({},m,{scope:[m.scope.startsWith('wechat_host')?'wechat_host':'wechat_child',targetInstance]});
        if(descriptors[k] && (descriptors[k].attribution_varied || descriptors[k].scope!==m.scope))
          m=Object.assign({},m,{attribution_varied:true});
      }
      var shared=templateIndex!==null && signatureMetric===m;
      var sig=shared && templateSignatures[templateIndex];
      if(!sig){
        sig=window.PerfCharts.metricSignature(signatureMetric,k)+'|'+JSON.stringify(m.view||null);
        if(shared)templateSignatures[templateIndex]=sig;
      }
      if(signatures[k]&&signatures[k]!==sig&&changed.indexOf(k)<0)changed.push(k);
      signatures[k]=sig;descriptors[k]=m;values[k]=m.value;
      if(m.aggregation&&typeof m.aggregation.weight==='number'&&isFinite(m.aggregation.weight)&&m.aggregation.weight>0)weights[k]=m.aggregation.weight;
    });var point={time:s.source_timestamp.value,values:values,observation_mode:mode,observation_source:s.observation_source};
      if(Array.isArray(s.frame_intervals_ns))point.frame_intervals_ns=s.frame_intervals_ns;
      else if(s.payload&&Array.isArray(s.payload.frame_intervals_ns))point.frame_intervals_ns=s.payload.frame_intervals_ns;
      else if(meta && meta.platform==='harmonyos' && meta.execution==='device_capture') {
        // Earlier SmartPerf reports already contain the original per-round list.
        var old=s.metrics.frame_intervals_ns;
        if(old&&old.source==='SP_daemon.fpsJitters'&&old.unit==='ns'&&!old.reason_code&&
           Array.isArray(old.value)&&old.value.length&&typeof old.raw==='string'&&
           old.value.every(function(ns){return Number.isSafeInteger(ns)&&ns>0;})&&
           old.value.join(';;')===old.raw)point.frame_intervals_ns=old.value;
      }
      if(Object.keys(weights).length)point.weights=weights;return point;});
    if(samples.some(function(s){return !!s.observation_source;}))points.sort(function(a,b){return a.time-b.time;});
    return {samples:samples,descriptors:descriptors,points:points,changed:changed,
      origin:points.length?points[0].time:0,unit:samples.length?samples[0].source_timestamp.unit:null};
  }
  function fromRows(rows) {
    var samples=[],end=null,network=[];
    rows.forEach(function(r){eventSamples(r).forEach(function(s){samples.push(s);});
      if(r.event==='session_end')end=r.payload;
      if(r.event==='diagnostic'&&r.payload&&r.payload.kind==='ios_network_state_v1')network.push(r.payload.observation);});
    return Object.assign(fromSamples(samples,rows[0]),{end:end,networkObservations:network});
  }
  function fromLive(status) {
    return {descriptors:status.platform_latest||{},points:window.PerfCharts.recentLivePoints(status.platform_series||[],'time',status.platform_time_unit),
      origin:status.platform_origin||0,unit:status.platform_time_unit,changed:status.platform_changed_metrics||[]};
  }
  window.PerfReportModel={fromSamples:fromSamples,fromRows:fromRows,fromLive:fromLive,eventSamples:eventSamples,waitingForGameFrame:waitingForGameFrame};
})();
// Candidate snapshots are explicit observations, never automatic game ownership.
(function () {
  function detail(observation) {
    if (!observation) return 'CPU/内存未取得有效观测';
    var metrics=observation.metrics||{};
    function value(key,label) {
      var m=metrics[key]||{};
      return label+' '+(typeof m.value==='number'&&isFinite(m.value) ? m.value+' '+(m.unit||'单位未确认') : '暂无数据（'+(m.reason_code||observation.reason||'未返回')+'）');
    }
    var memory=metrics.mem_rss_kb ? value('mem_rss_kb','RSS 内存') : value('mem_pss_kb','PSS 内存');
    return value('cpu_process_pct','CPU')+' · '+memory+
      ' · '+(observation.observed_host_utc ? '主机读取完成 '+observation.observed_host_utc : '源时间戳 '+(observation.source_timestamp_ms==null?'未提供':observation.source_timestamp_ms)+' ms（时钟未对齐）');
  }
  function state(s) {
    var continuous=s.platform_capture_route==='ios_continuous';
    var manualApp=s.platform_capture_route==='app_recording';
    var ios=s.platform_capture_route==='ios_stream'||s.platform_capture_route==='ios_graphics'||s.platform_capture_route==='ios_combined'||s.platform_capture_route==='ios_network'||s.platform_capture_route==='ios_app_frames'||continuous;
    var owned=s.platform_capture_route==='controlled_app_owned_n60';
    var app=s.platform_capture_route==='ordinary_app_window'||ios||owned||manualApp;
    if(s.platform_capture_route!=='finite_stream_probe'&&!app)return null;
    var count=s.platform_samples||0;
    var plan=s.platform_capture_window||{}, total=app?(plan.rounds||(ios?3:30)):5;
    var timed=plan.mode==='duration';
    var title=continuous||manualApp?'多指标连续采集':timed?'受控连续采集':owned?'受控采集':app?'应用短测':'5轮验证', progress=count+'/'+total;
    if(plan.mode==='manual'){
      var saved='已保存 '+count+' 个样本';
      if(s.platform_failure_reason)return title+'失败 · '+saved+' · '+s.platform_failure_reason;
      if(s.phase==='saving')return '正在停止并保存 · '+saved;
      if(s.running)return title+'中 · '+saved+' · 点击停止结束采集';
      return title+(s.platform_terminal_status==='complete'||s.platform_terminal_status==='cancelled'?'已停止':'收尾中')+' · '+saved;
    }
    if(timed){
      var suffix='已保存 '+count+' 个样本 · '+plan.duration_s+'秒采集窗口，上限'+total+'点';
      if(s.running)return title+'中 · '+suffix+'；准备和归档另计';
      if(s.platform_failure_reason)return title+'失败 · '+suffix+' · '+s.platform_failure_reason;
      return title+(s.platform_terminal_status==='complete'?'已结束':s.platform_terminal_status==='cancelled'?'已停止':'收尾中')+' · '+suffix;
    }
    if(s.running)return title+'进度 '+progress+' · '+(count?'正在接收样本':'等待首个有效样本')+'；采集命令超时上限'+(app?(plan.timeout_s||45):25)+'秒，目标预检另计';
    if(s.platform_failure_reason)return title+'失败 · '+progress+' · '+s.platform_failure_reason;
    if(s.platform_terminal_status==='complete')return title+'已自动结束 · 已保存 '+progress+' 个样本';
    if(s.platform_terminal_status==='cancelled')return title+'已取消 · 已保存 '+progress+' 个样本';
    return title+'收尾中 · 已保存 '+progress+' 个样本';
  }
  window.PerfProcessObservation={detail:detail,state:state};
})();
// Shared raw-observation audit. No Android formulas, silent filtering or unit guessing.
(function () {
  function finite(v) { return typeof v === 'number' && isFinite(v); }
  function statistics(samples) {
    var metrics={};
    samples.forEach(function(s){Object.keys(s.metrics||{}).forEach(function(key){
      var m=s.metrics[key], sig=window.PerfCharts.metricSignature(m,key);
      var row=metrics[key];
      if(!row)row=metrics[key]={key:key,unit:m.unit,scope:m.scope,source:m.source,signature:sig,comparable:true,numeric:0,zero:0,suspect:0,unverified:0,min:null,max:null,mean:null};
      if(row.signature!==sig)row.comparable=false;
      var value=m.value, quality=typeof m.quality==='object'&&m.quality?m.quality.status:m.quality;
      if(quality==='suspect'||quality==='invalid')row.suspect++;
      if(m.semantic_status!=='verified')row.unverified++;
      if(!finite(value))return;
      row.numeric++;if(value===0)row.zero++;
      row.min=row.min===null?value:Math.min(row.min,value);row.max=row.max===null?value:Math.max(row.max,value);
      row.mean=row.mean===null?value:row.mean*((row.numeric-1)/row.numeric)+value/row.numeric;
    });});
    return Object.keys(metrics).map(function(key){
      var r=metrics[key];
      r.total=samples.filter(function(s){
        var metric=(s.metrics||{})[key];
        return metric ? !window.PerfReportModel.waitingForGameFrame(key,metric) : s.observation_mode!=='metric_update';
      }).length;
      r.missing=r.total-r.numeric;return r;
    });
  }
  function render(root,samples) {
    root.textContent='';var details=document.createElement('details');details.className='platform-observation-audit';
    var heading=document.createElement('summary');heading.textContent='原始观测统计与质量 · '+samples.length+' 个样本';details.appendChild(heading);
    var note=document.createElement('p');note.textContent='每项按自己的观测计算原始均值/最小/最大；其它来源未采该项不计缺失。包含0和可疑值，不补点、不修值、不套用Android统计。作用域和语义未验证时，这些数值不代表有效性能结论。';details.appendChild(note);
    var wrap=document.createElement('div');wrap.style.overflowX='auto';var table=document.createElement('table');table.className='platform-audit-table';
    var header=document.createElement('tr');['指标','单位 / 范围','数值 / 缺失 / 零值','原始均值 / 最小 / 最大','质量说明'].forEach(function(t){var e=document.createElement('th');e.textContent=t;header.appendChild(e);});table.appendChild(header);
    function number(v){return finite(v)?Number(v.toPrecision(7)).toString():'—';}
    statistics(samples).forEach(function(r){var flags=[];
      if(!r.comparable)flags.push('口径变化，禁止混合统计');
      if(r.unverified)flags.push('语义未验证 '+r.unverified);
      if(r.suspect)flags.push('可疑/无效标记 '+r.suspect+'（原值保留）');
      if(r.numeric&&r.zero===r.numeric)flags.push('数值全部为0，需核实来源');
      if(!r.unit||r.unit==='unknown')flags.push('单位未确认');
      var tr=document.createElement('tr'), show=r.comparable&&r.unit&&r.unit!=='unknown';
      var format=window.PerfCharts.isFpsUnit(r.unit)?window.PerfCharts.formatFps:number;
      [r.key,(r.unit||'未声明')+' / '+(r.scope||'未声明'),r.numeric+' / '+r.missing+' / '+r.zero,show?[r.mean,r.min,r.max].map(format).join(' / '):'—',flags.join('；')||'未收到额外质量标记'].forEach(function(t){var td=document.createElement('td');td.textContent=t;tr.appendChild(td);});table.appendChild(tr);
    });wrap.appendChild(table);details.appendChild(wrap);root.appendChild(details);
  }
  window.PerfPlatformSummary={statistics:statistics,render:render};
})();


/* Network indicators: observations only, never an interactive radio switch. */
(function () {
  'use strict';
  var icons = {
    wifi: '<circle cx="12" cy="19" r="1.5" fill="currentColor" stroke="none"/><path class="net-arc net-arc-1" d="M8.8 15.3a5 5 0 0 1 6.4 0"/><path class="net-arc net-arc-2" d="M5.7 11.7a9.7 9.7 0 0 1 12.6 0"/><path class="net-arc net-arc-3" d="M2.8 8a14.2 14.2 0 0 1 18.4 0"/>',
    cellular: '<path class="net-arrow-down" d="M8 4v16l-4-4"/><path class="net-arrow-up" d="M16 20V4l4 4"/>',
    unknown: '<circle cx="12" cy="12" r="7" stroke-dasharray="2 3"/>'
  };
  function normalize(value) {
    if (!value || typeof value !== 'object') return {kind:'unknown',active:false,label:'网络未获取'};
    var raw = value.state || value.default_transport || value.display_label || '';
    if (['wifi','wifi_associated','wifi_link_active','Wi-Fi 已连接','Wi-Fi 链路已连接'].indexOf(raw)>=0)
      return {kind:'wifi',active:true,label:'Wi-Fi'};
    if (['wifi_not_associated','wifi_link_inactive','Wi-Fi 未连接','Wi-Fi 链路未连接'].indexOf(raw)>=0)
      return {kind:'wifi',active:false,label:'Wi-Fi 未连接'};
    if (['cellular','mobile','蜂窝网络','移动网络'].indexOf(raw)>=0)
      return {kind:'cellular',active:true,label:'移动网络'};
    return {kind:'unknown',active:false,label:'网络未获取'};
  }
  function glyph(kind) {
    return '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'+(icons[kind]||icons.unknown)+'</svg>';
  }
  function update(root, value, animate) {
    if (!root) return;
    var state=normalize(value), key=state.kind+':'+state.active;
    if (root.dataset.networkKey===key) return;
    var previous=root.dataset.networkKey;
    root.dataset.networkKey=key;
    root.className='network-status';
    root.setAttribute('role','status');
    root.setAttribute('aria-label','网络：'+state.label);
    var badge=document.createElement('span');
    badge.className='network-symbol network-'+state.kind+(state.active?' is-active':' is-inactive');
    if(previous && animate!==false)badge.className+=' network-transition';
    badge.innerHTML=glyph(state.kind);
    var label=document.createElement('span');label.textContent=state.label;
    root.replaceChildren(badge,label);
  }
  function changes(observations) {
    var previous=null, result=[];
    (observations||[]).forEach(function(o){
      if(!o || o.availability!=='supported' || !['wifi','cellular'].includes(o.state) || !Number.isFinite(o.observed_host_perf_ns))return;
      if(previous && previous.state!==o.state)result.push({time:o.observed_host_perf_ns,state:o.state,from:previous.state});
      previous=o;
    });return result;
  }
  function timeline(root, observations, points, origin, unit, start, end) {
    root.replaceChildren();root.hidden=true;
    if(unit!=='ns' || !points.length)return;
    var first=points[0].time,last=points[points.length-1].time;
    var lo=first+(last-first)*start/100,hi=first+(last-first)*end/100;
    if(!(hi>lo))return;
    changes(observations).forEach(function(change){
      if(change.time<lo || change.time>hi)return;
      var marker=document.createElement('span'),label=normalize({state:change.state}).label;
      marker.className='network-change-marker network-symbol is-active';marker.tabIndex=0;
      marker.style.left=((change.time-lo)/(hi-lo)*100)+'%';
      marker.innerHTML=glyph(change.state);
      marker.title=((change.time-origin)/1e9).toFixed(1)+' 秒：'+normalize({state:change.from}).label+' → '+label+'（首次观测到变化）';
      marker.setAttribute('aria-label',marker.title);root.appendChild(marker);root.hidden=false;
    });
  }
  function reportDevice(device, observations) {
    if (!observations || !observations.length) return device;
    var network=(device||{}).network_state;
    observations.forEach(function(o) {
      if (!o) return;
      var state=o.state;
      if (state==='unknown' && o.observed_host_perf_ns!=null &&
          (o.basis==='cellular_traffic_with_wifi_unassociated' ||
           ['wifi_link_inactive','wifi_not_associated'].includes(o.reason))) {
        if (network && network.state==='cellular') return;
        state='wifi_not_associated';
      }
      if (state==='wifi' || state==='cellular' || state==='wifi_not_associated' || !network)
        network={state:state};
    });
    return Object.assign({},device,{network_state:network});
  }
  window.PerfNetworkStatus={normalize:normalize,glyph:glyph,update:update,changes:changes,timeline:timeline,reportDevice:reportDevice};
})();
