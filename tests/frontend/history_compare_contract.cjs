// 使用 history_chart_contract.cjs 的临时历史服务和三份多图报告。
// node tests/frontend/history_compare_contract.cjs http://127.0.0.1:<port> "<android name>" "<ios name>" "<harmonyos name>"
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function painted(page) {
  await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
}

async function checkReport(page, base, name, other, checkLateResponse) {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
  const root = page.locator('.report-reveal').filter({
    has: page.locator('[data-report-title=' + JSON.stringify(name) + ']')
  });
  await root.locator('.chart canvas').first().waitFor();
  const charts = root.locator('.chart:visible');
  const chart = charts.nth(Math.floor(await charts.count() / 2));
  await chart.evaluate(el => el.scrollIntoView({block: 'center', behavior: 'instant'}));
  await chart.locator('canvas').first().waitFor();
  await painted(page);
  const original = await chart.evaluateHandle(el => ({
    node: el, instance: echarts.getInstanceByDom(el), y: el.getBoundingClientRect().top,
    scroll: document.querySelector('.report-main').scrollTop
  }));
  assert.ok(await original.evaluate(o => o.instance && o.scroll > 100), 'need a scrollable report');

  const drawer = page.locator('#history-drawer-toggle');
  const placeholder = page.locator('#report-placeholder');
  const panel = page.locator('#compare-panel');
  const toggle = run => page.locator('.run-item[data-name=' + JSON.stringify(run) + '] .compare-btn');
  async function choose(run) {
    if (await drawer.getAttribute('aria-expanded') !== 'true') await drawer.click();
    await toggle(run).click();
  }
  async function assertReport(expected) {
    await painted(page);
    assert.ok(await root.isVisible(), 'the original report must still be open');
    assert.equal(await page.locator('.run-item.active').getAttribute('data-name'), name);
    assert.ok(await placeholder.isHidden(), 'placeholder inserted above an open report');
    assert.ok(await panel.isHidden(), 'comparison reopened unexpectedly');
    const pressed = await page.locator('.compare-btn[aria-pressed="true"]')
      .evaluateAll(els => els.map(el => el.closest('.run-item').dataset.name));
    assert.deepEqual(pressed, expected);
    const result = await original.evaluate(o => ({
      same: o.node.isConnected && echarts.getInstanceByDom(o.node) === o.instance,
      scrollDelta: document.querySelector('.report-main').scrollTop - o.scroll,
      chartDelta: o.node.getBoundingClientRect().top - o.y
    }));
    assert.ok(result.same, 'comparison recreated the current chart');
    assert.ok(Math.abs(result.scrollDelta) <= 1 && Math.abs(result.chartDelta) <= 1,
      'original reading position changed: ' + JSON.stringify(result));
  }
  async function enterComparison() {
    await choose(other);
    await panel.locator('.cmp-row').first().waitFor();
    await painted(page);
    assert.ok(await placeholder.isHidden());
    // A click would scroll the close button into view, masking an offscreen comparison.
    assert.ok(await panel.locator('#cmp-close').evaluate(el => {
      const box = el.getBoundingClientRect();
      const view = el.closest('.report-main').getBoundingClientRect();
      return box.top >= view.top - 1 && box.bottom <= view.bottom + 1;
    }), 'comparison header is outside the reading viewport');
  }

  await choose(name);
  await assertReport([name]);
  await enterComparison();
  await choose(other);
  await assertReport([name]);
  await enterComparison();
  await panel.locator('#cmp-close').click();
  await assertReport([]);

  if (checkLateResponse) {
    // Hold the actual rows until after cancellation, independent of HTTP and device speed.
    const late = await page.evaluateHandle(() => {
      const actions = window.PerfReportActions;
      const read = actions.readRows;
      let release;
      const gate = new Promise(resolve => { release = resolve; });
      const pending = [];
      actions.readRows = function (...args) {
        const delayed = Promise.all([read.apply(this, args), gate]).then(([rows]) => rows);
        pending.push(delayed);
        return delayed;
      };
      return async () => {
        actions.readRows = read;
        release();
        await Promise.all(pending);
        return pending.length;
      };
    });
    await choose(name);
    await choose(other);
    await panel.waitFor();
    await choose(other);
    await assertReport([name]);
    assert.ok(await late.evaluate(resume => resume()) > 0, 'no delayed comparison read');
    await assertReport([name]);
    assert.equal(await panel.locator('.cmp-row').count(), 0, 'stale rows populated a closed panel');
    await late.dispose();
    await page.evaluate(() => {
      const actions = window.PerfReportActions, read = actions.readRows;
      actions.readRows = () => {
        actions.readRows = read;
        return Promise.reject(new Error('injected comparison failure'));
      };
    });
    await choose(other);
    await panel.getByText('对比数据读取失败').waitFor();
    await panel.locator('#cmp-close').press('Enter');
    await assertReport([]);
  }
  await original.dispose();
  assert.deepEqual(errors, []);
  console.log(name.split('/')[0] + ' comparison exit and scroll restoration OK' +
    (checkLateResponse ? ', late response ignored' : ''));
}

async function run(base, names) {
  assert.deepEqual(names.map(name => name.split('/')[0]), ['android', 'ios', 'harmonyos']);
  const browser = await chromium.launch({channel: 'msedge', headless: true});
  try {
    for (const [i, name] of names.entries()) {
      const page = await browser.newPage({viewport: {width: 1440, height: 768}, reducedMotion: 'reduce'});
      await checkReport(page, base, name, names[(i + 1) % names.length], name.startsWith('ios/'));
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

run(process.argv[2], process.argv.slice(3)).catch(error => { console.error(error); process.exitCode = 1; });
