// 与 history_compare_contract.cjs 共用临时服务及三端报告，保留 Edge 原生滚动条。
// node tests/frontend/history_compare_interactions.cjs http://127.0.0.1:<port> "<android>" "<ios>" "<harmonyos>"
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function settle(page) {
  await page.evaluate(async () => {
    await new Promise(requestAnimationFrame);
    const roots = document.querySelectorAll('#compare-panel, #compare-replace, #run-list');
    await Promise.allSettled(Array.from(roots).flatMap(el => el.getAnimations({subtree:true}))
      .filter(a => Number.isFinite(a.effect.getComputedTiming().endTime)).map(a => a.finished));
    await new Promise(requestAnimationFrame);
  });
}

// 记录整框和实际结果的入场，即使动画在 Playwright 读取前已经结束也能核对。
async function watchEntry(page) {
  return page.evaluateHandle(() => {
    const slots = document.getElementById('compare-slots');
    const scroll = document.querySelector('#compare-panel .scroll');
    const events = [];
    function expanded(event) {
      if (event.target === slots) events.push('slots');
    }
    slots.addEventListener('animationstart', expanded);
    const animate = scroll.animate;
    scroll.animate = function (...args) {
      const animation = animate.apply(this, args);
      if (animation.id === 'compare-results-enter') {
        const frames = animation.effect.getKeyframes();
        // 结果只淡入和轻移，逐帧改变表格高度会把下方原报告推走。
        const allowed = new Set(['offset','computedOffset','easing','composite','opacity','translate']);
        const fontSize = parseFloat(getComputedStyle(this).fontSize);
        for (const frame of frames) {
          for (const key of Object.keys(frame)) if (!allowed.has(key)) events.push('layout: ' + key);
          if (frame.translate?.split(' ').some(v => Math.abs(parseFloat(v)) > fontSize)) events.push('large translation');
        }
        const visibleChange = animation.effect.getTiming().duration > 0 &&
          frames[0].opacity !== frames.at(-1).opacity;
        events.push(!this.querySelector('tr.cmp-row') ? 'premature' : visibleChange ? 'results' : 'no-op');
      }
      return animation;
    };
    const actions = window.PerfReportActions, read = actions.readRows;
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    actions.readRows = (...args) => Promise.all([read.apply(actions, args), gate]).then(([rows]) => rows);
    return {
      events,
      release() { actions.readRows = read; release(); },
      stop() {
        slots.removeEventListener('animationstart', expanded);
        delete scroll.animate;
      }
    };
  });
}

// 在同一帧内采样交换和中途反向，避免依赖测试机器的帧率。
async function checkSwap(panel, reduced) {
  const read = () => panel.locator('tr.cmp-row').evaluateAll(rows =>
    rows.map(row => Array.from(row.cells, cell => cell.textContent.trim())));
  const initial = await read();
  const number = text => Number.parseFloat(text.replace(/,/g, '').replace(/^↑ \+/, '').replace(/^↓ −/, '-'));
  for (const [key,a,b,delta] of initial) {
    if (a === '—' || b === '—') assert.equal(delta, '—', key);
    else assert.ok(Math.abs(number(b) - number(a) - number(delta)) < 1e-6, key + ' B − A');
  }
  const swap = panel.locator('[data-action=swap]');
  const result = await swap.evaluate(button => {
    const table = button.closest('#compare-panel').querySelector('table');
    const items = () => Array.from(table.querySelectorAll('.report-identity, .pair-value'));
    const x = () => items().map(el => el.getBoundingClientRect().right);
    const initial = x();
    button.click();
    const animations = button.closest('#compare-panel').getAnimations({subtree:true});
    for (const animation of animations) {
      animation.pause();
      animation.currentTime = .35 * animation.effect.getComputedTiming().endTime;
    }
    const middle = x();
    button.click();
    const reversed = x();
    // 首次点击后原 A 在右列，反向后回到左列。
    return {
      moved: items().some(el => el.getAnimations().length > 0),
      distance: initial.map((v,i) => (middle[i ^ 1] - v) * (i % 2 ? -1 : 1)),
      jump: Math.max(...reversed.map((v,i) => Math.abs(middle[i ^ 1] - v)))
    };
  });
  if (reduced) assert.equal(result.moved, false, 'reduced motion still moves columns');
  else {
    assert.ok(result.distance.every(dx => dx > 1), 'headers and numbers must travel together');
    assert.ok(result.jump <= 1.5, 'column jumped when reversing by ' + result.jump);
  }
  await settle(panel.page());
  assert.deepEqual(await read(), initial, 'reverse changed the data');
  await swap.press('Enter');
  await settle(panel.page());
  assert.ok(await swap.evaluate(el => el === document.activeElement));
  const rows = await read();
  assert.deepEqual(rows.map(row => row.slice(0,3)), initial.map(([key,a,b]) => [key,b,a]));
  for (const [i,row] of rows.entries()) {
    const delta = initial[i][3];
    assert.equal(row[3], delta.replace(/^↑ \+|^↓ −/, sign => sign.startsWith('↑') ? '↓ −' : '↑ +'));
  }
}

