// 从仓库根运行。需项目 Python 环境、Node.js、可由 require('playwright') 加载的
// Playwright 和 Microsoft Edge。如依赖在外部目录，NODE_PATH 指向其 node_modules。
// 将三份含 CPU 的多图实报目录复制到临时 output，保留 android/、ios/、harmonyos/ 层级。
// 安卓优先用长报（点数多于绘图区像素），另两端优先用带异步进程磁盘数据的报告。
// 终端 1 启动独立历史服务，无需采集设备
// python collector/history_service.py --output <临时output> --ready-file <临时ready.json>
// 终端 2 按 ready.json 的 port 取服务根 URL，三个 name 用 GET /api/runs 的相对路径原文。
// node tests/frontend/history_chart_contract.cjs http://127.0.0.1:<port> "<android name>" "<ios name>" "<harmonyos name>"
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function mount(chart) {
  await chart.evaluate(el => el.scrollIntoView({ block: 'center', behavior: 'instant' }));
  await chart.locator('canvas').first().waitFor();
  await chart.page().waitForFunction(id => {
    const el = document.getElementById(id);
    const c = echarts.getInstanceByDom(el);
    return c?.getModel()?.getSeriesCount() && c.getWidth() === el.clientWidth &&
      c.getHeight() === el.clientHeight && !el.__historyGridMotion;
  }, await chart.getAttribute('id'));
}

async function position(chart, fraction) {
  return chart.evaluate((el, f) => {
    const c = echarts.getInstanceByDom(el);
    const grid = c.getModel().getComponent('grid').coordinateSystem.getRect();
    const rect = el.getBoundingClientRect();
    return [Math.round(rect.x + grid.x + grid.width * f), Math.round(rect.y + grid.y + grid.height / 2)];
  }, fraction);
}

// A hidden tooltip can still contain the *previous* value until hideDelay
// expires. Match the visible text to the active category at every pixel.
async function checkDenseHover(page, cpu) {
  const [x, y] = await position(cpu, .34);
  const misses = [];
  for (let dx = 0; dx < 25; dx++) {
    await page.mouse.move(x + dx, y);
    const hit = await cpu.evaluate(el => {
      const model = echarts.getInstanceByDom(el).getModel();
      const axes = model.getComponent('axisPointer').coordSysAxesInfo.axesInfo;
      const pointer = Object.values(axes).find(a => a.axis.dim === 'x').axisPointerModel.option;
      const label = model.getComponent('xAxis').getCategories()[pointer.value];
      const bubble = el.querySelector('.perf-axis-tooltip');
      const text = bubble?.firstElementChild?.textContent;
      return pointer.status === 'show' && bubble && getComputedStyle(bubble).visibility === 'visible'
        && text && Number(text.replaceAll(',', '')) === Number(label);
    });
    if (!hit) misses.push(dx);
  }
  assert.deepEqual(misses, [], 'Android CPU tooltip missing or stale at these pixel offsets');
}

async function hover(page, cpu, fraction, disk) {
  const pos = await position(cpu, fraction);
  await page.mouse.move(...pos);
  const groups = await Promise.all([cpu, disk].filter(Boolean).map(async chart => {
    const tooltip = chart.locator('.perf-axis-tooltip:visible');
    await tooltip.locator('b').first().waitFor();
    return tooltip.evaluate(bubble => ({
      title: bubble.closest('.chart-card').querySelector('h2').innerText,
      time: parseFloat(bubble.firstElementChild.innerText.replaceAll(',', '')),
      values: Array.from(bubble.querySelectorAll('b'), b => ({
        color: getComputedStyle(b.parentElement.firstElementChild).backgroundColor,
        value: parseFloat(b.innerText.replaceAll(',', ''))
      })).filter(v => Number.isFinite(v.value))
    }));
  }));
  assert.ok(groups[0].values.length, 'expected a CPU reading');
  return { pos, groups };
}

