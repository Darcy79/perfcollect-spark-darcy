// Run with Playwright, a local history service URL and an Android report with multiple charts.
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function check(base, name) {
  assert.ok(name.startsWith('android/'));
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 850 }, reducedMotion: 'reduce' });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
    await page.waitForSelector('#report-body.report-reveal #chart-fps canvas');
    const charts = page.locator('#report-body .chart:visible');
    const initial = await charts.evaluateAll(nodes => nodes.map(el => ({
      id: el.id, height: el.clientHeight, drawn: !!el.querySelector('canvas')
    })));
    assert.ok(initial.length >= 5 && initial.every(c => c.height > 0), 'expected chart placeholders');
    const drawn = initial.filter(c => c.drawn);
    assert.ok(drawn.length < initial.length,
      'all ' + initial.length + ' charts mounted immediately, including offscreen charts');
    assert.equal(initial.at(-1).drawn, false);
    const slider = page.locator('#global-slider-wrap .pd-slider');
    const fullRange = await slider.getAttribute('aria-valuetext');
    const time = page.locator('#history-inspector .pin-snapshot-label');
    await page.locator('#chart-fps').click({ position: { x: 600, y: 100 } });
    await page.waitForSelector('body.history-inspecting #chart-fps .pin-line');
    const locked = await time.innerText();
    await slider.press('-');
    assert.notEqual(await slider.getAttribute('aria-valuetext'), fullRange);
    const last = charts.last();
    assert.equal(await last.locator('canvas').count(), 0, 'locking or zooming rendered the bottom chart');
    await last.scrollIntoViewIfNeeded();
    await last.locator('canvas').first().waitFor();
    const bottomId = initial.at(-1).id;
    await page.waitForFunction(id => {
      const el = document.getElementById(id);
      const chart = echarts.getInstanceByDom(el);
      return chart?.getWidth() === el.clientWidth && el.querySelector('.pin-line');
    }, bottomId, { timeout: 5000 });
    const state = await last.evaluate(el => {
      const chart = echarts.getInstanceByDom(el);
      const line = el => el.querySelector('.pin-line').getBoundingClientRect().x;
      return {
        range: chart.getModel().getComponent('dataZoom').getPercentRange(),
        x: line(el),
        fpsX: line(document.getElementById('chart-fps'))
      };
    });
    assert.ok(Math.abs(state.range[0] - 10) < .1 && Math.abs(state.range[1] - 90) < .1,
      'a chart created after zoom must use the current time window');
    assert.ok(state.x > 0 && Math.abs(state.x - state.fpsX) <= 2,
      'a chart created after locking must inherit the same time cursor');
    assert.equal(await time.innerText(), locked);
    await last.click({ position: { x: 350, y: 100 } });
    await page.waitForFunction(previous => document.querySelector('#history-inspector .pin-snapshot-label')
      .textContent !== previous, locked, { timeout: 5000 });

    // Hold an earlier request until the selected report reopens. A single-report
    // fixture still exercises repeated selection and disposal of the same chart IDs.
    await page.locator('#history-drawer-toggle').click();
    await page.locator('#history-drawer-pin').click();
    const titles = page.locator('#runs .run-name > span:first-child');
    const choices = await titles.evaluateAll(nodes => nodes.map(node => node.title));
    const previous = choices.find(n => n !== name && n.startsWith('android/')) || name;
    const title = n => page.locator('#runs .run-name > span[title=' + JSON.stringify(n) + ']').first();
    let resume;
    const hold = new Promise(resolve => { resume = resolve; });
    await page.route('**/api/report?*', async route => {
      await hold;
      await route.continue();
    }, { times: 1 });
    const request = page.waitForRequest('**/api/report?*');
    await title(previous).press('Enter');
    const slow = await request;
    try {
      await title(name).press('Enter');
      await page.waitForSelector('#report-body.report-reveal #chart-fps canvas');
    } finally {
      resume();
    }
    await (await slow.response()).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await page.locator('#report-body [data-report-title]').getAttribute('data-report-title'), name);
    assert.equal(await slider.getAttribute('aria-valuetext'), fullRange);
    assert.equal(await page.locator('#history-inspector').evaluate(el => el.inert), true);
    await page.locator('#history-drawer-toggle').click();
    await page.locator('#chart-fps').click({ position: { x: 550, y: 100 } });
    await page.waitForSelector('body.history-inspecting #chart-fps .pin-line');
    assert.deepEqual(errors, []);
    console.log('Android viewport, zoom and pin pass with ' + drawn.length + '/' +
      initial.length + ' initial charts and a delayed report switch.');
  } finally {
    await browser.close();
  }
}

check(...process.argv.slice(2)).catch(error => { console.error(error); process.exitCode = 1; });