async function checkFilter(panel, width) {
  const result = await panel.evaluate(async root => {
    const frame = () => new Promise(requestAnimationFrame);
    const boxes = () => root.querySelector('.scroll');
    const rows = () => Array.from(root.querySelectorAll('tr.cmp-row'), tr => tr.cells[0].textContent);
    const read = () => {
      const box = boxes(), main = root.closest('.report-main');
      return {
        left:box.scrollLeft, x:box.scrollWidth - box.clientWidth,
        // 高度过渡期间内容允许被裁剪，不能出现内层纵向滚动条。
        y:/auto|scroll/.test(getComputedStyle(box).overflowY) ? box.scrollHeight - box.clientHeight : 0,
        gutters:[box.offsetWidth - box.clientWidth, box.offsetHeight - box.clientHeight, main.clientWidth],
        columns:Array.from(box.querySelectorAll('thead th'), th => th.getBoundingClientRect().width)
      };
    };
    boxes().scrollLeft = 23;
    const initial = read(), all = rows(), frames = [];
    const expected = Array.from(root.querySelectorAll('tr.cmp-row'))
      .filter(row => /^[↑↓]/.test(row.querySelector('.cmp-delta').textContent.trim()))
      .map(row => row.cells[0].textContent);
    async function flip(times) {
      for (let i = 0; i < times; i++) {
        root.querySelector('#cmp-only').click();
        frames.push(read());
        await frame(); frames.push(read());
      }
      const end = performance.now() + 300;
      do { await frame(); frames.push(read()); } while (performance.now() < end);
      return rows();
    }
    const filtered = await flip(1), restored = await flip(1), rapid = await flip(6);
    return {initial, all, expected, filtered, restored, rapid, frames};
  });
  const {initial, all, expected, filtered, restored, rapid, frames} = result;
  if (width === 320) {
    assert.ok(initial.left > 0, 'narrow table must allow horizontal scroll');
    assert.ok(expected.length < all.length, 'fixture did not exercise row removal');
  }
  assert.deepEqual(filtered, expected);
  assert.deepEqual(restored, all);
  assert.deepEqual(rapid, all);
  for (const frame of frames) {
    assert.ok(frame.y <= 1 && Math.abs(frame.x - initial.x) <= 1, 'transient overflow');
    assert.deepEqual(frame.gutters, initial.gutters, 'scrollbar flashed while filtering');
    assert.ok(Math.abs(frame.left - initial.left) <= 1, 'horizontal scroll lost');
    assert.ok(frame.columns.every((w,i) => Math.abs(w - initial.columns[i]) <= 1), 'column width changed');
  }
  console.log(width, frames.length, 'filter frames checked');
}