async function verifyPin(panel, expected) {
  const state = await panel.evaluate(el => {
    const errors = [];
    const groups = Array.from(el.querySelectorAll('.pin-snapshot-row'), row => {
      const title = row.querySelector('.pin-snapshot-name').innerText;
      const values = Array.from(row.querySelectorAll('.pin-reading-value'), value => {
        const label = value.previousElementSibling;
        const rect = value.getBoundingClientRect();
        const color = getComputedStyle(value).color;
        if (rect.right > el.getBoundingClientRect().right ||
            Math.abs(rect.right - value.parentElement.getBoundingClientRect().right) > 1 ||
            label.getBoundingClientRect().right > rect.left + 1) errors.push(title + ' overlap/alignment');
        if (Number.isFinite(parseFloat(value.innerText)) && getComputedStyle(label).color === color)
          errors.push(title + ' label/value colors');
        return { color, label: label.innerText.trim(), value: parseFloat(value.innerText.replaceAll(',', '')) };
      });
      return { title, values };
    });
    return { groups, errors, time: el.querySelector('.pin-snapshot-label').innerText,
      overflow: el.scrollWidth > el.clientWidth };
  });
  assert.equal(state.overflow, false, 'inspector must fit even with long metric names');
  assert.deepEqual(state.errors, []);
  for (const group of state.groups.filter(g => /^(进程)?网络/.test(g.title))) {
    const labels = group.values.map(value => value.label);
    if (labels.some(label => /累计|增量/.test(label))) continue;
    assert.deepEqual(labels, ['下行', '上行'].filter(dir => labels.includes(dir)), 'network directions in axis order');
  }
  for (const group of expected) {
    const pin = state.groups.find(g => g.title.startsWith(group.title) ||
      (group.title === 'CPU 占用' && g.title === 'CPU'));
    assert.ok(pin, group.title);
    // Asynchronous sources keep their own nearest sample time in the group title.
    const time = pin.title.match(/（([\d.,]+)/)?.[1] ?? state.time.match(/=\s*([\d.,]+)/)?.[1];
    assert.ok(time, 'missing timestamp for ' + pin.title);
    assert.ok(Math.abs(Number(time.replaceAll(',', '')) - group.time) <= .0051,
      group.title + ' hover ' + group.time + ' differs from pin ' + time);
    for (const item of group.values) {
      const reading = pin.values.find(v => v.color === item.color);
      // Android's process share is displayed to one decimal in the inspector.
      const tolerance = reading?.label === '占整机' ? .0501 : group.title === 'CPU 占用' ? .0051 : 0;
      assert.ok(reading && Math.abs(reading.value - item.value) <= tolerance,
        group.title + ' ' + item.color + ' hover ' + item.value + ' differs from pin ' + reading?.value);
    }
  }
  return state.time;
}

async function check(base, names) {
  assert.deepEqual(names.map(name => name.split('/')[0]).sort(), ['android', 'harmonyos', 'ios']);
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try {
    const page = await browser.newPage({ reducedMotion: 'reduce' });
    const errors = [], requests = [];
    page.on('pageerror', e => errors.push(e.message));
    page.on('request', request => {
      const url = new URL(request.url());
      if (url.pathname === '/api/report') requests.push(url.searchParams.get('name'));
    });
    const panel = page.locator('#history-inspector');
    for (const [i, name] of names.entries()) {
      await page.setViewportSize({ width: 1440, height: 900 });
      const platform = name.split('/')[0];
      if (!i) await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
      else {
        await page.locator('#history-drawer-toggle').click();
        await page.locator('.run-name span[title=' + JSON.stringify(name) + ']').first().press('Enter');
      }
      const root = page.locator('.report-reveal').filter({
        has: page.locator('[data-report-title=' + JSON.stringify(name) + ']')
      });
      await root.locator('.chart canvas').first().waitFor();
      assert.equal(await panel.evaluate(el => el.inert), true);
      const charts = root.locator('.chart:visible');
      const initial = await charts.evaluateAll(els => els.map(el => !!el.querySelector('canvas')));
      const seen = initial.filter(Boolean).length;
      assert.ok(seen && seen < initial.length, platform + ' should defer charts outside the initial viewport');
      const cpu = root.locator('.chart-card').filter({
        has: page.getByRole('heading', { name: 'CPU 占用', exact: true })
      }).locator('.chart');
      await mount(cpu);
      if (platform === 'android') await checkDenseHover(page, cpu);
      const first = await hover(page, cpu, .4);
      await page.mouse.click(...first.pos);
      await panel.waitFor();
      const stamp = await verifyPin(panel, first.groups);
      const close = panel.getByRole('button', { name: '解除锁定' });
      assert.ok(await close.isEnabled());
      for (const chart of await charts.all()) await mount(chart);
      const mounted = await charts.evaluateAll(els => els.filter(el =>
        el.querySelector('canvas') && echarts.getInstanceByDom(el)?.getModel()?.getSeriesCount()).length);
      assert.equal(mounted, initial.length);
      assert.equal(await panel.locator('.pin-snapshot-label').innerText(), stamp, 'scroll changed lock time');
      await mount(cpu);
      const disk = root.locator('.chart-card').filter({
        has: page.getByRole('heading', { name: '进程磁盘读写速率', exact: true })
      }).locator('.chart:visible');
      const hasDisk = await disk.count();
      if (hasDisk) {
        // Include both the source and its linked tooltip within the scroll viewport.
        await page.setViewportSize({ width: 1440, height: 1200 });
        await disk.evaluate(el => el.scrollIntoView({ block: 'end', behavior: 'instant' }));
        await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
      }
      const next = await hover(page, cpu, .7, hasDisk ? disk : null);
      await page.mouse.click(...next.pos);
      assert.notEqual(await verifyPin(panel, next.groups), stamp);
      await page.keyboard.press('Escape');
      await panel.waitFor({ state: 'hidden' });
      assert.equal(await panel.evaluate(el => el.inert), true);
      await mount(cpu);
      await page.mouse.click(...await position(cpu, .5));
      await close.press('Enter');
      await panel.waitFor({ state: 'hidden' });
      assert.deepEqual(requests, names.slice(0, i + 1), 'scroll or pin fetched a static report again');
      assert.deepEqual(errors, []);
      console.log(platform + ': ' + seen + '/' + initial.length + ' charts initially, all mounted on scroll, one report request');
    }
  } finally {
    await browser.close();
  }
}
check(process.argv[2], process.argv.slice(3)).catch(error => { console.error(error); process.exitCode = 1; });
