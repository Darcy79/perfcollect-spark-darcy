/**
 * report.js — PerfCollect 历史看板页面业务逻辑
 * 依赖 echarts.min.js 与 app.js 先加载。
 */
(function () {
  if (window.PerfHistorySession) window.PerfHistorySession.then(function (session) {
    if (!session || !session.managed) return;
    var back = document.querySelector('#status-bar a[href="/"]');
    if (back) back.closest('#status-bar').remove();
  }).catch(function () {});
  var charts = { fps: null, frametime: null, cpu: null, mem: null, net: null, temp: null };
  var selected = null;
  var allRuns = [];
  var lastRunsSig = null;   // 历史列表变化签名（v36：无变化时不重建 DOM，避免每 5s 轮询闪动）
  var loadingSeq = 0;       // 报告加载序号：连续快速切换时，慢响应回来不再覆盖新报告
  // v49（需求 C）：对比选择状态——最多选 2 条，按选中先后顺序存放（不自动排序，面板内再按 mtime 排）
  var compareSel = [];
  var platformLabels = {android: 'Android', ios: 'iOS', harmonyos: 'HarmonyOS'};
  window.PerfSelect.mount(document.getElementById('filter-platform'), '系统筛选');
  var compareSeq = 0;       // 对比加载序号：快速切换时丢弃慢响应（同 loadingSeq）
  // 报告区加载状态（v38 "加载完再显示"：切换期间报告区显示加载文字，渲染完成后一次性显示）
  var PH_LOADING = '⏳ 正在加载报告…';
  var PH_DEFAULT = '← 左侧选择一条采集记录查看报告';

  function setPlaceholder(text, show) {
    var el = document.getElementById('report-placeholder');
    el.textContent = text;
    el.style.display = show ? 'flex' : 'none';
  }

  // v49（需求 A）：秒 → 时长文本。≥1h 用 H:MM:SS，<1h 用 MM:SS；无/异常显示 00:00
  function fmtDuration(sec) {
    var s = (typeof sec === 'number' && isFinite(sec) && sec >= 0) ? Math.floor(sec) : 0;
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
    function p(n) { return (n < 10 ? '0' : '') + n; }
    if (h > 0) return h + ':' + p(m) + ':' + p(ss);
    return p(m) + ':' + p(ss);
  }

  // v48（UI优化 3.4）：深色 toast（右下 2.5s 自消）——失败类提示不再用 alert 打断操作流
  function toast(msg, type) {
    var box = document.getElementById('pd-toast');
    if (!box) return;
    var item = document.createElement('div');
    item.className = 'pd-toast-item' + (type === 'err' ? ' err' : type === 'ok' ? ' ok' : '');
    item.textContent = msg;   // textContent 免疫注入（消息可能含服务端错误详情）
    box.appendChild(item);
    setTimeout(function () { if (item.parentNode) item.parentNode.removeChild(item); }, 2500);
    while (box.children.length > 3) box.removeChild(box.firstChild);   // 最多同屏 3 条
  }

  var deletingReport = false;
  var runsRequest = 0;

  function loadRuns() {
    if (deletingReport) return Promise.resolve();
    var request = ++runsRequest;
    return fetch('/api/runs').then(function (r) { return r.json(); }).then(function (runs) {
      if (request !== runsRequest || deletingReport) return;
      var next = runs || [];
      // 变化检测（v36）：按 name+points+size+mtime+remark 组签名，无变化直接跳过
      // 重建——保留滚动位置与选中态，历史列表真正"无感刷新"
      var sig = next.map(function (x) {
        return x.name + '|' + x.points + '|' + x.size_kb + '|' + x.mtime + '|' + (x.remark || '') + '|' + x.platform + '|' + !!x.is_recording;
      }).join('\n');
      if (sig === lastRunsSig) return;
      var isFirst = lastRunsSig === null;
      lastRunsSig = sig;
      // v48（UI优化 2.4）：非首载且记录数增多 → 顶部胶囊提示"有 N 条新记录"
      if (!isFirst && next.length > allRuns.length) {
        var pill = document.getElementById('new-runs-pill');
        if (pill) {
          pill.textContent = '有 ' + (next.length - allRuns.length) + ' 条新记录 ↑';
          pill.style.display = 'block';
          clearTimeout(loadRuns._pillTimer);
          loadRuns._pillTimer = setTimeout(function () { pill.style.display = 'none'; }, 8000);
        }
      }
      allRuns = next;
      renderRuns(isFirst);
      if(isFirst && !selected && !location.hash.match(/^#name=/)){
        var recent=next.find(function(run){return !run.is_recording;});
        if(recent)selectRun(recent.name);
      }
    }).catch(function () {});
  }

  // 按关键词（备注/文件名）与日期范围过滤，然后渲染列表
  function renderRuns(animate) {
    var kw = document.getElementById('filter-keyword').value.trim().toLowerCase();
    var startDate = document.getElementById('filter-start').value;   // "2026-08-12" 或 ""
    var endDate = document.getElementById('filter-end').value;

    var platformFilter = document.getElementById("filter-platform").value;
    var filtered = allRuns.filter(function (r) {
      if (platformFilter && (r.platform || "unknown") !== platformFilter) return false;
      if (kw) {
        var hit = (r.name || '').toLowerCase().indexOf(kw) >= 0 ||
                  (r.remark || '').toLowerCase().indexOf(kw) >= 0;
        if (!hit) return false;
      }
      if (startDate || endDate) {
        // 取 mtime 的日期部分 "YYYY-MM-DD"，字典序即时间序，字符串比较零坑
        var d = (r.mtime || '').slice(0, 10);
        if (d.length === 10) {
          if (startDate && d < startDate) return false;
          if (endDate && d > endDate) return false;
        }
      }
      return true;
    });

    var box = document.getElementById('runs');
    box.innerHTML = '';
    if (!filtered.length) {
      box.innerHTML = allRuns.length
        ? '<div class="empty">无匹配记录</div>'
        : '<div class="empty">暂无采集记录</div>';
      return;
    }
    filtered.forEach(function (run,index) {
      // v48（UI优化 1.5）：备注去重——有备注时标题只显示备注（文件名已在 ✎ 悬停可见），
      // 去掉原来"备注 (文件名)" + 单独"📝 备注"的两处重复，列表项从 3 行减到 2 行。
      // 全部 createElement + textContent 构建（备注来自用户输入，免疫注入）。
      var el = document.createElement('div');
      el.className = 'run-item' + (selected === run.name ? ' active' : '');
      if(animate===true){el.classList.add('run-reveal');el.style.animationDelay=Math.min(index,12)*28+'ms';}
      var nameRow = document.createElement('div');
      nameRow.className = 'run-name';
      var title = document.createElement('span');
      title.textContent = run.remark || run.name;
      title.title = run.name;   // 悬停看文件名
      nameRow.appendChild(title);
      // v48（UI优化 4.1）：打开自包含报告（新窗口 /api/raw，可分享/存档）
      var htmlName = run.name.replace(/\.jsonl$/, '.html');
      var openBtn = document.createElement('span');
      openBtn.className = 'open-report-btn';
      openBtn.title = '新窗口打开自包含报告（可分享）';
      openBtn.textContent = '📄';
      openBtn.onclick = function (e) {
        e.stopPropagation();
        window.open('/api/raw?name=' + encodeURIComponent(htmlName), '_blank');
      };
      if (run.format !== 'perfcollect-platform-v1') nameRow.appendChild(openBtn);
      var renameBtn = document.createElement('span');
      renameBtn.className = 'rename-btn';
      renameBtn.title = '重命名/添加备注';
      renameBtn.textContent = '✎';
      renameBtn.onclick = function (e) {
        e.stopPropagation();
        startInlineRename(run.name, run.remark, title, renameBtn);   // v52：内联编辑
      };
      nameRow.appendChild(renameBtn);
      // v49（需求 C）：对比选择入口——☑ 图标，stopPropagation 避免触发 selectRun
      var cmpBtn = document.createElement('span');
      cmpBtn.className = 'compare-btn' + (compareSel.indexOf(run.name) >= 0 ? ' on' : '');
      cmpBtn.title = '选择加入对比（最多 2 条）';
      cmpBtn.textContent = compareSel.indexOf(run.name) >= 0 ? '☑' : '☐';
      cmpBtn.onclick = function (e) {
        e.stopPropagation();
        toggleCompare(run.name);
      };
      nameRow.appendChild(cmpBtn);
      el.appendChild(nameRow);
      var metaRow = document.createElement('div');
      metaRow.className = 'run-meta';
      metaRow.textContent = (platformLabels[run.platform] || '旧报告 · 平台信息未记录') + ' · ' + run.mtime + ' · ' + run.points + ' 点 · ' + run.size_kb + ' KB';
      el.appendChild(metaRow);
      el.dataset.name = run.name;
      if (!run.is_recording) {
        var trash = document.createElement('button');
        trash.type = 'button';
        trash.className = 'run-trash';
        trash.title = '删除报告';
        trash.setAttribute('aria-label', '删除报告 ' + (run.remark || run.name));
        trash.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path class="trash-lid" d="M4 6h16M9 6V4h6v2"/><path d="m6 9 1 11h10l1-11M10 11v6m4-6v6"/></svg>';
        trash.onclick = function (event) {
          event.stopPropagation();
          deleteRun(run, el);
        };
        el.appendChild(trash);
      }
      el.onclick = function () { selectRun(run.name); };
      box.appendChild(el);
    });
  }

  var deleteDialog = document.getElementById('delete-report-dialog');
  async function dismissDeleteDialog(value) {
    if (!deleteDialog.open || deleteDialog.classList.contains('closing')) return;
    // Capture the current frame so a quick cancel can reverse a partial entrance.
    var style = getComputedStyle(deleteDialog);
    deleteDialog.style.setProperty('--exit-opacity', style.opacity);
    deleteDialog.style.setProperty('--exit-transform', style.transform);
    deleteDialog.style.setProperty('--backdrop-opacity', getComputedStyle(deleteDialog, '::backdrop').opacity);
    deleteDialog.classList.add('closing');
    var exit = deleteDialog.getAnimations().find(function (anim) { return anim.animationName === 'delete-confirm-out'; });
    if (exit) await exit.finished.catch(function () {});
    deleteDialog.close(value);
    deleteDialog.classList.remove('closing');
  }
  deleteDialog.querySelector('form').addEventListener('submit', function (event) {
    event.preventDefault();
    dismissDeleteDialog(event.submitter ? event.submitter.value : 'cancel');
  });
  deleteDialog.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    dismissDeleteDialog('cancel');
  });
  deleteDialog.addEventListener('cancel', function (event) {
    event.preventDefault();
    dismissDeleteDialog('cancel');
  });

  async function deleteRun(run, el) {
    if (deletingReport) return;
    deletingReport = true;
    ++runsRequest;
    try {
      document.getElementById('delete-report-name').textContent = run.remark || run.name;
      deleteDialog.returnValue = 'cancel';
      deleteDialog.showModal();
      await new Promise(function (resolve) { deleteDialog.addEventListener('close', resolve, {once:true}); });
      if (deleteDialog.returnValue !== 'delete') return;
      var response = await fetch('/api/delete-report?name=' + encodeURIComponent(run.name), {method:'POST'});
      var result = await response.json();
      if (!response.ok || !result.ok) throw new Error(result.error || '删除失败');
      toast('报告已删除', 'ok');
      if (el.isConnected && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        await el.animate([{opacity:1,transform:'translateX(0)'},{opacity:0,transform:'translateX(-100%)'}],
                         {duration:180,easing:'ease-in',fill:'forwards'}).finished.catch(function () {});
      }
      var visible = Array.from(document.querySelectorAll('#runs .run-item'), function (row) { return row.dataset.name; });
      var index = visible.indexOf(run.name);
      var following = index < 0 ? [] : visible.slice(index + 1);
      allRuns = allRuns.filter(function (row) { return row.name !== run.name; });
      if (compareSel.includes(run.name)) {
        ++compareSeq;
        compareSel = compareSel.filter(function (name) { return name !== run.name; });
        document.getElementById('compare-panel').style.display = 'none';
      }
      if (selected === run.name) {
        var next = following[0] || visible[index - 1];
        if (next) selectRun(next);
        else {
          selected = null;
          ++loadingSeq;
          var platform = document.getElementById('platform-report');
          var cards = platform.querySelector('.platform-metric-grid');
          if (cards) window.PerfPlatformCards.dispose(cards);
          platform.style.display = document.getElementById('report-body').style.display = 'none';
          setPlaceholder(PH_DEFAULT, true);
        }
        if (location.hash) history.replaceState(null, '', location.pathname + location.search +
          (next ? '#name=' + encodeURIComponent(next) : ''));
      }
      renderRuns();
      var arrivals = new Set(following);
      var delayIndex = 0;
      document.querySelectorAll('#runs .run-item').forEach(function (row) {
        if (arrivals.has(row.dataset.name)) {
          row.classList.add('run-reveal');
          row.style.animationDelay = Math.min(delayIndex++, 12) * 28 + 'ms';
        }
      });
    } catch (error) { toast(error.message || '删除失败', 'err'); }
    finally { deletingReport = false; }
  }

  // v52（需求 A）：重命名内联化——✎ 点后标题原地变输入框，不再弹原生 prompt。
  // 回车=提交（走原 /api/rename）、Esc/blur=取消恢复原样；编辑中隐藏 ✎ 防重复触发。
  function renameDefault(name, current) {
    return current || name.replace(/^.*\//, '').replace(/\.jsonl$/, '');
  }

  function startInlineRename(name, current, titleSpan, renameBtn) {
    if (!titleSpan || titleSpan.parentNode === null) return;
    var input = document.createElement('input');
    input.className = 'run-rename-input';
    input.type = 'text';
    input.value = renameDefault(name, current);   // value 用 DOM property 赋值（安全）
    input.spellcheck = false;
    var committing = false;   // 提交中置位，避免提交触发 blur 时误取消

    // 编辑中隐藏 ✎（防再触发）；☑/📄 保留可点但各自 stopPropagation 不受影响
    renameBtn.style.display = 'none';

    function cancel() {
      renameBtn.style.display = '';
      if (input.parentNode) input.parentNode.replaceChild(titleSpan, input);
    }
    function submit() {
      if (committing) return;
      var newname = input.value;
      if (newname === renameDefault(name, current) || (newname === '' && !current)) {
        cancel();
        return;
      }
      committing = true;
      fetch('/api/rename?name=' + encodeURIComponent(name) +
            '&newname=' + encodeURIComponent(newname), { method: 'POST' })
        .then(function (r) {
          return r.json().then(function (body) { return {status: r.status, body: body}; });
        })
        .then(function (reply) {
          var res = reply.body;
          if (reply.status === 200 && res && res.ok) {
            var renamed = res.name || name;
            var wasSelected = selected === name;
            compareSel = compareSel.map(function (item) { return item === name ? renamed : item; });
            if (wasSelected) selected = renamed;
            loadRuns().then(function () {
              if (compareSel.length === 2) renderCompare();
              if (wasSelected) selectRun(renamed);
            });
            return;
          }
          toast('重命名失败: ' + (res && res.error || 'HTTP ' + reply.status), 'err');
          cancel();
        })
        .catch(function () { toast('重命名失败', 'err'); cancel(); });
    }

    input.addEventListener('keydown', function (e) {
      e.stopPropagation();
      if (e.key === 'Enter') { e.preventDefault(); submit(); }
      else if (e.key === 'Escape') { e.preventDefault(); cancel(); }
    });
    input.addEventListener('blur', function () { if (!committing) cancel(); });
    input.addEventListener('click', function (e) { e.stopPropagation(); });   // 不触发 selectRun

    titleSpan.parentNode.replaceChild(input, titleSpan);
    input.focus();
    input.select();   // 全选，方便直接覆盖
  }

  function revealReport(root, seq) {
    void root.offsetWidth;
    requestAnimationFrame(function () {
      if (seq !== loadingSeq) return;
      root.classList.remove('report-entering');
      root.classList.add('report-reveal');
    });
  }

  function selectRun(name) {
    selected = name;
    // v36 修复：loadRuns 有签名检测（无变化直接 return），点击记录后列表高亮不会
    // 更新 → 这里直接重绘列表（数据未变，仅 selected 高亮变化），避免"点了没反应"
    if (allRuns.length) renderRuns();
    // v38 "加载完再显示"：点击立即隐藏旧报告，报告区显示加载文字；
    // fetch + 渲染全部完成后一次性显示新报告（无覆盖层、无叠加、无位置漂移）。
    // 连续快速切换时用 loadingSeq 丢弃慢响应，避免旧数据覆盖新报告。
    var seq = ++loadingSeq;
    // 切报告先隐藏旧内容；新报告的图表完成渲染后，主体与时间条一起渐入。
    var gsPrev = document.getElementById('global-slider-wrap');
    if (gsPrev) gsPrev.classList.remove('slider-show');
    var bodyEl = document.getElementById('report-body');
    bodyEl.classList.remove('report-reveal');
    bodyEl.classList.add('report-entering');
    bodyEl.style.display = 'none';
    var hiddenPlatform = document.getElementById('platform-report');
    var hiddenCards = hiddenPlatform.querySelector('.platform-metric-grid');
    if (hiddenCards) window.PerfPlatformCards.dispose(hiddenCards);
    hiddenPlatform.style.display = 'none';
    hiddenPlatform.classList.remove('report-reveal');
    hiddenPlatform.classList.add('report-entering');
    var labelEl = document.getElementById('report-label-timeline');
    if (labelEl) {
      labelEl.classList.remove('label-reveal');
      labelEl.classList.add('label-pending');
    }
    setPlaceholder(PH_LOADING, true);
    fetchChartRows(name)
      .then(function (rows) {
        if (seq !== loadingSeq) return;   // 已有更新的加载，丢弃慢响应
        // 业务层错误：服务端返回 {"error": ...}（bad name/路径/文件缺失等），单独提示
        if (rows && !Array.isArray(rows) && rows.error) {
          setPlaceholder(PH_DEFAULT, true);
          toast('读取失败: ' + rows.error, 'err');   // v48（3.4）
          return;
        }
        if (!Array.isArray(rows) || !rows.length) {
          setPlaceholder(PH_DEFAULT, true);
          toast('读取失败或文件为空', 'err');   // v48（3.4）
          return;
        }
        var displayFormat = window.PerfFormats.report(rows[0]);
        if (!displayFormat) {
          setPlaceholder(PH_DEFAULT, true);
          toast('此报告格式尚无展示适配，请保留原始报告文件。', 'err');
          return;
        }
        if (displayFormat === 'perfcollect-platform-v1') {
          renderPlatformReport(rows, name);
          revealReport(hiddenPlatform, seq);
          setPlaceholder(PH_DEFAULT, false);
          return;
        }
        bodyEl.style.display = 'block';
        setPlaceholder(PH_DEFAULT, false);
        // v41：清洗 event 行（meta / target_switch，无 t_ms 无指标字段）并抽取核数，
        // 避免它们污染 x 轴类目与统计；核数供 CPU 图"进程占整机%"派生曲线使用。
        var prepared = window.PerfCharts.prepareRows(rows);
        var dataRows = prepared.rows;
        var cores = prepared.cores;
        var device = prepared.device;
        // v49（需求 A）：提前算一次 stats，供标题行"时长/点数"与 renderSummary 复用，避免重复计算
        var stats = window.PerfCharts.computeStats(dataRows);
        // 被测应用：从每行 target 提取（支持中途热切换显示分界）
        var targets = [];
        var lastT = null;
        dataRows.forEach(function (r) {
          if (r.target && r.target !== lastT) { targets.push({ pkg: r.target, t: r.t_ms }); lastT = r.target; }
        });
        var tdesc = '';
        if (targets.length) {
          tdesc = targets[0].pkg;
          for (var i = 1; i < targets.length; i++) {
            tdesc += ' → ' + targets[i].pkg + '(@' + Math.round(targets[i].t / 1000) + 's)';
          }
        }
        // v49（需求 A）：meta 重排——标题行 = 备注(或文件名) · 被测 · 时长 · N点；
        // 文件名降为灰字小行（仅文件名，去掉点数/核数——核数已由下方芯片行展示）。
        var metaEl = document.getElementById('report-meta');
        metaEl.textContent = '';   // 清空旧内容（含上次设备行）
        var remark = '';
        var matched = allRuns.filter(function (r) { return r.name === name; })[0];
        if (matched && matched.remark) remark = matched.remark;
        var shortName = name.replace(/^.*\//, '');   // 去掉日期目录前缀
        var primary = document.createElement('div');
        primary.className = 'meta-primary';
        var lead = document.createElement('b');
        lead.textContent = remark || shortName;
        primary.appendChild(lead);
        if (tdesc) {
          var tgt = document.createElement('span');
          tgt.textContent = ' · 被测 ' + tdesc;
          primary.appendChild(tgt);
        }
        // v49（需求 A）：时长 + 采样点跟在被测后面（次级浅色小字），不换行截断、允许自然折行
        var durSpan = document.createElement('span');
        durSpan.className = 'meta-sub';
        durSpan.textContent = ' · 时长 ' + fmtDuration(stats.durS);
        primary.appendChild(durSpan);
        var ptsSpan = document.createElement('span');
        ptsSpan.className = 'meta-sub';
        ptsSpan.textContent = ' · ' + stats.count + ' 点';
        primary.appendChild(ptsSpan);
        var secondary = document.createElement('div');
        secondary.className = 'meta-secondary';
        secondary.textContent = name + ' · 当前目录 ' +
          (name.indexOf('/') >= 0 ? name.slice(0, name.lastIndexOf('/')) : 'output');
        metaEl.appendChild(primary);
        metaEl.appendChild(secondary);
        // v47：设备信息分行分字段显示（原为扎堆一行）。全部用 createElement +
        // textContent 构建——设备字段来自真机（型号/芯片名），textContent 天然
        // 免疫 HTML 注入，无需转义；老数据无 device → deviceInfoLines 返回 []，不渲染。
        window.PerfCharts.appendDeviceInfo(metaEl,device,cores);
        appendReportActions(metaEl, name);
        if (!charts.fps) {
          charts.fps = window.PerfCharts.makeChart('chart-fps', 'report');
          charts.frametime = window.PerfCharts.makeChart('chart-frametime', 'report');
          charts.cpu = window.PerfCharts.makeChart('chart-cpu', 'report');
          charts.mem = window.PerfCharts.makeChart('chart-mem', 'report');
          charts.net = window.PerfCharts.makeChart('chart-net', 'report');
          charts.temp = window.PerfCharts.makeChart('chart-temp', 'report');
          window.PerfCharts.enableLink('report');   // 垂直线贯穿各模块
          window.PerfCharts.enableClickPin('report'); // 点击锁定贯穿线
        }
        window.PerfCharts.renderAll(charts, dataRows, { zoom: true });
        window.PerfCharts.updateStats(charts, dataRows, {history: true});
        window.PerfCharts.renderSummary('report-summary', stats);   // v49：复用上面算好的 stats
        // v61（2026-09-11 事故复盘）：数据完整度——本次缺了多少点、为什么缺、缺在哪一段；
        // 并在 FPS 图上用灰带标出缺数区间（空档位置的直观提示）
        var comp = window.PerfCharts.computeCompleteness(dataRows);
        window.PerfCharts.markCompleteness(charts, dataRows, comp, 'fps');
        // 实时看板保存的 Label：先清旧报告时间条，再异步加载当前报告。
        window.PerfCharts.renderLabelTimeline('report-label-timeline', dataRows, [], {
          followZoom: true,
          alignChartId: 'chart-fps',
        });
        window.PerfCharts.clearPin();   // 切换报告时清除上一份的锁定贯穿线
        window.PerfCharts.setPinData(dataRows); // 供点击锁定显示各模块时刻数据
        // v48（UI优化 3.1）：全局单时间条（挂在汇总卡上方，控制全部图表缩放）
        // v56（出入动效）：淡入——先 display:block 置透明（无 .slider-show），reflow 后
        // rAF 加 .slider-show 过渡到可见，避免 display 直切闪现。
        var gsWrap = document.getElementById('global-slider-wrap');
        window.PerfCharts.clearTimeSliders();           // 重建前清旧拖动条
        gsWrap.classList.remove('slider-show');
        gsWrap.style.display = 'block';
        window.PerfCharts.createTimeSliders(charts, dataRows, gsWrap);
        var labelTimeline = document.getElementById('report-label-timeline');
        if (labelTimeline) labelTimeline.style.setProperty('--slider-h', gsWrap.offsetHeight + 'px');
        void gsWrap.offsetWidth;   // 强制 reflow 保证过渡触发
        requestAnimationFrame(function () {
          if (seq === loadingSeq) gsWrap.classList.add('slider-show');
        });
        var labelRevealed = false;
        function revealLabels() {
          if (labelRevealed || seq !== loadingSeq) return;
          labelRevealed = true;
          window.PerfCharts.revealHistoryLabels(labelEl,function(){return seq===loadingSeq;});
        }
        // 模式1：加载 logcat 事件标注层（场景/console 事件叠加到曲线）
        fetch('/api/events?name=' + encodeURIComponent(name)).then(function (r) { return r.json(); })
          .then(function (events) {
            if (seq !== loadingSeq) return;   // 已有更新的加载，丢弃慢响应（与主 fetch 同款守卫）
            if (Array.isArray(events) && events.length) {
              window.PerfCharts.renderEvents(charts, dataRows, events);
            }
          }).catch(function () {});
        fetch('/api/annotations?name=' + encodeURIComponent(name)).then(function (r) { return r.json(); })
          .then(function (items) {
            if (seq !== loadingSeq) return;
            var annotations = Array.isArray(items) ? items : [];
            function drawLabels(next) {
              annotations = next;
              window.PerfCharts.renderLabelTimeline('report-label-timeline', dataRows, annotations, {
                followZoom: true,
                alignChartId: 'chart-fps',
                onRename: function (item, text) {
                  var qs = new URLSearchParams({
                    name: name, action: 'rename', id: item.id, text: text,
                  });
                  fetch('/api/annotations?' + qs.toString(), { method: 'POST' })
                    .then(function (r) { return r.json(); })
                    .then(function (res) {
                      if (seq !== loadingSeq) return;
                      if (!res || !res.ok) {
                        toast('Label 改名失败: ' + (res && res.error || '未知错误'), 'err');
                        drawLabels(annotations);
                        return;
                      }
                      drawLabels(Array.isArray(res.annotations) ? res.annotations : annotations);
                    }).catch(function () {
                      toast('Label 改名失败', 'err');
                      drawLabels(annotations);
                    });
                },
              });
              revealLabels();
            }
            drawLabels(annotations);
          }).catch(function () { revealLabels(); });
        // v48（UI优化 4.2）：URL hash 定位——刷新/分享链接后自动回到本报告
        try { history.replaceState(null, '', '#name=' + encodeURIComponent(name)); } catch (err) {}
        // v48（UI优化 3.3）：窄屏（≤900px 列表在上）选记录后把报告区滚入视口
        if (window.matchMedia && window.matchMedia('(max-width: 900px)').matches) {
          try { document.getElementById('report-body').scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (err) {}
        }
        // 图表在可测量尺寸下已 setOption，下一帧只渐变整块透明度；
        // loadingSeq 防止快速连点时旧报告的回调让新报告提前显现。
        revealReport(bodyEl, seq);
      }).catch(function (e) {
        if (seq !== loadingSeq) return;
        bodyEl.style.display = 'none';
        setPlaceholder(PH_DEFAULT, true);
        // 网络层失败（服务未启动/已关闭/连接被重置）：fetch 抛 TypeError，
        // 笼统显示 "Failed to fetch" 会让用户误以为数据损坏 → 明确引导重启看板
        var isNet = e && (e.name === 'TypeError' ||
                    /Failed to fetch|NetworkError|Load failed/i.test(String(e)));
        toast(isNet
          ? '无法连接看板服务（服务可能已关闭或端口变更），请重新启动看板后刷新本页。'
          : '读取失败: ' + e, 'err');   // v48（UI优化 3.4）：toast 替代 alert
      });
  }

  function appendReportActions(container, name) {
    var actions = document.createElement('div');
    actions.className = 'report-detail-actions';
    [['folder', '📂 打开所在文件夹'], ['zip', '⬇ 下载 ZIP']].forEach(function (item) {
      var button = document.createElement('button');
      button.type = 'button';
      button.textContent = item[1];
      button.title = item[0] === 'folder' ? '在本机文件管理器中打开报告目录'
                                           : '下载该报告的全部产物';
      button.onclick = function () {
        window.PerfReportActions.run(item[0], name, toast);
      };
      actions.appendChild(button);
    });
    container.appendChild(actions);
  }

  // ============ v49（需求 C）：双报告对比（轻量版：两列 KPI + 差值着色） ============
  // 轻量版只做并排 KPI 对比 + Δ 方向着色，不做曲线同图叠加（完整版后续再说）。
  // 排序约定：按采集时间戳排序，较旧 = "上次"（左列），较新 = "本次"（右列）。
  function fetchChartRows(name) {
    return fetch('/api/report?view=charts&name=' + encodeURIComponent(name) + '&compact=1')
      .then(function(response){return response.json();});
  }

  function renderPlatformReport(rows, name) {
    var box = document.getElementById('platform-report');
    var oldCards=box.querySelector('.platform-metric-grid');if(oldCards)window.PerfPlatformCards.dispose(oldCards);
    box.textContent = ''; box.style.display = 'block';
    var model=window.PerfReportModel.fromRows(rows), samples=model.samples, end=model.end;
    var title = document.createElement('h2');
    var record=allRuns.find(function(r){return r.name===name;});
    title.textContent = (record && record.remark || name.split('/')[0]) + ' · ' + (platformLabels[rows[0].platform] || '平台信息未记录');
    var header=document.createElement('div');header.className='report-meta platform-report-meta';
    box.appendChild(header);header.appendChild(title);
    var reportDetails=document.createElement('div');reportDetails.className='meta-secondary';
    var secondsPerUnit={ns:1e-9,us:1e-6,ms:.001,s:1}[model.unit];
    var duration=model.points.length>1&&secondsPerUnit?(model.points[model.points.length-1].time-model.points[0].time)*secondsPerUnit:0;
    var reportTarget=samples.length?(samples[samples.length-1].target||{}).app_id:null;
    reportDetails.textContent=(reportTarget?'被测 '+reportTarget+' · ':'')+'时长 '+fmtDuration(duration)+' · '+samples.length+' 点';
    header.appendChild(reportDetails);
    var reportPath=document.createElement('div');reportPath.className='meta-secondary';reportPath.textContent=name;header.appendChild(reportPath);
    var device = window.PerfNetworkStatus.reportDevice(rows[0].device_info,model.networkObservations);
    window.PerfCharts.appendDeviceInfo(header,device);
    appendReportActions(header, name);
    if (samples.length && (!end || end.status === 'failed' || end.capability_status === 'degraded')) {
      var notice = document.createElement('p'); notice.className = 'platform-chart-note';
      if (!end) notice.textContent = '这份记录尚无采集终态，当前展示已保存的样本。';
      else if (end.status === 'failed') {
        var confirmed = Number.isSafeInteger(end.sample_count) && end.sample_count >= 0 ? end.sample_count :
          rows.reduce(function(n, row){return n + (row.event === 'sample_batch' ? row.payload.samples.length : 0);}, 0);
        notice.textContent = '采集异常结束 · 已确认 ' + confirmed + ' 个采集点 · ' + ((end.failure || {}).reason || end.reason || '详见原始诊断');
      }
      else notice.textContent = '部分采集来源不可用，图表展示已取得的数据。';
      box.appendChild(notice);
    } else if (!samples.length) {
      var emptyReason = document.createElement('p'); emptyReason.className = 'platform-chart-note';
      emptyReason.textContent = '没有有效采集样本，无法绘图。' + (end && end.status === 'failed' ? '采集失败：' + ((end.failure || {}).reason || end.reason || '请查看原始证据 ZIP') : '请查看原始证据 ZIP。');
      box.appendChild(emptyReason);
    }
    var descriptors=model.descriptors,changed=model.changed,cardPoints=model.points;
    var cards=document.createElement('div');cards.className='platform-metric-grid';box.appendChild(cards);
    if(samples.length)window.PerfPlatformCards.render(cards,descriptors,cardPoints,model.origin,model.unit,changed,true,name,rows[0].platform,true,model.networkObservations);


  }

  function toggleCompare(name) {
    ++compareSeq;
    var idx = compareSel.indexOf(name);
    if (idx >= 0) {
      compareSel.splice(idx, 1);   // 取消选择
    } else {
      if (compareSel.length >= 2) compareSel.shift();   // 已满 2 条 → 替换最早选中的那条
      compareSel.push(name);
    }
    renderRuns();                    // 刷新列表项 ☑ 状态
    if (compareSel.length === 2) renderCompare();
    else {
      var panel = document.getElementById('compare-panel');
      if (panel) { panel.style.display = 'none'; panel.innerHTML = ''; }
      // v49 补漏：对比收起后，若尚未打开任何单报告，恢复占位提示（避免报告区空白）
      var bodyEl = document.getElementById('report-body');
      if (bodyEl && bodyEl.style.display !== 'block') setPlaceholder(PH_DEFAULT, true);
    }
  }

  function clearCompare() {
    ++compareSeq;
    compareSel = [];
    renderRuns();
    var panel = document.getElementById('compare-panel');
    if (panel) { panel.style.display = 'none'; panel.innerHTML = ''; }
    // v49 补漏：同上——未开单报告时恢复占位提示
    var bodyEl = document.getElementById('report-body');
    if (bodyEl && bodyEl.style.display !== 'block') setPlaceholder(PH_DEFAULT, true);
  }

  // 差值着色容差：|Δ| 相对基准(上次值)的 1%，低于此视为"基本持平"用中性灰，避免抖动变色
  function _cmpDeltaClass(delta, base, higherBetter) {
    if (delta == null || base == null || !isFinite(delta) || !isFinite(base)) return 'cmp-neutral';
    var tol = Math.abs(base) * 0.01;
    if (Math.abs(delta) <= tol) return 'cmp-neutral';
    var improved = higherBetter ? delta > 0 : delta < 0;
    return improved ? 'cmp-good' : 'cmp-bad';
  }

  function _cmpCell(v, unit, digits) {
    if (v == null || !isFinite(v)) return '-';
    return Number(v).toFixed(digits != null ? digits : 1) + (unit || '');
  }

  // v49 补漏：对比面板头部标题含用户备注/文件名（rename 备注来自用户输入），
  // innerHTML 拼接前必须转义——与全站"createElement + textContent 免疫注入"策略一致。
  function escHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function renderCompare() {
    var panel = document.getElementById('compare-panel');
    if (!panel) return;
    // 对比面板显示时收起占位提示（未选单报告时占位符会与面板重叠）
    setPlaceholder(PH_DEFAULT, false);
    var seq = ++compareSeq;
    // 按采集时间戳排序；旧报告无法解析时间时保留用户选择顺序。
    var sel = compareSel.slice().sort(function (a, b) {
      var ra = allRuns.filter(function (r) { return r.name === a; })[0];
      var rb = allRuns.filter(function (r) { return r.name === b; })[0];
      return (ra && rb && ra.run_id && rb.run_id)
        ? (ra.run_id < rb.run_id ? -1 : ra.run_id > rb.run_id ? 1 : 0) : 0;
    });
    var oldName = sel[0], newName = sel[1];
    panel.innerHTML = '<div class="cmp-loading">⏳ 正在加载对比数据…</div>';
    panel.style.display = 'block';

    var loads = sel.map(function (name) {
      return fetchChartRows(name);
    });
    Promise.all(loads).then(function (results) {
      if (seq !== compareSeq) return;   // 已有更新的对比请求，丢弃慢响应
      if (!Array.isArray(results[0]) || !Array.isArray(results[1])) {
        throw new Error('报告数据无效');
      }
      var stats = results.map(function(rows){
        if (!rows.length) throw new Error('报告为空');
        if (rows[0].format !== 'perfcollect-platform-v1')
          return window.PerfCharts.computeStats(window.PerfCharts.prepareRows(rows).rows);
        var model = window.PerfReportModel.fromRows(rows), points = model.points;
        var scale = {ns:1e-9,us:1e-6,ms:.001,s:1}[model.unit];
        return {platform:rows[0].platform, frame_tails:window.PerfCharts.frameTails(points),
          count:model.samples.length, durS:points.length && scale ? (points[points.length-1].time-points[0].time)*scale : 0,
          summaries:window.PerfPlatformCards.summaryItems(model.descriptors,points,model.changed)};
      });
      var s0=stats[0], s1=stats[1];
      var meta0 = allRuns.filter(function (r) { return r.name === oldName; })[0] || {};
      var meta1 = allRuns.filter(function (r) { return r.name === newName; })[0] || {};

      // 指标行定义：{label, get(stats), unit, digits, higherBetter}；higherBetter=null 表示不方向着色
      var ROWS = [
        { label: '平均帧率', get: function (s) { return s.fps_avg; }, unit: '', digits: 1, higherBetter: true },
        { label: '卡顿率', get: function (s) { return s.jank_avg; }, unit: '%', digits: 2, higherBetter: false },
        { label: '帧时间 P95', get: function (s) { return s.frame_tails.p95_ms; }, unit: 'ms', digits: 1, higherBetter: false },
        { label: '最低帧率(除静止)', get: function (s) { return s.fps_min_active != null ? s.fps_min_active : s.fps_min; }, unit: 'FPS', digits: 1, higherBetter: true },
        { label: '平均进程CPU', get: function (s) { return s.cpu_avg; }, unit: '%', digits: 1, higherBetter: null },
        { label: '峰值内存(PSS)', get: function (s) { return s.pss_peak; }, unit: 'MB', digits: 1, higherBetter: null },
        { label: '平均温度', get: function (s) { return s.temp_avg; }, unit: '°C', digits: 1, higherBetter: false },
        { label: '采集时长', get: function (s) { return s.durS; }, unit: '', digits: null, higherBetter: null, asDuration: true },
        { label: '采样点数', get: function (s) { return s.count; }, unit: '', digits: 0, higherBetter: null },
      ];

      if (s0.platform || s1.platform) {
        ROWS = ROWS.filter(function(row){return row.asDuration || row.label==='帧时间 P95' || row.label==='采样点数';});
        ['low1','low5'].forEach(function(key,i){
          ROWS.push({label:i?'5% Low':'1% Low', get:function(s){return s.frame_tails[key];},unit:' FPS',higherBetter:true});
        });
        if (s0.platform && s0.platform===s1.platform) {
          s0.summaries.forEach(function(item){
            var match=s1.summaries.find(function(x){return x.key===item.key && x.field===item.field &&
              x.label===item.label && x.unit===item.unit && x.signature===item.signature;});
            if(match)ROWS.push({label:item.label,get:function(s){return s===s0?item.numericValue:match.numericValue;},unit:item.unit,higherBetter:null});
          });
        }
      }

      function cellHtml(s, row) {
        if (row.asDuration) return fmtDuration(row.get(s));
        return _cmpCell(row.get(s), row.unit, row.digits);
      }

      var rowsHtml = ROWS.map(function (row) {
        var v0 = row.get(s0), v1 = row.get(s1);
        var delta = (v0 != null && v1 != null && isFinite(v0) && isFinite(v1) && !row.asDuration)
          ? v1 - v0 : null;
        var dClass = row.higherBetter != null && delta != null
          ? _cmpDeltaClass(delta, v0, row.higherBetter)
          : 'cmp-neutral';
        var dText = row.asDuration
          ? ''   // 时长差值省略（头部已显示各自时长）
          : (delta == null ? '—' : (delta > 0 ? '+' : '') + Number(delta).toFixed(row.digits != null ? row.digits : 1));
        return '<div class="cmp-row">' +
          '<div class="cmp-label">' + escHtml(row.label) + '</div>' +
          '<div class="cmp-val">' + escHtml(cellHtml(s0, row)) + '</div>' +
          '<div class="cmp-val">' + escHtml(cellHtml(s1, row)) + '</div>' +
          '<div class="cmp-delta ' + dClass + '">' + dText + '</div>' +
          '</div>';
      }).join('');

      var title0 = escHtml(meta0.remark || oldName.replace(/^.*\//, '')) + ' <span class="cmp-meta">' + escHtml(meta0.mtime || '') + '</span>';
      var title1 = escHtml(meta1.remark || newName.replace(/^.*\//, '')) + ' <span class="cmp-meta">' + escHtml(meta1.mtime || '') + '</span>';

      panel.innerHTML =
        '<div class="cmp-head">' +
          '<strong class="cmp-title">📊 报告对比</strong>' +
          '<span class="cmp-hint">上次 → 本次 · 绿=改善 红=退化</span>' +
          '<span class="cmp-close" id="cmp-close" title="关闭对比">✕</span>' +
        '</div>' +
        '<div class="cmp-grid">' +
          '<div class="cmp-cols-head">' +
            '<div class="cmp-label"></div>' +
            '<div class="cmp-col-head">上次<br>' + title0 + '</div>' +
            '<div class="cmp-col-head">本次<br>' + title1 + '</div>' +
            '<div class="cmp-col-head cmp-delta">Δ</div>' +
          '</div>' +
          rowsHtml +
        '</div>';
      var closeBtn = document.getElementById('cmp-close');
      if (closeBtn) closeBtn.onclick = clearCompare;
    }).catch(function (e) {
      if (seq !== compareSeq) return;
      panel.textContent = '对比数据读取失败';
    });
  }

  // 筛选控件：输入/切换即时过滤（关键词防抖：输入停顿 200ms 后生效）
  var debounceTimer = null;
  document.getElementById('filter-keyword').addEventListener('input', function () {
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(renderRuns, 200);
  });
  document.getElementById('filter-platform').addEventListener('change', function(){renderRuns(true);});
  document.getElementById('filter-start').addEventListener('change', renderRuns);
  document.getElementById('filter-end').addEventListener('change', renderRuns);

  // v48（UI优化 1.4）："?" 操作卡——点击切换展开/收起；点击外部自动收起
  (function () {
    var btn = document.getElementById('hint-btn');
    var card = document.getElementById('hint-card');
    if (!btn || !card) return;
    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      card.classList.toggle('show');
    });
    document.addEventListener('click', function (e) {
      if (!card.contains(e.target)) card.classList.remove('show');
    });
  })();

  // v48（UI优化 2.4）：新记录胶囊点击 → 滚回列表顶部并隐藏
  (function () {
    var pill = document.getElementById('new-runs-pill');
    if (!pill) return;
    pill.addEventListener('click', function () {
      var list = document.getElementById('runs');
      if (list) list.scrollTop = 0;
      pill.style.display = 'none';
    });
  })();

  window.PerfCharts.initSortable('#report-body');

  // 列表从初始位置开始吸顶，避免锁定的阅读位置补偿使左列先跳到另一个 top。
  (function () {
    var list = document.getElementById('run-list');
    var header = document.querySelector('header');
    var layout = document.querySelector('.report-layout');
    if (!list || !header || !layout) return;
    function updateListTop() {
      list.style.setProperty('--run-list-top', (header.offsetHeight + parseFloat(getComputedStyle(layout).paddingTop || 0)) + 'px');
    }
    updateListTop();
    if (typeof ResizeObserver !== 'undefined') {
      var observer = new ResizeObserver(updateListTop);
      observer.observe(header);
    }
    window.addEventListener('resize', updateListTop);
  })();

  // v52（需求 B）：注册锁定/解锁快照钩子——由 app.js 在锁定/解锁同一处驱动，
  // 保证顶部快照条与蓝线锁定状态严格同步；解锁/切报告传 null 即隐藏。
  // 快照高度与吸顶偏移同步更新，并保持正在阅读的图表在视口中的位置。
  // 只对快照内容揭示/收起，不再逐帧改变整份报告的布局高度。
  (function () {
    var body = document.getElementById('report-body');
    var entering = null, leaving = null;
    function clearAnimation() {
      if (entering) { entering.cancel(); entering = null; }
      if (leaving) { leaving.animation.cancel(); leaving.element.remove(); leaving = null; }
    }
    function animateSnapshot(bar, showing) {
      if (typeof bar.animate !== 'function' || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
      var frames = [{opacity:0, clipPath:'inset(0 0 100% 0)'}, {opacity:1, clipPath:'inset(0 0 0% 0)'}];
      if (showing) {
        entering = bar.animate(frames, {duration:240, easing:'cubic-bezier(.2,.7,.2,1)'});
      } else {
        // 离场副本不占布局；原快照立即收起，快速重锁不会留下延迟状态回写。
        var rect = bar.getBoundingClientRect();
        var ghost = bar.cloneNode(true);
        ghost.removeAttribute('id'); ghost.setAttribute('aria-hidden','true');
        ghost.style.cssText = 'position:fixed;pointer-events:none;margin:0;animation:none;z-index:16;top:' + rect.top + 'px;left:' + rect.left + 'px;width:' + rect.width + 'px;';
        document.body.appendChild(ghost);
        var animation = ghost.animate(frames.slice().reverse(), {duration:200, easing:'ease-in'});
        leaving = {element:ghost, animation:animation};
        animation.onfinish = function () { ghost.remove(); if (leaving && leaving.element === ghost) leaving = null; };
      }
    }

    function presentHistoryPin(snapshot, bar, chartSelector, offsetOwner) {
      if (!bar) return;   // index.html 无该容器，天然无行为
      clearAnimation();
      var anchor = Array.prototype.find.call(document.querySelectorAll(chartSelector), function (chart) {
        var rect = chart.getBoundingClientRect();
        return rect.height > 0 && rect.bottom > 0 && rect.top < window.innerHeight;
      });
      var before = anchor ? anchor.getBoundingClientRect().top : 0;

      if (!snapshot) {
        if (bar.classList.contains('show')) animateSnapshot(bar, false);
        bar.classList.remove('show');
        bar.hidden=true;
        bar.textContent = '';
      } else {
        bar.hidden=false;
        bar.innerHTML=window.PerfCharts.pinSnapshotHtml(snapshot);
        bar.classList.add('show');
        animateSnapshot(bar, true);
      }
      if (offsetOwner) offsetOwner.style.setProperty('--snap-h', snapshot ? (bar.offsetHeight + 10) + 'px' : '0px');
      if (anchor) {
        var delta = anchor.getBoundingClientRect().top - before;
        var scroller = window.matchMedia && window.matchMedia('(min-width:901px)').matches
          ? document.querySelector('.report-main') : window;
        if (delta) scroller.scrollBy({top:delta, left:0, behavior:'instant'});
      }
    }
    window.PerfCharts.presentHistoryPin=presentHistoryPin;
    window.PerfCharts.setPinHook(function(snapshot){
      presentHistoryPin(snapshot,document.getElementById('pin-snapshot'),'#report-body .chart',body);
    });
  })();

  // v97：Label 时间轨跟随全局拖动条吸顶。越过 sentinel 时只切换视觉状态，
  // sticky 本身由 CSS 完成；阴影/位移过渡不会触发图表重排。
  (function () {
    var sentinel = document.getElementById('label-sticky-sentinel');
    var timeline = document.getElementById('report-label-timeline');
    if (!sentinel || !timeline || typeof IntersectionObserver === 'undefined') return;
    var observer = new IntersectionObserver(function (entries) {
      var entry = entries[0];
      var stuck = !entry.isIntersecting && entry.boundingClientRect.top < 0 &&
        timeline.offsetParent !== null;
      timeline.classList.toggle('is-stuck', stuck);
    }, { threshold: [0, 1] });
    observer.observe(sentinel);
  })();

  loadRuns();
  setInterval(loadRuns, 5000);

  // v48（UI优化 4.2）：页面加载时读 URL hash（#name=xxx）自动打开对应报告，支持分享链接
  (function () {
    var m = location.hash.match(/^#name=(.+)$/);
    if (m) {
      var name = decodeURIComponent(m[1]);
      if (name) setTimeout(function () { selectRun(name); }, 0);
    }
  })();
})();