async function check(page, base, names, width, reduced) {
  const errors = [], reads = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', req => {
    const url = new URL(req.url());
    if (url.pathname === '/api/report') reads.push(url.searchParams.get('name'));
  });
  const [android] = names;
  const catalog = await (await page.request.get(base + '/api/runs')).json();
  const meta = name => catalog.find(r => r.name === name);
  const [old, recent] = names.slice(1).sort((a,b) => meta(a).run_id.localeCompare(meta(b).run_id));
  await page.goto(base + '/report.html#name=' + encodeURIComponent(android));
  const chart = page.locator('.report-reveal .chart canvas').first();
  await chart.waitFor();
  const original = await chart.elementHandle();
  reads.length = 0;
  if (width === 320) {
    // 两份真实报告不一定有相同项。仅在窄屏用例中注入零差值、缺测各一行。
    await page.evaluate(() => {
      const historyItems = window.PerfPlatformCards.historyItems;
      window.PerfPlatformCards.historyItems = (platform,...rest) => historyItems(platform,...rest)
        .filter(item => platform !== 'ios' || item.key !== 'low5')
        .map(item => item.key === 'low1' ? {...item,numericValue:0} : item);
    });
  }
  const panel = page.locator('#compare-panel'), slots = page.locator('#cmp-slots');
  const drawer = page.locator('#history-drawer-toggle'), dialog = page.locator('#compare-replace');
  const pick = name => page.locator('.run-item[data-name=' + JSON.stringify(name) + '] .compare-btn');
  async function openDrawer(open) {
    if (await drawer.getAttribute('aria-expanded') !== String(open)) await drawer.click();
  }
  async function choose(name) {
    await openDrawer(true);
    await pick(name).click();
  }
  async function verify(pair) {
    await panel.locator('tr.cmp-row').first().waitFor();
    // 替换期间旧表可以继续显示。等新列加载后再核对联动状态。
    await page.waitForFunction(expected => {
      const titles = document.querySelectorAll('#compare-panel .report-identity .column-name');
      return !document.querySelector('#compare-panel[aria-busy="true"]') &&
        titles.length === 2 && expected.every((name,i) => titles[i].textContent === name);
    }, pair.map(name => meta(name).remark || name.split('/').at(-1)));
    await settle(page);
    const titles = await panel.locator('.report-identity .column-name').allTextContents();
    assert.deepEqual(await slots.locator('.slot-name').allTextContents(), titles);
    for (const [i,name] of pair.entries()) {
      assert.equal(await pick(name).textContent(), i ? 'B' : 'A');
      if (meta(name).remark) assert.equal(titles[i], meta(name).remark);
    }
    assert.equal(await page.locator('.compare-btn[aria-pressed=true]').count(), 2);
    assert.deepEqual(await panel.locator('tr.cmp-row th').allTextContents(),
      ['帧率波动率','帧时间 P95','1% Low','5% Low','时长','采样点数'], 'cross-platform metrics');
    const cv = panel.locator('[data-metric="fps_cv"]');
    for (const reading of await cv.locator('.pair-value').allTextContents()) {
      assert.match(reading, /^\d[\d,]*\.\d{2} %$/);
    }
    assert.match(await cv.locator('.cmp-delta').textContent(), /百分点$/);
  }
  const entry = await watchEntry(page);
  const expectedEntry = reduced ? [] : ['slots', 'results'];
  await choose(recent);
  await settle(page);
  assert.deepEqual(await entry.evaluate(p => p.events), expectedEntry.slice(0, 1), 'first pick must reveal the selection box');
  assert.equal(await pick(recent).textContent(), 'A');
  assert.ok(await panel.isHidden());
  const reportTop = await original.evaluate(el => el.closest('.report-reveal').getBoundingClientRect().top);
  await choose(old);
  // 等数据时逐帧检查原报告的位置，加载提示不得挤占正文空间。
  await panel.locator('.cmp-loading').waitFor();
  const shift = await entry.evaluate(async (p, top) => {
    const report = document.querySelector('.report-reveal'), end = performance.now() + 190;
    let maxShift = 0;
    do {
      maxShift = Math.max(maxShift, Math.abs(report.getBoundingClientRect().top - top));
      await new Promise(requestAnimationFrame);
    } while (performance.now() < end);
    p.release();
    return maxShift;
  }, reportTop);
  assert.ok(shift <= 1, 'loading displaced the original report by ' + shift + 'px');
  await verify([old, recent]);
  assert.deepEqual(await entry.evaluate(p => p.events), expectedEntry, 'results should enter once after both reads');
  await openDrawer(false);
  await checkSwap(panel, reduced);
  await verify([recent, old]);
  await checkFilter(panel, width);
  // 筛掉的行也必须交换方向。再显示全部时，保留的对比角色不能自行重排。
  const values = () => panel.locator('.pair-value').allTextContents();
  const before = await values();
  await panel.locator('#cmp-only').check();
  await panel.locator('[data-action=swap]').click();
  await panel.locator('#cmp-only').uncheck();
  assert.deepEqual(await values(), before.map((_,i) => before[i ^ 1]));
  await panel.locator('[data-action=swap]').click();
  await settle(page);
  assert.deepEqual(reads.slice().sort(), [old, recent].sort(), 'swap/filter reread reports');
  for (const choice of ['Escape', '', 'A', 'B']) {
    const candidate = choice === 'B' ? recent : android;
    await choose(candidate);
    await dialog.locator('button[value=""]').waitFor();
    if (choice === 'Escape') await page.keyboard.press('Escape');
    else await dialog.locator('button[value="' + choice + '"]').click();
    await dialog.waitFor({state:'hidden'});
    if (!choice || choice === 'Escape') {
      await verify([recent, old]);
      assert.ok(await pick(candidate).evaluate(el => el === document.activeElement), 'cancel lost focus');
      assert.equal(reads.length, 2);
    } else {
      await verify([android, choice === 'A' ? old : recent]);
      assert.equal(reads.filter(name => name === old).length, 1, 'retained report reloaded');
      assert.ok(reads.filter(name => name === android).length <= 1, 'replacement reloaded');
    }
  }
  assert.deepEqual(await entry.evaluate(p => p.events), expectedEntry, 'swap, filter or replacement replayed entry');
  await entry.evaluate(p => p.stop());
  await entry.dispose();
  await openDrawer(false);
  await panel.locator('#cmp-close').click();
  assert.ok(await panel.isHidden());
  assert.ok(await page.locator('#compare-slots').isHidden());
  assert.equal(await page.locator('.compare-btn[aria-pressed=true]').count(), 0);
  assert.ok(await original.evaluate(el => el.isConnected && el.closest('.report-reveal') !== null));
  assert.deepEqual(errors, []);
}

(async () => {
  const [base,...names] = process.argv.slice(2);
  assert.deepEqual(names.map(n => n.split('/')[0]), ['android','ios','harmonyos']);
  const browser = await chromium.launch({channel:'msedge', headless:true, ignoreDefaultArgs:['--hide-scrollbars']});
  try {
    for (const [width,reduced] of [[1440,false],[320,false],[390,true]]) {
      const page = await browser.newPage({viewport:{width,height:820}, reducedMotion:reduced?'reduce':'no-preference'});
      try { await check(page, base, names, width, reduced); }
      finally { await page.close(); }
    }
    console.log('Comparison interactions OK');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
