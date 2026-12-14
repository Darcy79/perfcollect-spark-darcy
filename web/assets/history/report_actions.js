/* 本机报告操作：看板内可用；单独拷走的 HTML 不猜测端口或报告路径。 */
(function () {
  'use strict';
  // Both the history index and server-hosted standalone reports own a lease.
  // A copied file:// report remains entirely offline.
  if (!window.PerfHistorySession && window.location && window.location.protocol === 'http:' &&
      ['127.0.0.1', 'localhost', '::1'].indexOf(window.location.hostname) >= 0 && window.fetch) {
    window.PerfHistorySession = window.fetch('/api/history-session').then(function (reply) {
      return reply.ok ? reply.json() : null;
    }).then(function (session) {
      if (!session || !session.managed) return null;
      var lease = '/api/history-lease?client=' + encodeURIComponent(crypto.randomUUID());
      function touch() { window.fetch(lease, {method: 'POST'}).catch(function () {}); }
      touch(); setInterval(touch, 25000);
      window.addEventListener('pageshow', touch);
      window.addEventListener('pagehide', function () { navigator.sendBeacon(lease + '&close=1', ''); });
      document.addEventListener('visibilitychange', function () { if (!document.hidden) touch(); });
      return session;
    }).catch(function () { return null; });
  }
  // Only the history page starts reads before ECharts runs. A direct link
  // names exactly one report. With no link, filtering still chooses the report.
  function linkedName() {
    var match = window.location.hash.match(/^#name=(.+)$/);
    try { return match ? decodeURIComponent(match[1]) : ''; }
    catch (_) { return ''; }
  }
  function requestRows(name) {
    return window.fetch('/api/report?view=charts&name=' + encodeURIComponent(name) + '&compact=1')
      .then(function (response) { return response.json(); });
  }
  function requestRuns() {
    return window.fetch('/api/runs').then(function (response) { return response.json(); });
  }
  var firstList, firstRows, firstName;
  if (document.currentScript?.hasAttribute('data-history-entry') && window.location.protocol === 'http:') {
    firstList = requestRuns();
    firstName = linkedName();
    if (firstName) firstRows = requestRows(firstName);
    // Record early failures until report.js attaches its normal error handlers.
    firstList.catch(function () {});
    if (firstRows) firstRows.catch(function () {});
  }
  function readRuns() {
    var list = firstList;
    firstList = null;
    return list || requestRuns();
  }
  function readRows(name) {
    var rows = name === firstName && firstRows;
    firstRows = null;
    return rows || requestRows(name);
  }

  var OFFLINE = '需要在本工具看板中打开报告，才能定位目录或下载 ZIP。';
  var pendingZips = new Map();
  var preparingText = '正在准备 ZIP…';

  function reportNameFromLocation(loc) {
    if (!loc || loc.protocol !== 'http:' ||
        ['localhost', '127.0.0.1', '::1'].indexOf(loc.hostname) < 0 ||
        loc.pathname !== '/api/raw') return null;
    var query = new URLSearchParams(loc.search || '');
    var name = query.get('name');
    if (!name || !name.endsWith('.html') ||
        name.split(/[\\/]/).some(function (part) { return part === '..'; })) return null;
    // 批次页可临时生成，目录和 ZIP 操作都应定位实际存在的主报告。
    return query.get('batch') === '1' ? zipName(name) : name;
  }

  function zipName(name) { return name.replace(/\.html$/, '.jsonl'); }

  function zipButtonState(button, busy) {
    button.disabled = busy;
    button.setAttribute('aria-busy', String(busy));
    button.textContent = busy ? preparingText : button.dataset.zipLabel;
  }

  function bindZip(button, name, notify, onStarted) {
    button.dataset.zipLabel = button.textContent;
    button.dataset.reportZip = name ? zipName(name) : '';
    zipButtonState(button, pendingZips.has(button.dataset.reportZip));
    button.onclick = function () {
      var job = run('zip', name, notify);
      if (onStarted) job.then(function (started) { if (started) onStarted(); });
    };
  }

  function updateZipButtons(name, busy) {
    if (typeof document === 'undefined') return;
    document.querySelectorAll('button[data-report-zip]').forEach(function (button) {
      if (button.dataset.reportZip === name) zipButtonState(button, busy);
    });
  }

  function nativeDownload(href) {
    var link = document.createElement('a');
    link.href = href;
    link.download = '';
    var activation;
    link.addEventListener('click', function (event) { activation = event; }, {once:true});
    document.body.appendChild(link);
    try {
      link.click();
      return !(activation && activation.defaultPrevented);
    } finally { link.remove(); }
  }

  function run(kind, name, notify, fetcher, startDownload) {
    notify = notify || function () {};
    if (!name) {
      notify(OFFLINE, 'err');
      return Promise.resolve(false);
    }
    fetcher = fetcher || window.fetch.bind(window);
    var query = '?name=' + encodeURIComponent(name);
    if (kind === 'folder') {
      return fetcher('/api/open-folder' + query, {method: 'POST'})
        .then(function (response) {
          return response.json().then(function (body) {
            if (!response.ok || !body.ok) throw new Error(body.error || '无法打开报告目录');
            return true;
          });
        })
        .catch(function (error) {
          notify('打开文件夹失败：' + (error.message || '看板服务不可达'), 'err');
          return false;
        });
    }
    if (kind !== 'zip') return Promise.resolve(false);
    var key = zipName(name);
    if (pendingZips.has(key)) return pendingZips.get(key);
    var job = Promise.resolve()
      .then(function () {
        return fetcher('/api/prepare-zip?name=' + encodeURIComponent(key), {method:'POST', cache:'no-store'});
      })
      .then(function (response) {
        return response.json().then(function (body) {
          if (response.status === 404 && body && /^(history only|not found)$/.test(body.error))
            throw new Error('请重启 PerfCollect 并重新打开历史看板以使用新版下载');
          if (!response.ok || !body || !body.ok || typeof body.token !== 'string' || !body.token)
            throw new Error((body && body.error) || '服务未返回可下载的 ZIP');
          if ((startDownload || nativeDownload)('/api/zip?token=' + encodeURIComponent(body.token)) === false)
            throw new Error('下载已取消');
          notify('ZIP 已交给浏览器下载。', 'ok');
          return true;
        });
      })
      .catch(function (error) {
        notify('下载 ZIP 失败：' + (error.message || '看板服务不可达'), 'err');
        return false;
      })
      .finally(function () {
        pendingZips.delete(key);
        updateZipButtons(key, false);
      });
    pendingZips.set(key, job);
    updateZipButtons(key, true);
    notify(preparingText);
    return job;
  }

  window.PerfReportActions = {
    linkedName: linkedName,
    readRuns: readRuns,
    readRows: readRows,
    offlineMessage: OFFLINE,
    reportNameFromLocation: reportNameFromLocation,
    bindZip: bindZip,
    run: run
  };
})();
