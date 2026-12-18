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
  var charts = { fps: null, frametime: null, cpu: null, mem: null, net: null, gpu: null, temp: null };
  var selected = null;
  var allRuns = [];
  var lastRunsSig = null;   // 历史列表变化签名（v36：无变化时不重建 DOM，避免每 5s 轮询闪动）
  var loadingSeq = 0;       // 报告加载序号：连续快速切换时，慢响应回来不再覆盖新报告
  var platformLabels = {android: 'Android', ios: 'iOS', harmonyos: 'HarmonyOS'};
  window.PerfSelect.mount(document.getElementById('filter-platform'), '系统筛选');
  var comparison = createComparison();
  // 报告区加载状态（v38 "加载完再显示"：切换期间报告区显示加载文字，渲染完成后一次性显示）
  var PH_LOADING = '⏳ 正在加载报告…';
  var PH_DEFAULT = '← 左侧选择一条采集记录查看报告';
  var placeholderWanted = true;

  // The single report owns its loading/empty state, independent of the renderer.
  function syncPlaceholder() {
    document.getElementById('report-placeholder').style.display =
      placeholderWanted && !comparison.isOpen() ? 'flex' : 'none';
  }

  function setPlaceholder(text, show) {
    document.getElementById('report-placeholder').textContent = text;
    placeholderWanted = show;
    syncPlaceholder();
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
  var favoriteWrites = new Map();
  var favoriteFilter = document.getElementById('favorite-filter');
  var resultCount = document.getElementById('filter-result-count');

  var favoriteParticles = '';
  for (var angle = 0; angle < 360; angle += 60) {
    favoriteParticles += '<g transform="rotate(' + angle + ' 12 12)"><circle class="favorite-particle" cx="12" cy="12" r="1.35"/></g>';
  }
  var favoriteGlyph = '<svg class="favorite-glyph" viewBox="0 0 24 24" aria-hidden="true">' + favoriteParticles +
    '<path d="M12 2.7l2.8 5.8 6.4.9-4.6 4.5 1.1 6.4-5.7-3-5.7 3 1.1-6.4-4.6-4.5 6.4-.9Z"/></svg>';
  favoriteFilter.querySelector('.report-favorite').innerHTML = favoriteGlyph;
  function burstFavorite(button) {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    var glyph = button.querySelector('.favorite-glyph');
    glyph.getAnimations().forEach(function (flight) { flight.cancel(); });
    glyph.animate({'--favorite-flight': ['0', '1']}, {duration:340, easing:'cubic-bezier(.3,0,.25,1)'});
  }
  function favoritesOnly() { return favoriteFilter.getAttribute('aria-pressed') === 'true'; }
  var favoriteServiceMessage = '请重启 PerfCollect 并从工作台重新打开历史看板，以读取已收藏的报告';
  favoriteFilter.addEventListener('click', function () {
    if (!favoritesOnly() && allRuns.length && typeof allRuns[0].favorite !== 'boolean') {
      toast(favoriteServiceMessage, 'err');
      return;
    }
    favoriteFilter.setAttribute('aria-pressed', String(!favoritesOnly()));
    burstFavorite(favoriteFilter);
    applyRunFilters();
  });

  function showFavorite(button, favorite) {
    button.setAttribute('aria-pressed', String(favorite));
    button.title = favorite ? '取消收藏' : '收藏报告';
  }

  function updateFavoriteRow(name, favorite) {
    var button = document.querySelector('#runs [data-name="' + CSS.escape(name) + '"] .report-favorite');
    if (button) showFavorite(button, favorite);
    return button;
  }

  async function saveFavorite(run, state) {
    // Keep only the latest intent while one local write is in flight for this file.
    var refresh = false;
    while (true) {
      var sent = state.desired;
      try {
        var response = await fetch('/api/report-favorite', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({file: run.name, favorite: sent})
        });
        var result = await response.json();
        if (response.status === 404 && result && /^(history only|not found)$/.test(result.error)) {
          throw new Error('请重启 PerfCollect 并重新打开历史看板以使用收藏');
        }
        if (!response.ok || !result.ok || result.favorite !== sent) {
          throw new Error(result.error || '收藏状态保存失败');
        }
        state.saved = sent;
      } catch (error) {
        if (state.desired !== sent) continue;
        toast(error.message || '收藏状态保存失败', 'err');
        state.desired = state.saved;
        refresh = true;
      }
      if (state.desired === state.saved) break;
    }
    ++runsRequest; // Discard list responses requested before the acknowledged write.
    favoriteWrites.delete(run.name);
    var current = allRuns.find(function (item) { return item.name === run.name; });
    if (current) current.favorite = state.saved;
    var button = updateFavoriteRow(run.name, state.saved);
    if (favoritesOnly() && Boolean(button) !== state.saved && current) applyRunFilters();
    if (refresh) loadRuns();
  }

  function favoriteButton(run) {
    var button = document.createElement('button');
    button.type = 'button';
    button.className = 'report-favorite';
    button.setAttribute('aria-label', '收藏报告 ' + (run.remark || run.name));
    button.innerHTML = favoriteGlyph;
    var pending = favoriteWrites.get(run.name);
    showFavorite(button, pending ? pending.desired : run.favorite === true);
    button.onclick = function (event) {
      event.stopPropagation();
      var writing = favoriteWrites.get(run.name);
      var previous = button.getAttribute('aria-pressed') === 'true';
      var desired = !previous;
      showFavorite(button, desired);
      burstFavorite(button);
      if (writing) {
        writing.desired = desired;
      } else {
        writing = {saved: previous, desired: desired};
        favoriteWrites.set(run.name, writing);
        saveFavorite(run, writing);
      }
    };
    return button;
  }

  function loadRuns() {
    if (deletingReport) return Promise.resolve();
    var request = ++runsRequest;
    return window.PerfReportActions.readRuns().then(function (runs) {
      if (request !== runsRequest || deletingReport) return;
      var next = runs || [];
      if (favoritesOnly() && next.length && typeof next[0].favorite !== 'boolean') {
        favoriteFilter.setAttribute('aria-pressed', 'false');
        toast(favoriteServiceMessage, 'err');
      }
      // 变化检测（v36）：按 name+points+size+mtime+remark 组签名，无变化直接跳过
      // 重建——保留滚动位置与选中态，历史列表真正"无感刷新"
      var sig = next.map(function (x) {
        return x.name + '|' + x.points + '|' + x.size_kb + '|' + x.mtime + '|' + (x.remark || '') + '|' + x.platform + '|' + x.format + '|' + !!x.is_recording;
      }).join('\n');
      if (sig === lastRunsSig) {
        var favoritesChanged = false;
        next.forEach(function (run, index) {
          if (favoriteWrites.has(run.name) || allRuns[index].favorite === run.favorite) return;
          allRuns[index].favorite = run.favorite;
          updateFavoriteRow(run.name, run.favorite === true);
          favoritesChanged = true;
        });
        if (favoritesChanged && favoritesOnly()) applyRunFilters(undefined, false);
        return;
      }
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
      comparison.syncRuns();
      // 分享链接会并行读取列表和图表；列表晚到时只更新标题。
      document.querySelectorAll('[data-report-title]').forEach(function (title) {
        if (title.dataset.reportTitle === selected) updateReportTitle(title);
      });
      var matches = matchingRuns();
      if (!isFirst && (favoritesOnly() || matches.length !== next.length ||
          (selected && !next.some(function (run) { return run.name === selected; })))) applyRunFilters(matches, false);
      else renderRuns(isFirst, matches);
      if(isFirst && !selected && !window.PerfReportActions.linkedName()){
        var recent=matches.find(function(run){return !run.is_recording;});
        if(recent)selectRun(recent.name);
      }
    }).catch(function () {});
  }

  // 按关键词（备注/文件名）与日期范围过滤，然后渲染列表
  function matchingRuns() {
    var kw = document.getElementById('filter-keyword').value.trim().toLowerCase();
    var startDate = document.getElementById('filter-start').value;   // "2026-08-12" 或 ""
    var endDate = document.getElementById('filter-end').value;

    var platformFilter = document.getElementById("filter-platform").value;
    var starred = favoritesOnly();
    return allRuns.filter(function (r) {
      if (starred && r.favorite !== true) return false;
      if (platformFilter && (r.platform || "unknown") !== platformFilter) return false;
      if (kw) {
        var hit = (r.name || '').toLowerCase().indexOf(kw) >= 0 ||
                  (r.remark || '').toLowerCase().indexOf(kw) >= 0;
        if (!hit) return false;
      }
      if (startDate || endDate) {
        // 取 mtime 的日期部分 "YYYY-MM-DD"，字典序即时间序，字符串比较零坑
        var d = (r.mtime || '').slice(0, 10);
        if (d.length !== 10 || (startDate && d < startDate) || (endDate && d > endDate)) return false;
      }
      return true;
    });
  }

  function applyRunFilters(matches, animate = true) {
    matches = Array.isArray(matches) ? matches : matchingRuns();
    if (matches.length && !matches.some(function (run) { return run.name === selected; })) {
      selectRun(matches[0].name, matches, animate);
      return;
    }
    renderRuns(animate ? 'filter' : false, matches);
    if (!matches.length && selected) clearDisplayedReport(false);
  }

  var androidHistory = null;
  function closeAndroidHistory() {
    if (androidHistory) androidHistory.dispose();
    androidHistory = null;
  }

  function clearDisplayedReport(showHint) {
    if (unlock) unlock();
    finishHistoryOverview();
    if (deferredPlots) deferredPlots.disconnect();
    closeAndroidHistory();
    selected = null;
    ++loadingSeq;
    var platform = document.getElementById('platform-report');
    var cards = platform.querySelector('.platform-metric-grid');
    if (cards) window.PerfPlatformCards.dispose(cards);
    platform.style.display = document.getElementById('report-body').style.display = 'none';
    setPlaceholder(PH_DEFAULT, showHint);
    if (location.hash.startsWith('#name=')) history.replaceState(null, '', location.pathname + location.search);
  }

  function resetRunFilters() {
    var search = document.getElementById('filter-keyword');
    search.value = '';
    favoriteFilter.setAttribute('aria-pressed', 'false');
    document.getElementById('filter-platform').value = '';
    syncHistoryPlatformFilter();
    resetHistoryDateFilter();
    applyRunFilters();
    search.focus({preventScroll:true});
  }

  function enableReportAction(element, label) {
    element.setAttribute('role','button');
    element.setAttribute('aria-label',label);
    element.tabIndex=0;
    element.onkeydown=function(event){
      if(event.key!=='Enter' && event.key!==' ')return;
      event.preventDefault();
      event.stopPropagation();
      if(!event.repeat)element.click();
    };
  }

  function createRunRow(run) {
    // 备注占整行，悬停标题可查看文件名。
    var el = document.createElement('div');
    el.className = 'run-item';
    var nameRow = document.createElement('div');
    nameRow.className = 'run-name';
    var title = document.createElement('span');
    title.textContent = run.remark || run.name;
    title.title = run.name;   // 悬停看文件名
    enableReportAction(title, '查看报告 ' + title.textContent);
    nameRow.appendChild(title);
    var controls = document.createElement('div');
    controls.className = 'run-controls';
    var actions = document.createElement('div');
    actions.className = 'run-actions';
    controls.appendChild(actions);
    // 只在点击时请求独立报告，列表轮询不探测每份 HTML。
    var openBtn = document.createElement('span');
    openBtn.className = 'open-report-btn';
    openBtn.title = '新窗口打开自包含报告（可分享）';
    openBtn.textContent = '📄';
    enableReportAction(openBtn, openBtn.title + ' ' + title.textContent);
    openBtn.onclick = function (e) {
      e.stopPropagation();
      if (run.is_recording) {
        toast('采集结束后可打开独立报告');
        return;
      }
      var htmlName = run.name.replace(/\.jsonl$/, '.html');
      var batch = run.format === 'perfcollect-platform-v1';
      window.open('/api/raw?name=' + encodeURIComponent(htmlName) + (batch ? '&batch=1' : ''), '_blank');
    };
    actions.appendChild(openBtn);
    var renameBtn = document.createElement('span');
    renameBtn.className = 'rename-btn';
    renameBtn.title = '重命名/添加备注';
    renameBtn.textContent = '✎';
    enableReportAction(renameBtn, renameBtn.title + ' ' + title.textContent);
    renameBtn.onclick = function (e) {
      e.stopPropagation();
      startInlineRename(run.name, run.remark, title, renameBtn);   // v52：内联编辑
    };
    actions.appendChild(renameBtn);
    actions.appendChild(favoriteButton(run));
    var cmpBtn = document.createElement('span');
    cmpBtn.className = 'compare-btn';
    cmpBtn.appendChild(document.createElement('span'));
    enableReportAction(cmpBtn, '对比报告 ' + title.textContent);
    cmpBtn.onclick = function (e) {
      e.stopPropagation();
      comparison.toggle(run.name);
    };
    actions.appendChild(cmpBtn);
    el.appendChild(nameRow);
    var metaRow = document.createElement('div');
    metaRow.className = 'run-meta';
    metaRow.textContent = (platformLabels[run.platform] || '旧报告 · 平台信息未记录') + ' · ' + run.mtime;
    el.appendChild(metaRow);
    var footer = document.createElement('div');
    footer.className = 'run-footer';
    var facts = document.createElement('div');
    facts.className = 'run-facts';
    var points = document.createElement('span');
    points.textContent = run.points + ' 点';
    var size = document.createElement('span');
    size.textContent = run.size_kb + ' KB';
    facts.append(points, size);
    footer.append(facts, controls);
    el.appendChild(footer);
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
      var deleteSlot = document.createElement('div');
      deleteSlot.className = 'run-delete-slot';
      deleteSlot.appendChild(trash);
      controls.appendChild(deleteSlot);
    }
    el.onclick = function () {
      if (!pinned) openDrawer(false);
      comparison.close();
      selectRun(run.name);
    };
    return el;
  }

  var runRowVersions = new WeakMap();
  var runExitLayer;

  // Layout reads are limited to the viewport, even when a filter affects
  // hundreds of records. Rows are in display order.
  function visibleRunRects(box, rows, captureOpacity) {
    var bounds = box.getBoundingClientRect();
    var top = Math.max(0, bounds.top), bottom = Math.min(window.innerHeight, bounds.bottom);
    var first = 0, end = rows.length, visible = new Map();
    while (first < end) {
      var middle = (first + end) >> 1;
      if (rows[middle].getBoundingClientRect().bottom <= top) first = middle + 1;
      else end = middle;
    }
    for (var i = first; i < rows.length; i++) {
      var row = rows[i], rect = row.getBoundingClientRect();
      if (rect.top >= bottom) break;
      visible.set(row, {left:rect.left, top:rect.top, width:rect.width, height:rect.height,
        opacity:captureOpacity && row.classList.contains('run-reveal') ? Number(getComputedStyle(row).opacity) : 1});
    }
    return visible;
  }

  function animateRunExit(row, opacity = 1) {
    return row.animate([{opacity:opacity,transform:'translateX(0)'},{opacity:0,transform:'translateX(-100%)'}],
                       {duration:180,easing:'ease-in',fill:'forwards'});
  }

  function animateFilteredRuns(bounds, before, after, previousNames, wanted) {
    var layer = document.createElement('div');
    layer.className = 'run-filter-exits';
    layer.inert = true;
    layer.setAttribute('aria-hidden', 'true');
    var exits = [];
    before.forEach(function (rect, row) {
      if (wanted.has(row.dataset.name)) return;
      var ghost = row.cloneNode(true);
      ghost.classList.remove('run-reveal');
      Object.assign(ghost.style, {
        position:'absolute', margin:0, animationDelay:'',
        left:(rect.left - bounds.left) + 'px', top:(rect.top - bounds.top) + 'px',
        width:rect.width + 'px', height:rect.height + 'px'
      });
      layer.appendChild(ghost);
      exits.push({ghost:ghost, opacity:rect.opacity});
    });
    if (exits.length) {
      Object.assign(layer.style, {left:bounds.left+'px', top:bounds.top+'px', width:bounds.width+'px',
        height:bounds.height+'px'});
      document.body.appendChild(layer);
      runExitLayer = layer;
      Promise.allSettled(exits.map(exit => animateRunExit(exit.ghost, exit.opacity).finished)).then(function () {
        layer.remove();
        if (runExitLayer === layer) runExitLayer = null;
      });
    }
    after.forEach(function (rect, row) {
      var previous = before.get(row);
      if (!previousNames.has(row.dataset.name)) {
        row.classList.add('run-reveal');
      } else if (previous && Math.abs(previous.top - rect.top) > 1) {
        var motion = row.animate([{transform:'translateY('+(previous.top-rect.top)+'px)'},{transform:'none'}],
                                 {duration:240,easing:'ease-out'});
        motion.id = 'run-filter-move';
      }
    });
  }

  function renderRuns(animate, matches) {
    var filtered = matches || matchingRuns();
    var box = document.getElementById('runs');
    var oldRows = Array.from(box.querySelectorAll(':scope > .run-item'));
    var oldByName = new Map(oldRows.map(row => [row.dataset.name, row]));
    var wanted = new Set(filtered.map(run => run.name));
    var filterMotion = animate === 'filter' && !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var before = filterMotion ? visibleRunRects(box, oldRows, true) : null;
    var oldBounds = before && box.getBoundingClientRect();
    var scroll = box.scrollTop;
    var focused = document.activeElement;
    var focusedRow = focused && focused.closest('#runs .run-item');
    if (animate === 'filter' && runExitLayer) {
      runExitLayer.getAnimations({subtree:true}).forEach(animation => animation.cancel());
      runExitLayer.remove();
      runExitLayer = null;
    }
    if (before) before.forEach(function (_, row) {
      row.classList.remove('run-reveal');
      row.style.animationDelay = '';
      row.getAnimations().forEach(function (motion) {
        if (motion.id === 'run-filter-move') motion.cancel();
      });
    });
    resultCount.textContent = filtered.length + ' 份';
    oldRows.forEach(function (row) { if (!wanted.has(row.dataset.name)) row.remove(); });
    var empty = box.querySelector(':scope > .empty');
    if (!filtered.length) {
      if (!empty || Boolean(empty.querySelector('button')) !== Boolean(allRuns.length)) {
        if (empty) empty.remove();
        box.innerHTML = allRuns.length
          ? '<div class="empty">无匹配记录 <button type="button" class="clear-run-filters">清除筛选</button></div>'
          : '<div class="empty">暂无采集记录</div>';
        if (allRuns.length) box.querySelector('.clear-run-filters').onclick = resetRunFilters;
      }
    } else if (empty) empty.remove();

    var cursor = box.firstElementChild;
    var rows = filtered.map(function (run) {
      var row = oldByName.get(run.name);
      var version = JSON.stringify([run.remark,run.format,run.platform,run.mtime,run.points,run.size_kb,!!run.is_recording]);
      if (!row || runRowVersions.get(row) !== version) {
        var replacement = createRunRow(run);
        runRowVersions.set(replacement, version);
        if (row) {
          if (cursor === row) cursor = row.nextElementSibling;
          row.remove();
        }
        row = replacement;
      }
      row.classList.toggle('active', selected === run.name);
      var reportLink = row.querySelector('.run-name > span:first-child[role=button]');
      if (reportLink) reportLink.setAttribute('aria-current', String(selected === run.name));
      comparison.syncPick(row.querySelector('.compare-btn'), run.name);
      var pending = favoriteWrites.get(run.name);
      var favorite = row.querySelector('.report-favorite');
      var isFavorite = pending ? pending.desired : run.favorite === true;
      if (favorite.getAttribute('aria-pressed') !== String(isFavorite)) showFavorite(favorite, isFavorite);
      if (row !== cursor) box.insertBefore(row, cursor);
      cursor = row.nextElementSibling;
      return row;
    });

    box.scrollTop = scroll;
    if (before && scroll > 0) {
      var anchor = Array.from(before).find(([row]) => row.isConnected);
      if (anchor) box.scrollTop += anchor[0].getBoundingClientRect().top - anchor[1].top -
        (box.getBoundingClientRect().top - oldBounds.top);
    }
    if (focusedRow && !focused.isConnected) {
      var fallback = favoritesOnly() ? favoriteFilter : document.getElementById('filter-keyword');
      var replacementRow = rows.find(row => row.dataset.name === focusedRow.dataset.name);
      var action = ['.report-favorite','.run-trash','.open-report-btn','.rename-btn','.compare-btn',
        '.run-name > span:first-child[role=button]'].find(selector => focused.closest(selector));
      var replacementControl = action && replacementRow && replacementRow.querySelector(action);
      (replacementControl || fallback).focus({preventScroll:true});
    } else if (focusedRow && document.activeElement !== focused) focused.focus({preventScroll:true});
    if (before) animateFilteredRuns(oldBounds, before, visibleRunRects(box, rows), oldByName, wanted);
    if (animate === true && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      var index = 0;
      visibleRunRects(box, rows).forEach(function (_, row) {
        row.classList.add('run-reveal');
        row.style.animationDelay = Math.min(index++,12)*28+'ms';
      });
    }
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
        await animateRunExit(el).finished.catch(function () {});
      }
      var visible = Array.from(document.querySelectorAll('#runs .run-item'), function (row) { return row.dataset.name; });
      var index = visible.indexOf(run.name);
      var following = index < 0 ? [] : visible.slice(index + 1);
      allRuns = allRuns.filter(function (row) { return row.name !== run.name; });
      comparison.syncRuns();
      if (selected === run.name) {
        var next = following[0] || visible[index - 1];
        if (next) selectRun(next);
        else {
          clearDisplayedReport(true);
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
  function reportDisplayName(name, remark) {
    return remark || name.replace(/^.*\//, '').replace(/\.jsonl$/, '');
  }

  function updateReportTitle(title) {
    var name = title.dataset.reportTitle;
    var run = allRuns.find(function (item) { return item.name === name; });
    title.textContent = reportDisplayName(name, run && run.remark);
  }

  function makeReportTitle(tag, name) {
    var title = document.createElement(tag);
    title.dataset.reportTitle = name;
    updateReportTitle(title);
    return title;
  }

  function startInlineRename(name, current, titleSpan, renameBtn) {
    if (!titleSpan || titleSpan.parentNode === null) return;
    var input = document.createElement('input');
    input.className = 'run-rename-input';
    input.setAttribute('aria-label','报告名称');
    input.type = 'text';
    input.value = reportDisplayName(name, current);   // value 用 DOM property 赋值（安全）
    input.spellcheck = false;
    var committing = false;   // 提交中置位，避免提交触发 blur 时误取消

    // 编辑中隐藏 ✎（防再触发）；☑/📄 保留可点但各自 stopPropagation 不受影响
    renameBtn.style.visibility = 'hidden';

    function onBlur() { if (!committing) cancel(); }
    function cancel() {
      input.removeEventListener('blur', onBlur);
      renameBtn.style.visibility = '';
      if (input.parentNode) input.parentNode.replaceChild(titleSpan, input);
    }
    function submit() {
      if (committing) return;
      var newname = input.value;
      if (newname === reportDisplayName(name, current) || (newname === '' && !current)) {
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
            comparison.rename(name, renamed);
            if (wasSelected) selected = renamed;
            loadRuns().then(function () {
              if (wasSelected && selected === renamed) selectRun(renamed);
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
      else if (e.key === 'Escape') { e.preventDefault(); cancel(); renameBtn.focus(); }
    });
    input.addEventListener('blur', onBlur);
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

  function selectRun(name, filterMatches, animateFilter) {
    if (unlock) unlock();
    finishHistoryOverview();
    if (deferredPlots) deferredPlots.disconnect();
    closeAndroidHistory();
    selected = name;
    // v36 修复：loadRuns 有签名检测（无变化直接 return），点击记录后列表高亮不会
    // 更新 → 这里直接重绘列表（数据未变，仅 selected 高亮变化），避免"点了没反应"
    if (allRuns.length) renderRuns(animateFilter ? 'filter' : false, filterMatches);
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
    window.PerfReportActions.readRows(name)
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
        // 刷新和分享均回到筛选后实际打开的报告。
        try { history.replaceState(null, '', '#name=' + encodeURIComponent(name)); } catch (err) {}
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
        var stats = window.PerfCharts.computeStats(dataRows, prepared.targetSwitched);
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
        renderReportHeader(document.getElementById('report-meta'), name, {
          meta:rows[0], target:tdesc, duration:stats.durS, count:stats.count, device:device, cores:cores
        });
        window.PerfCharts.updateStats(charts, dataRows, {history: true, networkTotals:rows[0].android_network_totals});
        window.PerfCharts.renderSummary('report-summary', stats, window.PerfReportModel.androidFpsCv(prepared));
        // v61（2026-09-11 事故复盘）：数据完整度——本次缺了多少点、为什么缺、缺在哪一段；
        // 并在 FPS 图上用灰带标出缺数区间（空档位置的直观提示）
        androidHistory = window.PerfCharts.mountHistoryCharts(charts, dataRows, reportMain);
        var comp = window.PerfCharts.computeCompleteness(dataRows);
        window.PerfCharts.markCompleteness(charts, dataRows, comp, 'fps');
        // 实时看板保存的 Label：先清旧报告时间条，再异步加载当前报告。
        window.PerfCharts.renderLabelTimeline('report-label-timeline', dataRows, [], {
          followZoom: true,
          alignChartId: 'chart-fps',
        });
        window.PerfCharts.clearPin();   // 切换报告时清除上一份的锁定贯穿线
        window.PerfCharts.setPinData(dataRows); // 供点击锁定显示各模块时刻数据
        // 全局时间条控制所有图表的可见范围，总览保留整场统计。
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
              androidHistory?.setEvents(events);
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
        // v48（UI优化 3.3）：窄屏（≤900px 列表在上）选记录后把报告区滚入视口
        if (!filterMatches && window.matchMedia && window.matchMedia('(max-width: 900px)').matches) {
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

  function reportPlatform(meta, name) {
    if (meta.platform != null) return Object.hasOwn(platformLabels, meta.platform) ? meta.platform : '';
    var record = allRuns.find(function (run) { return run.name === name; });
    if (record && Object.hasOwn(platformLabels, record.platform)) return record.platform;
    // Match the history service's legacy schema evidence. A permissive
    // display fallback alone does not identify the platform.
    if (meta.format === 'android-samples-v3' || (meta.event === 'meta' &&
        meta.schema_version === 3 && meta.fps_window_mode === 'preserved' &&
        meta.metric_freshness_mode === 'sampled_at')) return 'android';
    return '';
  }

  function renderReportHeader(container, name, details) {
    var heading = document.createElement('div');
    heading.className = 'report-header-heading';
    var identity = document.createElement('div');
    identity.className = 'report-header-identity';
    var tags = document.createElement('div');
    tags.className = 'report-header-tags';
    var platform = reportPlatform(details.meta, name);
    var fields = [
      ['', platformLabels[platform] || '平台信息未记录'],
      ['被测', details.target],
      ['时长', fmtDuration(details.duration)],
      ['采样', details.count + ' 点']
    ];
    fields.forEach(function (field) {
      var label = field[0], value = field[1];
      if (!value) return;
      var tag = document.createElement('span');
      tag.className = label ? 'report-header-tag' : 'report-header-tag report-header-platform';
      if (label) {
        var caption = document.createElement('span');
        caption.className = 'report-header-label';
        caption.textContent = label;
        tag.appendChild(caption);
      } else {
        tag.dataset.reportPlatform = platform;
        syncReportPlatformTag(tag, document.getElementById('filter-platform').value);
      }
      var text = document.createElement('span');
      text.textContent = value;
      tag.appendChild(text);
      tags.appendChild(tag);
    });
    identity.append(makeReportTitle('h2', name), tags);
    heading.appendChild(identity);
    appendReportActions(heading, name);
    container.classList.add('report-header');
    container.replaceChildren(heading);
    window.PerfCharts.appendDeviceInfo(container, details.device, details.cores);
  }

  function appendReportActions(container, name) {
    var actions = document.createElement('div');
    actions.className = 'report-detail-actions';
    var seq = loadingSeq;
    [['folder', '📂 打开所在文件夹'], ['zip', '下载 ZIP']].forEach(function (item) {
      var button = document.createElement('button');
      button.type = 'button';
      button.textContent = item[1];
      button.title = item[0] === 'folder' ? '在本机文件管理器中打开报告目录'
                                           : '下载该报告的全部产物';
      if (item[0] === 'zip') {
        button.className = 'report-zip-button';
        window.PerfReportActions.bindZip(button, name, function (message, kind) {
          if (seq === loadingSeq) toast(message, kind);
        }, function () {
          if (seq === loadingSeq && button.isConnected) button.classList.add('zip-started');
        });
      } else button.onclick = function () {
        window.PerfReportActions.run(item[0], name, toast);
      };
      actions.appendChild(button);
    });
    container.appendChild(actions);
  }

  function renderPlatformReport(rows, name) {
    var box = document.getElementById('platform-report');
    var oldCards=box.querySelector('.platform-metric-grid');if(oldCards)window.PerfPlatformCards.dispose(oldCards);
    box.textContent = ''; box.style.display = 'block';
    var model=window.PerfReportModel.fromRows(rows), samples=model.samples, end=model.end;
    var header = document.createElement('div');
    header.className = 'report-meta';
    box.appendChild(header);
    var secondsPerUnit={ns:1e-9,us:1e-6,ms:.001,s:1}[model.unit];
    var duration=model.points.length>1&&secondsPerUnit?(model.points[model.points.length-1].time-model.points[0].time)*secondsPerUnit:0;
    var reportTarget=samples.length?(samples[samples.length-1].target||{}).app_id:null;
    var device = window.PerfNetworkStatus.reportDevice(rows[0].device_info,model.networkObservations);
    renderReportHeader(header, name, {
      meta:rows[0],
      target:reportTarget, duration:duration, count:model.sampleCount, device:device
    });
    if (samples.length && (!end || end.status === 'failed' || end.capability_status === 'degraded')) {
      var notice = document.createElement('p'); notice.className = 'platform-chart-note';
      if (!end) notice.textContent = '这份记录尚无采集终态，当前展示已保存的样本。';
      else if (end.status === 'failed') {
        var confirmed = Number.isSafeInteger(end.sample_count) && end.sample_count >= 0 ? end.sample_count : model.sampleCount;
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
    if(samples.length)window.PerfPlatformCards.render(cards,descriptors,cardPoints,model.origin,model.unit,changed,true,name,rows[0].platform,true,model.networkObservations,model.aggregates,{historyOverview:true});


  }

  // 对比使用报告统计结果。只保留两份摘要，不持有原始行、绘图点或图表实例。
  function comparisonSummary(rows, name) {
    if (!Array.isArray(rows) || !rows.length || !window.PerfFormats.report(rows[0])) {
      throw new Error('报告数据无效');
    }
    const platform = reportPlatform(rows[0], name);
    if (rows[0].format !== 'perfcollect-platform-v1') {
      const data = window.PerfCharts.prepareRows(rows);
      const stats = window.PerfCharts.computeStats(data.rows, data.targetSwitched);
      const items = window.PerfCharts.androidReportItems(stats, window.PerfReportModel.androidFpsCv(data));
      return {platform, androidSamples:true, items, seconds:stats.durS, points:stats.count};
    }
    const model = window.PerfReportModel.fromRows(rows);
    const points = model.points, scale = {ns:1e-9, us:1e-6, ms:.001, s:1}[model.unit];
    return {
      platform, items:window.PerfPlatformCards.historyItems(platform, model),
      seconds:points.length && scale ? (points[points.length - 1].time - points[0].time) * scale : null,
      points:model.sampleCount
    };
  }

  function comparisonMetrics(a, b) {
    const frames = [], resources = [], range = [];
    // better 为 1 表示越大越好，-1 表示越小越好，0 只报差值。
    function add(group, key, label, unit, digits, better, read) {
      // 以两列可见的精度做减法，保证差值与“只看变化”使用同一标准。
      const values = [a, b].map(read).map(value => Number.isFinite(value) ? Number(value.toFixed(digits)) : null);
      const row = {key, label, unit, digits, better, values};
      group.push(row);
      return row;
    }
    // 总览是指标清单的唯一来源。跨系统只允许下列统一统计，原生指标还需核对来源。
    const shared = new Set(['fps_cv','frame_p95_ms','low1','low5']);
    const androidPair = a.androidSamples && b.androidSamples;
    const samePlatform = androidPair || (a.platform && a.platform === b.platform);
    const id = item => item.key + ':' + item.field;
    const byId = s => new Map(s.items.map(item => [id(item),item]));
    const left = byId(a), right = byId(b);
    const cards = window.PerfCharts.orderedReportItems([...a.items, ...b.items.filter(item => !left.has(id(item)))]);
    const primary = cards.find(item => item.key === 'fps_cv')?.sourceKey;
    let cvIndex = 0;
    for (const item of cards) {
      const {key, field, label, unit} = item;
      if (!samePlatform && !shared.has(key)) continue;
      const x = left.get(id(item)), y = right.get(id(item));
      if (x && y && samePlatform &&
          (x.signature !== y.signature || x.sourceKey !== y.sourceKey || x.unit !== y.unit || x.label !== y.label)) continue;
      if ((!x || !y) && !shared.has(key)) continue;
      // 保留旧安卓报告的证据门槛，只有总次数的旧窗不能与可核验的逐帧计数相减。
      if (androidPair && key === 'jank' && (!left.has('big_jank:sum') || !right.has('big_jank:sum'))) continue;
      const read = s => (s === a ? x : y)?.numericValue;
      if (key === 'fps_cv') {
        const row = add(frames, key, label, '%', 2, -1, read);
        row.titles = [x?.title, y?.title];
        continue;
      }
      const fps = /^fps(?:\.|$)/.test(key) || key === 'low1' || key === 'low5';
      const jank = /^(?:big_)?jank(?:\.|$)/.test(key);
      const stutter = /^stutter(?:\.|$)/.test(key);
      const temp = /^(therm_temp_c|therm_battery_c|temperature\.battery_c)$/.test(key);
      const timing = key === 'frame_p95_ms';
      const group = fps || jank || stutter || timing ? frames : resources;
      const pss = unit === 'MB (PSS)';
      const displayLabel = stutter ? 'Stutter 时长占比' : jank ? label.replace(/ · 合计$/, '') :
        pss ? label + ' (PSS)' : label;
      add(group, id(item), displayLabel, fps ? 'FPS' : pss ? 'MB' : unit,
        stutter ? 2 : jank ? 0 : 1, fps ? 1 : jank || stutter || timing || temp ? -1 : 0, read);
      if (key === primary && (field === 'mean' || field === 'weighted_mean')) cvIndex = frames.length;
    }
    // 跨系统无共同平均帧率行时，波动率排在帧表现首位。
    const cv = frames.findIndex(row => row.key === 'fps_cv');
    if (cv >= 0) {
      const [row] = frames.splice(cv, 1);
      frames.splice(cvIndex, 0, row);
    }
    add(range, 'seconds', '时长', '秒', 0, 0, s => s.seconds);
    add(range, 'points', '采样点数', '点', 0, 0, s => s.points);
    return [['帧表现', frames], ['资源与温度', resources], ['报告范围', range]];
  }

  function createComparison() {
    const stage = document.getElementById('compare-stage');
    const panel = document.getElementById('compare-panel');
    const slots = document.getElementById('cmp-slots');
    const selection = document.getElementById('compare-slots');
    const count = document.getElementById('cmp-count');
    const only = document.getElementById('cmp-only');
    const swap = panel.querySelector('[data-action=swap]');
    const dialog = document.getElementById('compare-replace');
    const note = panel.querySelector('.note'), status = panel.querySelector('.cmp-loading');
    const scroll = panel.querySelector('.scroll');
    const motion = matchMedia('(prefers-reduced-motion: no-preference)');
    const cache = new Map();
    let names = [], groups = [], origin = null, candidate = null, sequence = 0, flight = null;
    let reportMotion = null;
    const lookup = name => allRuns.find(run => run.name === name);
    const title = run => run.remark || run.name.replace(/^.*\//, '');
    const role = i => i ? 'B 对照' : 'A 基准';
    const isOpen = () => names.length === 2;
    const revision = run => JSON.stringify([run.mtime, run.size_kb, run.points, run.format, run.platform, !!run.is_recording]);
    const pick = name => document.querySelector('#runs .run-item[data-name="' + CSS.escape(name) + '"] .compare-btn');

    function node(tag, text, className) {
      const el = document.createElement(tag);
      if (text != null) el.textContent = text;
      if (className) el.className = className;
      return el;
    }

    function syncPick(button, name, animate = false) {
      const index = names.indexOf(name), active = index >= 0;
      const mark = button.firstElementChild;
      const symbol = active ? 'AB'[index] : '☐';
      if (mark.textContent === symbol) return;
      button.classList.toggle('on', active);
      button.setAttribute('aria-pressed', String(active));
      button.title = active ? '移出对比 ' + role(index) : '选择加入对比';
      mark.textContent = symbol;
      if (animate && motion.matches) {
        mark.animate([{clipPath:'inset(0 0 0 100%)'}, {clipPath:'inset(0)'}], {duration:145, easing:'ease-out'});
      }
    }

    function syncSlots() {
      const opening = selection.hidden && names.length > 0;
      selection.hidden = !names.length;
      const n = names.length + ' / 2';
      if (count.textContent !== n && motion.matches) count.animate([{opacity:.58}, {opacity:1}], {duration:140});
      count.textContent = n;
      [0,1].forEach(i => {
        let line = slots.children[i];
        if (!line) {
          line = node('div', null, 'slot');
          const remove = node('button', '×');
          remove.type = 'button';
          remove.onclick = () => {
            toggle(names[i]);
            (names.length ? slots.querySelector('button') : document.getElementById('filter-keyword')).focus({preventScroll:true});
          };
          line.append(node('strong', role(i)), node('span', null, 'slot-name'), remove);
          slots.append(line);
        }
        const run = names[i] && lookup(names[i]);
        const label = line.children[1], remove = line.lastElementChild;
        const text = run ? title(run) : '未选择';
        if (label.textContent !== text && motion.matches) label.animate([{opacity:.62}, {opacity:1}], {duration:155});
        label.textContent = text;
        label.title = run ? text : '';
        remove.hidden = !run;
        remove.title = '移除 ' + role(i) + '：' + text;
        remove.setAttribute('aria-label', remove.title);
      });
      // 首次展开按当前字号和内容的实际高度让列表同步下移。
      if (opening && motion.matches) {
        selection.style.setProperty('--cmp-slots-height', selection.offsetHeight + 'px');
      }
    }

    function toggle(name) {
      if (names.includes(name)) {
        select(names.filter(n => n !== name));
      } else if (isOpen()) {
        candidate = name;
        document.getElementById('cmp-replacement').textContent = '加入「' + title(lookup(name)) + '」。另一份报告保持不变。';
        dialog.returnValue = '';
        dialog.showModal();
      } else {
        const next = names.concat(name);
        // 只在首次凑成一对时按采集时间排序。用户交换、指定替换或改名后保留角色。
        if (next.length === 2) {
          const [a,b] = next.map(lookup);
          if (a.run_id && b.run_id && a.run_id > b.run_id) next.reverse();
          origin = {seq:loadingSeq, top:reportMain.scrollTop, trigger:name};
        }
        select(next);
      }
    }

    dialog.addEventListener('close', () => {
      if (dialog.open) return;
      const name = candidate;
      candidate = null;
      if (!name || !lookup(name) || !isOpen()) return;
      const index = ['A','B'].indexOf(dialog.returnValue);
      if (index >= 0) select(names.map((n, i) => i === index ? name : n), index);
      if (!drawer.inert) pick(name)?.focus({preventScroll:true});
    });

    function select(next, replacement = -1) {
      endSwap();
      const previous = names;
      names = next;
      for (const name of new Set([...previous, ...names])) {
        const button = pick(name);
        if (button) syncPick(button, name, true);
      }
      syncSlots();
      syncPlaceholder();
      if (isOpen()) {
        if (!pinned && !matchMedia('(min-width:900px)').matches) openDrawer(false);
        show(replacement);
        return;
      }
      ++sequence;
      cache.clear();
      if (!origin) return;
      candidate = null;
      if (dialog.open) dialog.close();
      groups = [];
      only.checked = false;
      panel.getAnimations({subtree:true}).forEach(animation => animation.cancel());
      stage.classList.remove('is-opening');
      panel.hidden = true;
      scroll.replaceChildren();
      reportMotion?.cancel();
      if (origin.seq === loadingSeq) {
        reportMain.scrollTop = origin.top;
        const current = reportMain.querySelector('.report-reveal');
        if (current && motion.matches) {
          reportMotion = current.animate([{opacity:.9, translate:'-8px 0'}, {opacity:1, translate:'0 0'}],
            {duration:165, easing:'cubic-bezier(.2,.75,.25,1)'});
        }
      }
      origin = null;
    }

    function syncRuns() {
      if (candidate && !lookup(candidate)) {
        candidate = null;
        dialog.close();
      }
      if (!names.length) return;
      const runs = names.map(lookup);
      if (runs.some(run => !run)) {
        select(names.filter(lookup));
        return;
      }
      const changed = runs.some((run, i) => slots.children[i].children[1].textContent !== title(run));
      if (changed) syncSlots();
      if (isOpen() && (changed || runs.some(run => cache.get(run.name)?.revision !== revision(run)))) show();
    }

    // 加载卡暂时覆盖原报告。结果或错误就绪时一次排版，避免逐帧推移下方图表。
    function finishOpening() {
      if (!stage.classList.contains('is-opening')) return;
      stage.classList.remove('is-opening');
      reportMain.scrollTop = 0;
      if (!motion.matches) return;
      const current = reportMain.querySelector('.report-reveal');
      if (current) {
        reportMotion = current.animate([{opacity:0}, {opacity:1}], {duration:170, easing:'ease-out'});
      }
      if (scroll.firstChild) {
        scroll.animate([{opacity:0, translate:'0 6px'}, {opacity:1, translate:'0 0'}],
          {id:'compare-results-enter', duration:220, easing:'cubic-bezier(.22,.6,.3,1)', fill:'backwards'});
      }
    }

    function summary(run) {
      const name = run.name, version = revision(run);
      const previous = cache.get(name);
      if (previous?.revision === version) return previous.promise;
      const entry = {revision:version};
      cache.set(name, entry);
      entry.promise = window.PerfReportActions.readRows(name).then(rows => {
        if (cache.get(name) === entry) return comparisonSummary(rows, name);
      }).catch(error => {
        if (cache.get(name) === entry) cache.delete(name);
        throw error;
      });
      return entry.promise;
    }

    async function show(replacement = -1) {
      const seq = ++sequence;
      if (panel.hidden) {
        reportMotion?.cancel();
        stage.classList.add('is-opening');
        panel.hidden = false;
        if (motion.matches) {
          // 保持卡片底色不透明，避免加载时两组标题叠在一起。
          for (const el of [panel.querySelector('.compare-head'), status]) {
            el.animate([{opacity:.15}, {opacity:1}], {duration:150, easing:'ease-out'});
          }
        }
      }
      swap.disabled = only.disabled = true;
      panel.setAttribute('aria-busy', 'true');
      status.hidden = !!scroll.firstChild;
      status.textContent = '正在加载对比数据…';
      note.hidden = !scroll.firstChild;
      for (const name of cache.keys()) if (!names.includes(name)) cache.delete(name);
      try {
        const [a, b] = await Promise.all(names.map(name => summary(lookup(name))));
        if (seq !== sequence) return;
        groups = comparisonMetrics(a, b);
        note.textContent = (a.platform === b.platform ? '同系统按相同口径比较。' : '跨系统仅展示两份报告共同可比的指标。') +
          ' 绿色为改善，红色为退步，灰色不作判断。';
        note.hidden = false;
        status.hidden = true;
        renderTable(false, replacement);
        swap.disabled = only.disabled = false;
      } catch (error) {
        if (seq !== sequence) return;
        scroll.replaceChildren();
        note.hidden = true;
        status.hidden = false;
        status.textContent = '对比数据读取失败';
      } finally {
        if (seq === sequence) {
          finishOpening();
          panel.removeAttribute('aria-busy');
        }
      }
    }

    function identity(el, run) {
      el.querySelector('.column-name').textContent = title(run);
      el.querySelector('.platform').textContent = [platformLabels[run.platform] || '平台信息未记录', run.mtime].filter(Boolean).join(' · ');
    }

    const fmt = (value, digits) => value.toLocaleString('zh-CN', {minimumFractionDigits:digits, maximumFractionDigits:digits});
    function difference(metric) {
      const [a, b] = metric.values;
      return Number.isFinite(a) && Number.isFinite(b) ? Number((b - a).toFixed(metric.digits)) : null;
    }
    function setDifference(cell, m, delta) {
      const direction = Math.sign(delta || 0);
      const color = Math.abs(delta) <= Math.abs(m.values[0]) * .01 ? 0 : direction * m.better;
      cell.className = 'cmp-delta ' + (delta === null ? 'missing' : color > 0 ? 'better' : color < 0 ? 'worse' : 'neutral');
      cell.textContent = delta === null ? '—' : (direction > 0 ? '↑ +' : direction < 0 ? '↓ −' : '') +
        fmt(Math.abs(delta), m.digits) + ' ' + (m.unit === '%' ? '百分点' : m.unit);
    }

    function buildTable() {
      const table = node('table');
      table.setAttribute('aria-label', '报告差异');
      const head = table.createTHead().insertRow();
      head.append(node('th', '指标'));
      names.forEach((name, i) => {
        const th = node('th'), info = node('div', null, 'report-identity');
        info.append(node('span', null, 'column-name'), node('span', null, 'platform'));
        identity(info, lookup(name));
        th.append(node('span', role(i), 'role'), info);
        head.append(th);
      });
      head.append(node('th', '差值  B − A'));
      for (const th of head.cells) th.scope = 'col';
      const body = table.createTBody();
      for (const [group, metrics] of groups) {
        let heading;
        for (const m of metrics) {
          const delta = difference(m);
          if (only.checked && (delta === null || delta === 0)) continue;
          if (!heading) {
            heading = body.insertRow();
            heading.className = 'group';
            const label = node('th', group);
            label.colSpan = 4;
            heading.append(label);
          }
          const row = body.insertRow(), label = node('th', m.label);
          row.dataset.metric = m.key;
          row.className = 'cmp-row';
          label.scope = 'row';
          row.append(label);
          for (const [i, value] of m.values.entries()) {
            const text = Number.isFinite(value) ? fmt(value, m.digits) + ' ' + m.unit : '—';
            const reading = node('span', text, 'pair-value');
            if (m.titles?.[i]) reading.title = m.titles[i];
            row.insertCell().append(reading);
          }
          setDifference(row.insertCell(), m, delta);
        }
      }
      if (!body.rows.length) {
        const empty = body.insertRow().insertCell();
        empty.colSpan = 4;
        empty.className = 'empty';
        empty.textContent = '没有数值变化';
      }
      return table;
    }

    // 筛选从可见高度和行位置续播。原生横向滚动留在同一容器，纵向交给报告主区。
    function renderTable(filter, replacement = -1) {
      endSwap();
      // 首次加载没有旧表。仅在更新现有表格时测量位置。
      const left = scroll.firstChild ? scroll.scrollLeft : 0;
      const start = filter && motion.matches ? scroll.getBoundingClientRect() : null;
      const previous = new Map();
      if (motion.matches && (filter || replacement >= 0)) {
        for (const row of scroll.querySelectorAll('tbody tr')) {
          previous.set(row.dataset.metric || row.textContent, row);
        }
      }
      const tops = new Map();
      if (filter) previous.forEach((row, key) => tops.set(key, row.getBoundingClientRect().top - start.top));
      if (scroll.firstChild) scroll.getAnimations().forEach(animation => animation.cancel());
      const table = buildTable();
      scroll.replaceChildren(table);
      if (left) scroll.scrollLeft = left;
      if (!motion.matches) return;
      if (filter) {
        const end = scroll.getBoundingClientRect();
        const timing = {duration:160, easing:'ease-out', fill:'backwards'};
        if (Math.abs(start.height - end.height) > .5) {
          scroll.animate([{height:start.height + 'px'}, {height:end.height + 'px'}], timing);
        }
        for (const row of table.tBodies[0].rows) {
          const old = tops.get(row.dataset.metric || row.textContent);
          if (old == null) row.animate([{opacity:.24}, {opacity:1}], {duration:140, easing:'ease-out'});
          else {
            const shift = old - (row.getBoundingClientRect().top - end.top);
            if (Math.abs(shift) > 1) row.animate([{transform:'translateY(' + shift + 'px)'}, {transform:'none'}], timing);
          }
        }
      } else if (replacement >= 0) {
        const fade = el => el.animate([{opacity:.62}, {opacity:1}], {duration:155, easing:'ease-out'});
        const index = replacement + 1;
        fade(table.tHead.rows[0].cells[index].querySelector('.report-identity'));
        for (const row of table.querySelectorAll('.cmp-row')) {
          const before = previous.get(row.dataset.metric);
          for (const i of [index, 3]) {
            if (before?.cells[i].textContent !== row.cells[i].textContent) fade(row.cells[i]);
          }
        }
      }
    }

    function endSwap() {
      if (!flight) return;
      for (const animation of flight.animations) animation.cancel();
      flight = null;
    }

    function swapReports() {
      const table = scroll.querySelector('table');
      if (!table || swap.disabled) return;
      const headers = table.querySelectorAll('.report-identity');
      const labels = slots.querySelectorAll('.slot-name');
      const span = headers[1].parentElement.getBoundingClientRect().right - headers[0].parentElement.getBoundingClientRect().right;
      const rise = labels[1].parentElement.getBoundingClientRect().top - labels[0].parentElement.getBoundingClientRect().top;
      const progress = flight?.clock.effect.getComputedTiming().progress;
      const from = progress == null ? 0 : 1 - progress;
      const front = flight?.front || names[0];
      endSwap();

      names.reverse();
      const columns = [[],[]], deltas = [], picks = [], metrics = new Map();
      // 一并交换当前被筛掉的行，恢复全部指标时沿用新的 A/B 方向。
      for (const [,items] of groups) for (const item of items) {
        item.values.reverse();
        item.titles?.reverse();
        metrics.set(item.key, item);
      }
      for (const row of table.querySelectorAll('.cmp-row')) {
        const m = metrics.get(row.dataset.metric);
        const left = row.cells[1].firstElementChild, right = row.cells[2].firstElementChild;
        [left.textContent, right.textContent] = [right.textContent, left.textContent];
        if (m.titles) [left.title, right.title] = [m.titles[0] || '', m.titles[1] || ''];
        columns[0].push(left);
        columns[1].push(right);
        const cell = row.cells[3], delta = difference(m);
        setDifference(cell, m, delta);
        if (delta) deltas.push(cell);
      }
      names.forEach((name, i) => {
        const run = lookup(name);
        identity(headers[i], run);
        labels[i].textContent = labels[i].title = title(run);
        const remove = labels[i].nextElementSibling;
        remove.title = '移除 ' + role(i) + '：' + title(run);
        remove.setAttribute('aria-label', remove.title);
        const button = pick(name);
        if (button) {
          syncPick(button, name);
          picks.push(button.firstElementChild);
        }
      });
      if (!motion.matches || from > .995) return;
      // 两列数值沿相反方向走弧线，表头和左栏名称同步。连点时从当前进度折返。
      const compact=span<180;

      const duration=Math.round(230*Math.sqrt(1-from));
      const timing={duration,easing:from?'cubic-bezier(.16,.64,.28,1)':'cubic-bezier(.36,.01,.22,1)'};
      const animations=[];
      function play(el,frames){
        const anim=el.animate(frames,timing);
        animations.push(anim);
        return anim;
      }
      const path=fn=>Array.from({length:17},(_,i)=>{
        const p=from+(1-from)*i/16;
        return fn(1-p,Math.sin(Math.PI*p)**2);
      });
      names.forEach((name,i)=>{
        const direction=i?-1:1, ahead=name===front;
        const values=path((remaining,cross)=>({
          transform:'translate3d('+direction*span*remaining+'px,'+(ahead?-8:8)*(compact?1-(1-cross)**4:cross)+'px,0)',
          opacity:ahead?1:1-.34*cross
        }));
        for(const el of columns[i])play(el,values);
        // Let the leading heading pass in front without superimposing two names.
        play(headers[i],path((remaining,cross)=>({
          transform:'translate3d('+direction*span*remaining+'px,'+(ahead?-2:2)*cross+'px,0)',
          zIndex:ahead?2:1,opacity:ahead?1:Math.max(0,1-(compact?4:2.1)*cross)
        })));
        play(labels[i],path((remaining,cross)=>({
          transform:'translate3d('+(ahead?4:-4)*cross+'px,'+direction*rise*remaining+'px,0)',
          zIndex:ahead?2:1,opacity:ahead?1:Math.max(0,1-2.25*cross)
        })));
      });
      for(const cell of deltas)play(cell,[{opacity:.32},{opacity:.46,offset:.42},{opacity:1}]);
      for(const mark of picks)play(mark,[{opacity:.32},{opacity:1}]);
      const spin=front===names[1]?1:-1;
      const clock=play(swap.querySelector('svg'),[{transform:'rotate('+(-180*spin*(1-from))+'deg)'},{transform:'rotate(0)'}]);
      flight={front,clock,animations};
      clock.finished.then(()=>{if(flight?.clock===clock)flight=null;},()=>{});
    }

    motion.addEventListener('change', () => {
      if (motion.matches) return;
      endSwap();
      reportMotion?.cancel();
      for (const root of [panel, selection]) root.getAnimations({subtree:true}).forEach(a => a.cancel());
    });
    only.onchange = () => renderTable(true);
    swap.onclick = swapReports;
    document.getElementById('cmp-close').onclick = () => {
      const trigger = origin?.trigger;
      select([]);
      const target = !drawer.inert && trigger && pick(trigger);
      (target || drawerToggle).focus({preventScroll:true});
    };
    return {
      isOpen, toggle, syncPick, syncRuns,
      close() { if (isOpen()) select([]); },
      rename(oldName, newName) {
        names = names.map(name => name === oldName ? newName : name);
      }
    };
  }

  // 筛选控件：输入、切换和清除均即时过滤。
  function syncReportPlatformTag(tag, platform) {
    tag.classList.toggle('is-filter-match', !!platform && tag.dataset.reportPlatform === platform);
  }

  function syncHistoryPlatformFilter() {
    var select = document.getElementById('filter-platform');
    var widths = {'': 77, android: 78, ios: 48, harmonyos: 84};
    select.closest('.filter-system').style.setProperty('--system-width', (widths[select.value] || 77) + 'px');
    document.querySelectorAll('.report-header-platform').forEach(function (tag) {
      syncReportPlatformTag(tag, select.value);
    });
    window.PerfSelect.sync();
  }

  function mountHistoryDateFilter() {
    const wrap = document.getElementById('filter-date-wrap');
    const picker = document.getElementById('filter-calendar');
    const panels = Array.from(picker.querySelectorAll('.filter-calendar-month'));
    const inputs = ['filter-start', 'filter-end'].map(id => document.getElementById(id));
    const triggers = ['filter-start-button', 'filter-end-button', 'filter-calendar-toggle'].map(id => document.getElementById(id));
    const captions = ['开始日期', '结束日期'];
    const apply = document.getElementById('filter-date-apply');
    const error = document.getElementById('filter-date-error');
    let opener = null, draft = [], months = [], listeners = null, positionFrame = 0;

    // A local calendar day stays the same through time-zone and daylight-saving changes.
    function localDay(year, month, day) {
      const date = new Date(0);
      date.setFullYear(year, month, day);
      date.setHours(12, 0, 0, 0);
      return date;
    }
    function iso(date) {
      return String(date.getFullYear()).padStart(4, '0') + '-' +
        String(date.getMonth() + 1).padStart(2, '0') + '-' + String(date.getDate()).padStart(2, '0');
    }
    function storedDays() {
      return inputs.map(input => {
        if (!input.value) return null;
        const [year, month, day] = input.value.split('-').map(Number);
        return localDay(year, month - 1, day);
      });
    }
    function syncLabels() {
      (opener ? draft : storedDays()).forEach((date, side) => {
        const label = date ? String(date.getFullYear()).padStart(2, '0').slice(-2) + '/' +
          (date.getMonth() + 1) + '/' + date.getDate() : '';
        triggers[side].textContent = label || captions[side];
        triggers[side].setAttribute('aria-label', '选择' + captions[side] + (label ? ' ' + label : ''));
      });
    }

    function positionPicker() {
      positionFrame = 0;
      const anchor = wrap.closest('.filter-bar').getBoundingClientRect();
      const view = window.visualViewport;
      const edge = 8;
      const left = (view ? view.offsetLeft : 0) + edge;
      const top = (view ? view.offsetTop : 0) + edge;
      const right = left + (view ? view.width : document.documentElement.clientWidth) - 2 * edge;
      const bottom = top + (view ? view.height : window.innerHeight) - 2 * edge;
      if (anchor.bottom < top || anchor.top > bottom) {
        close(false);
        return;
      }
      picker.style.maxWidth = Math.max(1, right - left) + 'px';
      const preferred = picker.scrollHeight + picker.offsetHeight - picker.clientHeight;
      const below = bottom - anchor.bottom - 4;
      const above = anchor.top - 4 - top;
      const opensUp = below < preferred && above > below;
      const room = Math.max(below, above) < 150 ? bottom - top : (opensUp ? above : below);
      const height = Math.min(preferred, room);
      const y = opensUp ? anchor.top - height - 4 : anchor.bottom + 4;
      picker.style.maxHeight = Math.max(1, room) + 'px';
      picker.style.top = Math.max(top, Math.min(y, bottom - height)) + 'px';
      picker.style.left = Math.max(left, Math.min(anchor.left, right - picker.offsetWidth)) + 'px';
    }
    function schedulePosition() {
      if (opener && !positionFrame) positionFrame = requestAnimationFrame(positionPicker);
    }

    function renderMonth(side, focusedDay) {
      const panel = panels[side], month = months[side], year = month.getFullYear(), m = month.getMonth();
      const count = localDay(year, m + 1, 0).getDate();
      const now = iso(new Date());
      const selected = draft[side];
      const tabDay = focusedDay || (selected.getMonth() === m && selected.getFullYear() === year ? selected.getDate() : 1);
      panel.querySelector('.month-nav b').textContent = year + '年 ' + (m + 1) + '月';
      const grid = panel.querySelector('.days');
      const fragment = document.createDocumentFragment();
      for (let blank = (month.getDay() + 6) % 7; blank > 0; blank--) fragment.append(document.createElement('span'));
      for (let day = 1; day <= count; day++) {
        const date = localDay(year, m, day), value = iso(date);
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'day';
        button.dataset.day = day;
        button.textContent = day;
        button.tabIndex = day === tabDay ? 0 : -1;
        button.classList.toggle('selected', +date === +selected);
        button.setAttribute('aria-label', captions[side] + ' ' + value);
        button.setAttribute('aria-pressed', String(+date === +selected));
        if (value === now) {
          button.classList.add('today');
          button.setAttribute('aria-current', 'date');
        }
        fragment.append(button);
      }
      grid.replaceChildren(fragment);
      if (focusedDay) {
        const focused = grid.querySelector('[tabindex="0"]');
        focused.focus({preventScroll:true});
        focused.scrollIntoView({block:'nearest', inline:'nearest'});
      }
      schedulePosition();
    }
    function validate() {
      apply.disabled = draft[0] > draft[1];
      error.textContent = apply.disabled ? '结束日期早于开始日期。' : '';
    }
    function navigate(side, target, focusDay) {
      const year = target.getFullYear();
      if (year < 1 || year > 9999) return;
      months[side] = localDay(year, target.getMonth(), 1);
      renderMonth(side, focusDay ? target.getDate() : null);
    }
    panels.forEach((panel, side) => {
      const arrow = direction => '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5"><path d="' +
        (direction < 0 ? 'M10 3 5 8l5 5' : 'm6 3 5 5-5 5') + '"/></svg>';
      panel.innerHTML = '<div class="caption">' + captions[side] + '</div><div class="month-nav">' +
        '<button type="button" class="arrow" aria-label="' + captions[side] + ' 上个月">' + arrow(-1) + '</button><b></b>' +
        '<button type="button" class="arrow" aria-label="' + captions[side] + ' 下个月">' + arrow(1) + '</button></div>' +
        '<div class="week" aria-hidden="true">' + Array.from('一二三四五六日', d => '<span>' + d + '</span>').join('') +
        '</div><div class="days"></div>';
      panel.querySelectorAll('.arrow').forEach((button, index) => button.addEventListener('click', () => {
        const month = months[side];
        navigate(side, localDay(month.getFullYear(), month.getMonth() + (index ? 1 : -1), 1), false);
      }));
      panel.addEventListener('click', event => {
        const day = event.target.closest('button.day');
        if (!day) return;
        const month = months[side];
        draft[side] = localDay(month.getFullYear(), month.getMonth(), Number(day.dataset.day));
        renderMonth(side, Number(day.dataset.day));
        syncLabels();
        validate();
      });
      panel.addEventListener('keydown', event => {
        const button = event.target.closest('button.day');
        if (!button) return;
        const date = months[side], year = date.getFullYear(), month = date.getMonth(), day = Number(button.dataset.day);
        const offsets = {ArrowLeft:-1, ArrowRight:1, ArrowUp:-7, ArrowDown:7, Home:1-day, End:localDay(year, month+1, 0).getDate()-day};
        let target;
        if (Object.hasOwn(offsets, event.key)) {
          target = localDay(year, month, day + offsets[event.key]);
        } else if (event.key === 'PageUp' || event.key === 'PageDown') {
          const next = month + (event.key === 'PageUp' ? -1 : 1) * (event.shiftKey ? 12 : 1);
          target = localDay(year, next, Math.min(day, localDay(year, next + 1, 0).getDate()));
        } else return;
        event.preventDefault();
        navigate(side, target, true);
      });
    });

    function close(restoreFocus) {
      if (!opener) return;
      const previous = opener;
      opener = null;
      listeners.abort();
      cancelAnimationFrame(positionFrame);
      positionFrame = 0;
      picker.classList.remove('open');
      wrap.classList.remove('editing');
      triggers.forEach(button => button.setAttribute('aria-expanded', 'false'));
      if (restoreFocus) previous.focus({preventScroll:true});
      picker.inert = true;
      syncLabels();
    }
    function open(button) {
      if (button === opener) { close(true); return; }
      if (!opener) {
        const now = new Date(), today = localDay(now.getFullYear(), now.getMonth(), now.getDate());
        draft = storedDays().map(date => date || today);
        months = draft.map(date => localDay(date.getFullYear(), date.getMonth(), 1));
        panels.forEach((panel, side) => renderMonth(side));
        validate();
        listeners = new AbortController();
        const options = {signal:listeners.signal};
        const outside = event => {
          if (!picker.contains(event.target) && !wrap.contains(event.target)) close(false);
        };
        document.addEventListener('pointerdown', outside, options);
        document.addEventListener('focusin', outside, options);
        document.addEventListener('keydown', event => {
          if (event.key === 'Escape') { event.preventDefault(); close(true); }
        }, options);
        document.addEventListener('scroll', schedulePosition, {capture:true, passive:true, signal:listeners.signal});
        window.addEventListener('resize', schedulePosition, options);
        if (window.visualViewport) {
          window.visualViewport.addEventListener('scroll', schedulePosition, options);
          window.visualViewport.addEventListener('resize', schedulePosition, options);
        }
      }
      opener = button;
      picker.inert = false;
      picker.classList.add('open');
      wrap.classList.add('editing');
      triggers.forEach(trigger => trigger.setAttribute('aria-expanded', 'true'));
      syncLabels();
      positionPicker();
      if (opener) {
        const focused = panels[button === triggers[1] ? 1 : 0].querySelector('.day[tabindex="0"]');
        focused.focus({preventScroll:true});
        focused.scrollIntoView({block:'nearest', inline:'nearest'});
      }
    }
    function writeRange(range) {
      inputs.forEach((input, side) => { input.value = range[side] ? iso(range[side]) : ''; });
      close(true);
      // Publish the complete range once, using the same change path as the ISO inputs.
      inputs[0].dispatchEvent(new Event('change', {bubbles:true}));
    }
    inputs.forEach(input => input.addEventListener('change', () => {
      close(false);
      syncLabels();
      applyRunFilters();
    }));
    triggers.forEach(button => button.addEventListener('click', () => open(button)));
    apply.addEventListener('click', () => { if (!apply.disabled) writeRange(draft); });
    document.getElementById('filter-date-clear').addEventListener('click', () => writeRange([]));
    document.getElementById('filter-date-cancel').addEventListener('click', () => close(true));
    picker.hidden = false;
    picker.inert = true;
    syncLabels();
    return function resetHistoryDateFilter() {
      inputs.forEach(input => { input.value = ''; });
      close(false);
      syncLabels();
    };
  }
  var resetHistoryDateFilter = mountHistoryDateFilter();
  syncHistoryPlatformFilter();
  document.getElementById('filter-keyword').addEventListener('input', function () {
    applyRunFilters();
  });
  document.getElementById('filter-platform').addEventListener('change', function () {
    syncHistoryPlatformFilter();
    applyRunFilters();
  });

  window.PerfMetricHelp.mount(document.getElementById('android-metric-help'),'android','history');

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

  var drawer = document.getElementById('run-list');
  var drawerToggle = document.getElementById('history-drawer-toggle');
  var drawerPin = document.getElementById('history-drawer-pin');
  var inspector = document.getElementById('history-inspector');
  var inspection = inspector.querySelector('.inspector-content');
  var unlock = null;
  var pinned = false;
  try { pinned = localStorage.getItem('perfcollect_history_drawer_pinned') === '1'; } catch (_) {}
  function openDrawer(open) {
    document.body.classList.toggle('history-drawer-open', open);
    drawer.inert = !open;
    drawerToggle.setAttribute('aria-expanded', String(open));
    drawerToggle.title = open ? '关闭边栏' : '打开边栏';
    drawerToggle.setAttribute('aria-label', drawerToggle.title);
    if (!open && drawer.contains(document.activeElement)) drawerToggle.focus({preventScroll:true});
  }
  function pinDrawer(value) {
    pinned = value;
    document.body.classList.toggle('history-drawer-pinned', value);
    drawerPin.setAttribute('aria-pressed', String(value));
    drawerPin.title = value ? '取消固定' : '固定边栏';
    drawerPin.setAttribute('aria-label', drawerPin.title);
  }
  pinDrawer(pinned);
  openDrawer(pinned || !location.hash.startsWith('#name='));
  drawerToggle.onclick = () => openDrawer(drawer.inert);
  drawerPin.onclick = function () {
    pinDrawer(!pinned);
    try { localStorage.setItem('perfcollect_history_drawer_pinned', pinned ? '1' : '0'); } catch (_) {}
  };
  document.addEventListener('pointerdown', function(e) {
    if (e.target.closest('#compare-panel') && matchMedia('(min-width:900px)').matches) return;
    if (!pinned && !drawer.inert && !drawer.contains(e.target) && !drawerToggle.contains(e.target)
        && !e.target.closest('dialog,[role="dialog"],.perf-select-menu')) openDrawer(false);
  });
  var historyOverviewMotion;
  function finishHistoryOverview() {
    if (!historyOverviewMotion) return;
    var motion = historyOverviewMotion;
    historyOverviewMotion = null;
    clearTimeout(motion.timer);
    motion.animations.forEach(animation => animation.cancel());
    motion.ghost?.remove();
    motion.summary.classList.remove('history-overview-changing','history-overview-held');
    motion.summary.style.removeProperty('--overview-held-height');
    reportMain.classList.remove('history-overview-moving');
  }
  function captureOverviewAnchor() {
    var top = reportMain.getBoundingClientRect().top;
    var summary = Array.from(reportMain.querySelectorAll('.summary[data-overview-split]'))
      .find(el => !el.classList.contains('history-overview-ghost') && el.getClientRects().length);
    if (!summary || summary.getBoundingClientRect().bottom > top) return null;
    for (const plot of reportMain.querySelectorAll('.report-reveal .chart')) {
      var rect = plot.getBoundingClientRect();
      if (rect.height && rect.bottom > top) {
        reportMain.classList.add('history-overview-anchoring');
        return {plot,top:rect.top};
      }
    }
    return null;
  }
  function updateHistoryOverview(open, animate) {
    var summary = Array.from(reportMain.querySelectorAll('.summary[data-overview-split]'))
      .find(el => !el.classList.contains('history-overview-ghost') && el.getClientRects().length);
    if (!summary) { finishHistoryOverview(); return; }
    var frames = Number(summary.dataset.overviewSplit);
    var items = Array.from(summary.querySelectorAll(':scope > .item'));
    var resources = items.length - frames;
    var view = reportMain.getBoundingClientRect();
    var layout = getComputedStyle(reportMain.parentElement);
    var inset = parseFloat(layout.paddingLeft) + parseFloat(layout.paddingRight);
    var fullWidth = reportMain.parentElement.clientWidth - inset;
    var docked = window.matchMedia('(min-width: 901px)').matches;
    var dockWidth = docked ? inspector.offsetWidth + (parseFloat(getComputedStyle(inspector).right) || 0) : 0;
    var split = frames > 0 && resources > 0 && open && docked &&
      items.length >= 10 && (fullWidth - dockWidth - 18) / items.length < 100;
    if (split === summary.classList.contains('history-overview-split')) return;
    var measure = summary.getBoundingClientRect();
    var scroll = reportMain.scrollTop;
    var aboveViewport = measure.bottom <= view.top;
    var visible = measure.top < view.bottom && !aboveViewport;
    var motionAllowed = animate && visible && !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var ghost;
    if (motionAllowed) {
      var previous = historyOverviewMotion?.ghost;
      ghost = previous && Number(getComputedStyle(previous).opacity) > .5
        ? previous.cloneNode(true) : summary.cloneNode(true);
      ghost.querySelector('.history-overview-ghost')?.remove();
      ghost.removeAttribute('id');
      ghost.querySelectorAll('[id],[data-metric]').forEach(el => {
        el.removeAttribute('id');
        el.removeAttribute('data-metric');
      });
      ghost.classList.remove('history-overview-changing');
      ghost.classList.add('history-overview-ghost');
      ghost.inert = true;
      ghost.setAttribute('aria-hidden', 'true');
    }
    finishHistoryOverview();
    reportMain.classList.add('history-overview-moving');
    if (split) {
      var needed = [0, 0];
      for (const item of items) {
        var range = document.createRange();
        range.selectNodeContents(item.querySelector('.v'));
        var group = item.hasAttribute('data-overview-resource') ? 1 : 0;
        needed[group] = Math.max(needed[group], range.getBoundingClientRect().width + 20);
      }
      var floor = Math.max(needed[0] * frames, needed[1] * resources);
      summary.style.setProperty('--overview-split-track', floor / (frames * resources) + 'px');
    }
    summary.classList.toggle('history-overview-split', split);
    // The dock can still be at an intermediate width when we receive a release.
    // Measure the summary once in the destination width, before the next paint.
    var targetWidth = measure.width + fullWidth - (open ? dockWidth : 0) - reportMain.offsetWidth;
    var inlineSize = summary.style.inlineSize, maxInlineSize = summary.style.maxInlineSize;
    summary.style.maxInlineSize = 'none';
    summary.style.inlineSize = Math.max(1,targetWidth)+'px';
    var height = summary.getBoundingClientRect().height;
    summary.style.inlineSize = inlineSize;
    summary.style.maxInlineSize = maxInlineSize;
    if (!motionAllowed) {
      if (aboveViewport) {
        if (animate && docked && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
          summary.style.setProperty('--overview-held-height',height+'px');
          summary.classList.add('history-overview-held');
          historyOverviewMotion = {summary,animations:[],timer:setTimeout(finishHistoryOverview,280)};
        }
        reportMain.scrollTop = scroll + height - measure.height;
      }
      reportMain.classList.remove('history-overview-moving');
      return;
    }
    summary.classList.add('history-overview-changing');
    summary.append(ghost);
    ghost.scrollLeft = summary.scrollLeft;
    var duration = 240;
    var animations = [
      summary.animate([{height:measure.height+'px'},{height:height+'px'}],
        {duration,easing:'cubic-bezier(.2,.76,.27,1)',fill:'both'}),
      ghost.animate([{opacity:1},{opacity:0,offset:.29},{opacity:0}], {duration,fill:'both'})
    ];
    for (const item of items) {
      animations.push(item.animate([{opacity:0},{opacity:0,offset:.29},{opacity:1,offset:.85},{opacity:1}],
        {duration,fill:'both'}));
    }
    var state = historyOverviewMotion = {summary,ghost,animations};
    animations[0].finished.then(() => {
      if (historyOverviewMotion === state) finishHistoryOverview();
    }, () => {});
  }
  function showInspection(snapshot, release) {
    var wasOpen = !inspector.inert;
    var dockChanged = wasOpen !== !!snapshot;
    var anchor = dockChanged && typeof captureOverviewAnchor === 'function' ? captureOverviewAnchor() : null;
    unlock = snapshot ? release : null;
    inspector.inert = !snapshot;
    document.body.classList.toggle('history-inspecting', !!snapshot);
    if (dockChanged && typeof updateHistoryOverview === 'function') updateHistoryOverview(!!snapshot, true);
    if (anchor) {
      reportMain.scrollTop += anchor.plot.getBoundingClientRect().top - anchor.top;
      requestAnimationFrame(() => reportMain.classList.remove('history-overview-anchoring'));
    }
    if (!snapshot) return;
    var title = inspection.firstElementChild;
    if (!title) { title=document.createElement('div'); title.className='pin-snapshot-label'; inspection.append(title); }
    var timeLabel = 'T = '+snapshot.t;
    if (title.textContent !== timeLabel) {
      title.textContent = timeLabel;
      if (wasOpen && title.animate && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        if (title.markerAnimation) title.markerAnimation.cancel();
        title.markerAnimation = title.animate([
          {opacity:.85, transform:'scaleX(1)'},
          {opacity:0, transform:'scaleX(.15)'}
        ], {duration:180, easing:'ease-out', pseudoElement:'::after'});
      }
    }
    snapshot.groups.forEach(function(group,i) {
      var row = inspection.children[i+1];
      if (!row) {
        row=document.createElement('div'); row.className='pin-snapshot-row';
        var label=document.createElement('span'), values=document.createElement('span');
        label.className='pin-snapshot-name'; values.className='pin-snapshot-text';
        row.append(label,values); inspection.append(row);
      }
      row.firstChild.textContent=group.name;
      var box=row.lastChild, parts=group.items || [{text:group.text}];
      parts.forEach(function(item,index){
        var line=box.children[index];
        if(!line){
          line=document.createElement('span');
          box.append(line);
        }
        if(item.value == null){
          if(line.children.length || line.textContent!==item.text)line.textContent=item.text;
          line.style.color=item.color || '';
          return;
        }
        if(!line.children.length){
          line.textContent='';
          line.style.color='';
          ['pin-reading-name','pin-reading-value','pin-reading-note'].forEach(function(className){
            var part=document.createElement('span');part.className=className;line.append(part);
          });
        }
        var name=line.children[0], value=line.children[1], note=line.children[2];
        var label=item.label ? item.label+' ' : '';
        if(name.textContent!==label)name.textContent=label;
        if(value.textContent!==(item.value || ''))value.textContent=item.value || '';
        value.style.color=item.color || '';
        if(note.textContent!==(item.note || ''))note.textContent=item.note || '';
      });
      while(box.children.length>parts.length)box.lastChild.remove();
    });
    while(inspection.children.length>snapshot.groups.length+1)inspection.lastChild.remove();
  }
  window.PerfCharts.presentHistoryPin=showInspection;
  window.PerfCharts.setPinHook(s=>showInspection(s,window.PerfCharts.clearPin));
  document.getElementById('inspector-close').onclick=()=>{if(unlock)unlock();};
  document.addEventListener('keydown',function(e){
    if(e.key!=='Escape'||e.defaultPrevented||document.querySelector('dialog[open]')||e.target.closest('input,select,[role="dialog"]'))return;
    if(unlock)unlock();else if(!drawer.inert)openDrawer(false);
  });

  // During a dock transition ECharts retains its own coordinate space for
  // picking. Only the plot interior changes scale. Move text at native width.
  var reportMain = document.querySelector('.report-main');
  window.addEventListener('resize', () => updateHistoryOverview(!inspector.inert, false));
  window.matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change', event => {
    if (event.matches) finishHistoryOverview();
  });
  var lastMainWidth = reportMain.clientWidth;
  var settleTimer;
  var movingPlots = new Map();
  function finishPlotMotion(el) {
    var motion = movingPlots.get(el);
    if (!motion) return;
    motion.layer.style.opacity = motion.opacity;
    motion.cover.remove();
    motion.ctx.canvas.width = 0;
    delete el.__historyGridMotion;
    movingPlots.delete(el);
  }
  function plotTicks(model,grid) {
    // Android FPS uses a hidden numeric axis for the frame windows and a
    // visible category axis for the timeline. Slice at the latter's ticks.
    var primary = model.getComponent('xAxis');
    var axis = (primary?.get('show') === false ? model.getComponent('xAxis',1) : primary)?.axis;
    if (!axis) return [];
    return axis.getViewLabels().map(label => ({
      x:axis.toGlobalCoord(axis.dataToCoord(label.tickValue)),
      text:label.formattedLabel
    })).filter(t => t.x >= grid.x - 1 && t.x <= grid.x + grid.width + 1);
  }

  // A new ECharts tick interval is available only after the final resize.
  // Animate narrow text strips independently, never the plot or its readings.
  var tickTransitions = new WeakMap();
  function transitionTicks(chart, motion) {
    var model = chart.getModel(), grid = model.getComponent('grid')?.coordinateSystem?.getRect();
    if (!grid?.width || !motion.ticks.length || !motion.cover.animate) return;
    var ticks = plotTicks(model,grid), width = chart.getWidth();
    var previous = motion.ticks.map(t => ({
      x:grid.x + (t.x-motion.left) * grid.width / motion.grid.width, text:t.text
    }));
    function same(a,b) { return a.text === b.text && Math.abs(a.x-b.x) < 1; }
    if (!ticks.length || (ticks.length === previous.length && ticks.every((t,i) => same(t,previous[i])))) return;

    var el = chart.getDom(), layer = motion.layer, ratio = motion.ratio;
    var y = Math.round(grid.y + grid.height) + 1, h = chart.getHeight() - y;
    if (h <= 0 || layer.parentElement !== el) return;
    var band = document.createElement('div');
    band.className = 'history-tick-motion';
    band.style.height = h + 'px';
    band.setAttribute('aria-hidden','true');
    function strip() {
      var canvas = document.createElement('canvas');
      canvas.width = Math.round(width * ratio);
      canvas.height = Math.round(h * ratio);
      band.appendChild(canvas);
      return canvas.getContext('2d');
    }
    var fixed = strip(), outgoing = strip(), incoming = strip();
    if (!fixed || !outgoing || !incoming) return;
    // Keep common anchors stationary. Slice between neighboring ticks so
    // even asynchronous axes use their own native formatter and pixel ratio.
    function copy(labels,other,sources,target) {
      var from = 0;
      labels.forEach(function(label,i) {
        var to = i+1 < labels.length ? Math.round((label.x+labels[i+1].x)*ratio/2) : fixed.canvas.width;
        var shared = other.some(t => same(label,t));
        var ctx = shared ? fixed : target;
        if ((!shared || target === incoming) && to > from) {
          sources.forEach(function(source) {
            ctx.drawImage(source,from,source.height-ctx.canvas.height,to-from,ctx.canvas.height,
              from,0,to-from,ctx.canvas.height);
          });
        }
        from = to;
      });
    }
    copy(previous,ticks,[motion.ctx.canvas],outgoing);
    // resize updates the model before ZRender repaints. Finish its queued
    // paint once, or the incoming strip would still contain the old ticks.
    chart.getZr().flush();
    copy(ticks,previous,Array.from(layer.querySelectorAll('canvas')),incoming);
    var clip = layer.style.clipPath;
    layer.style.clipPath = 'inset(0 0 '+h+'px)';
    el.appendChild(band);
    var leave = outgoing.canvas.animate([{opacity:1},{opacity:0,transform:'translateY(-2px)'}],
      {duration:70,easing:'ease-in',fill:'forwards'});
    var enter = incoming.canvas.animate([{opacity:0,transform:'translateY(2px)'},{opacity:1,transform:'none'}],
      {delay:65,duration:105,easing:'ease-out',fill:'both'});
    function finish() {
      if (tickTransitions.get(el) !== finish) return;
      tickTransitions.delete(el);
      layer.style.clipPath = clip;
      chart.off('datazoom',finish);
      leave.cancel();
      enter.cancel();
      band.remove();
    }
    tickTransitions.set(el,finish);
    chart.on('datazoom',finish);
    enter.finished.then(finish,finish);
  }
  function startPlotMotion(chart, el) {
    tickTransitions.get(el)?.();
    var model = chart.getModel();
    var grid = model.getComponent('grid')?.coordinateSystem?.getRect();
    var layer = chart.getZr().painter.getViewportRoot();
    var sources = Array.from(layer.querySelectorAll('canvas')).filter(c => c.width && c.height);
    if (!grid?.width || !sources.length) return;
    var width = chart.getWidth(), height = chart.getHeight();
    if (!width || !height) return;
    var ratio = sources[0].width / width;
    var cover = document.createElement('div'), canvas = document.createElement('canvas');
    cover.className = 'history-plot-motion';
    cover.setAttribute('aria-hidden','true');
    // One reusable buffer for the widest frame, clipped to the moving card.
    canvas.width = Math.ceil(Math.max(width,reportMain.parentElement.clientWidth) * ratio);
    canvas.height = sources[0].height;
    canvas.style.width = canvas.width / ratio + 'px';
    canvas.style.height = height + 'px';
    var ctx = canvas.getContext('2d');
    if (!ctx) return;
    var ticks = plotTicks(model,grid);
    var motion = {width, height, left:grid.x, scale:1, grid, ticks, layer, sources, cover, ctx, ratio, opacity:layer.style.opacity};
    cover.appendChild(canvas);
    el.appendChild(cover);
    layer.style.opacity = '0';
    movingPlots.set(el,motion);
    el.__historyGridMotion = motion;
    return motion;
  }
  function paintPlotMotion(motion, delta) {
    var {ctx, ratio, width, height, grid, ticks} = motion;
    var left = Math.round(grid.x), right = Math.round(grid.x + grid.width);
    // Leave the outermost y tick labels intact on both sides of the grid.
    var top = Math.round(grid.y) - 7, bottom = Math.round(grid.y + grid.height) + 7;
    motion.scale = 1 + delta / grid.width;
    ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
    motion.sources.forEach(function(source) {
      function strip(x, y, w, h, to, span = w) {
        if (w <= 0 || h <= 0) return;
        ctx.drawImage(source, x*ratio,y*ratio,w*ratio,h*ratio, Math.round(to*ratio),y*ratio,span*ratio,h*ratio);
      }
      // Header contains the left axis title, then a right-aligned legend and unit.
      var split = left + 80;
      strip(split,0,width-split,top,split+delta);
      strip(0,0,split,top,0);
      strip(0,top,left,bottom-top,0);
      strip(left,top,right-left,bottom-top,left,right-left+delta);
      strip(right,top,width-right,bottom-top,right+delta);
      // Move each label by its tick's share of the width change.
      var from = 0;
      ticks.forEach(function(tick,i) {
        var x = tick.x;
        var end = i+1 < ticks.length ? Math.round((x+ticks[i+1].x)/2) : width;
        strip(from,bottom,end-from,height-bottom,from+(x-grid.x)*delta/grid.width);
        from = end;
      });
      if (!ticks.length) strip(0,bottom,width,height-bottom,delta);
    });
  }
  function fitVisiblePlots() {
    var view = reportMain.getBoundingClientRect();
    reportMain.querySelectorAll('.chart').forEach(function(el) {
      var chart = echarts.getInstanceByDom(el);
      if (!chart || !el.clientWidth) return;
      var bounds = el.getBoundingClientRect();
      if (bounds.bottom < view.top || bounds.top > view.bottom) return;
      var motion = movingPlots.get(el);
      if (motion && (motion.layer.parentElement !== el || motion.ctx.canvas.width < el.clientWidth * motion.ratio)) {
        finishPlotMotion(el);
        motion = null;
      }
      if (!motion) motion = startPlotMotion(chart,el);
      if (motion && motion.grid.width + el.clientWidth > motion.width)
        paintPlotMotion(motion,el.clientWidth - motion.width);
    });
  }
  function resizePlot(el) {
    var chart = echarts.getInstanceByDom(el), motion = movingPlots.get(el);
    if (!chart || !el.clientWidth || chart.getWidth() === el.clientWidth) {
      finishPlotMotion(el);
      return;
    }
    tickTransitions.get(el)?.();
    try {
      window.PerfCharts.resizeChart(chart,{animation:{duration:0}});
      if (motion && !window.matchMedia('(prefers-reduced-motion: reduce)').matches)
        transitionTicks(chart,motion);
    } finally {
      finishPlotMotion(el);
    }
  }
  var deferredPlots = new IntersectionObserver(function(entries) {
    entries.forEach(function(entry) {
      if (!entry.isIntersecting) return;
      deferredPlots.unobserve(entry.target);
      resizePlot(entry.target);
    });
    window.PerfCharts.refreshPinPosition();
  }, {root:reportMain, rootMargin:'100px'});
  function settlePlotWidths() {
    clearTimeout(settleTimer);
    lastMainWidth = reportMain.clientWidth;
    deferredPlots.disconnect();
    var view = reportMain.getBoundingClientRect();
    reportMain.querySelectorAll('.chart').forEach(function(el) {
      if (!echarts.getInstanceByDom(el) || !el.clientWidth) return;
      var bounds = el.getBoundingClientRect();
      if (bounds.bottom >= view.top && bounds.top <= view.bottom) resizePlot(el);
      else deferredPlots.observe(el);
    });
    movingPlots.forEach((_, el) => finishPlotMotion(el));
    window.PerfCharts.refreshPinPosition();
  }
  new ResizeObserver(function () {
    var width = reportMain.clientWidth;
    if (width === lastMainWidth) return;
    lastMainWidth = width;
    clearTimeout(settleTimer);
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      settlePlotWidths();
      return;
    }
    fitVisiblePlots();
    settleTimer = setTimeout(settlePlotWidths, 100);
  }).observe(reportMain);
  reportMain.addEventListener('transitionend', function(event) {
    if (event.target === reportMain && event.propertyName === 'margin-right') settlePlotWidths();
  });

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
    var name = window.PerfReportActions.linkedName();
    if (name) selectRun(name);
  })();
})();
