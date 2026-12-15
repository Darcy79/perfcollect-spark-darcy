// Run with Playwright and Edge: node tests/frontend/history_sparse_hover.cjs <history URL> <Harmony report name>.
// Use a report with dense CPU/PSS and sparse process-disk observations. No report data is modified.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

async function check(base, name) {
  assert.ok(base && name, 'provide the history service URL and report file name');
  const browser = await chromium.launch({channel:'msedge', headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1840,height:1180}, reducedMotion:'reduce'});
    await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
    const titles = ['CPU 占用','内存','进程磁盘读写速率'];
    const charts = titles.map(title => page.locator('#platform-report .chart-card')
      .filter({has:page.getByRole('heading',{name:title,exact:true})}).locator('.chart'));
    await charts[2].evaluate(el => el.scrollIntoView({block:'end'}));
    const ids = await Promise.all(charts.map(chart => chart.getAttribute('id')));
    await page.waitForFunction(ids => ids.every(id => window.echarts.getInstanceByDom(
      document.getElementById(id))?.getModel()?.getSeriesCount()), ids);
    const {dense, disk, diskWrite} = await page.evaluate(ids => {
      const series = i => echarts.getInstanceByDom(document.getElementById(ids[i])).getOption().series;
      return {dense:series(0)[0].data.map(row => row[0]), disk:series(2)[0].data, diskWrite:series(2)[1].data};
    }, ids);
    assert.ok(dense.length > disk.length, 'fixture requires fewer disk windows than CPU samples');
    const denseTimes = new Set(dense);
    const diskTimes = new Set(disk.map(row => row[0]));
    const common = disk.filter(row => Number.isFinite(row[1]) && denseTimes.has(row[0]));
    const percentile = fraction => common[Math.floor((common.length - 1) * fraction)][0];
    assert.ok(common.length > 10);

    async function hover(source, second) {
      const pos = await charts[source].evaluate((el, time) => {
        const chart = echarts.getInstanceByDom(el), rect = el.getBoundingClientRect();
        const grid = chart.getModel().getComponent('grid').coordinateSystem.getRect();
        return {x:rect.x + chart.convertToPixel({xAxisIndex:0}, time), y:rect.y + grid.y + grid.height / 2};
      }, second);
      await page.mouse.move(pos.x, pos.y);
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
      const hits = await page.evaluate(ids => ids.map(id => {
        const el = document.getElementById(id), chart = echarts.getInstanceByDom(el);
        const pointers = chart.getModel().getComponent('axisPointer').coordSysAxesInfo.axesInfo;
        const pointer = Object.values(pointers).find(info => info.axis.dim === 'x').axisPointerModel.option;
        const bubble = el.querySelector('.perf-axis-tooltip');
        const rect = bubble?.getBoundingClientRect();
        return {shown:pointer.status === 'show' && bubble && getComputedStyle(bubble).visibility === 'visible',
          time:pointer.value, text:bubble?.innerText, left:rect?.left, right:rect?.right};
      }), ids);
      for (const [i, hit] of hits.entries()) {
        assert.ok(hit.shown, `${titles[i]} lost its pointer or tooltip at ${second}s`);
        const outside = Math.max(hit.left - pos.x, pos.x - hit.right, 0);
        assert.ok(outside <= 26, `${titles[i]} tooltip ${outside.toFixed(1)}px away from mouse at ${second}s`);
        assert.ok(Math.abs(parseFloat(hit.text) - hit.time) < .011, `${titles[i]} must show its own sample time`);
      }
      const nearest = disk.reduce((best, [time]) => Math.min(best, Math.abs(time - hits[source].time)), Infinity);
      assert.ok(Math.abs(Math.abs(hits[2].time - hits[source].time) - nearest) < .001);
      return hits;
    }

    await hover(0, percentile(.25));
    await hover(1, percentile(.55));
    await hover(0, percentile(.95));
    await hover(2, percentile(.55));
    const between = dense.find(time => time > percentile(.3) && !diskTimes.has(time));
    assert.ok(Number.isFinite(between), 'fixture requires a CPU sample between disk observations');
    const [cpu,, nearestDisk] = await hover(0, between);
    assert.notEqual(cpu.time, nearestDisk.time);
    const missingWrites = new Set(diskWrite.filter(([, value]) => value === null).map(([time]) => time));
    const missing = disk.find(([time,value]) => value === null && missingWrites.has(time) &&
      denseTimes.has(time) && time > percentile(.1) && time < percentile(.95));
    if (missing) {
      const [,, gap] = await hover(0, missing[0]);
      assert.equal(gap.time, missing[0]);
      assert.equal(gap.text.match(/—/g)?.length, 2, 'both explicitly missing disk rates must display a dash');
    }
    const slider = page.locator('.platform-time-slider [aria-valuetext]');
    const fullRange = await slider.getAttribute('aria-valuetext');
    await slider.press('-');
    assert.notEqual(await slider.getAttribute('aria-valuetext'), fullRange);
    await hover(0, percentile(.4));
    await page.mouse.move(2, 2);
    await page.waitForFunction(() => !Array.from(document.querySelectorAll('.perf-axis-tooltip'))
      .some(tip => getComputedStyle(tip).visibility === 'visible'));
    // A delayed canvas resize used to leave the curve still while the card moved.
    // Compare displayed plot coordinates through both directions of the transition.
    await page.emulateMedia({reducedMotion:'no-preference'});
    await charts[2].scrollIntoViewIfNeeded();
    const diskEl = await charts[2].elementHandle();
    await diskEl.evaluate(el => {
      const chart = echarts.getInstanceByDom(el);
      // Measure the actual destination rect of the plot, not the hidden
      // source canvas or a predicted scale from the production code.
      const draw = CanvasRenderingContext2D.prototype.drawImage;
      window.plotMotionSamples = [];
      CanvasRenderingContext2D.prototype.drawImage = function(...args) {
        const result = draw.apply(this, args);
        if (this.canvas.closest('.history-plot-motion')?.parentElement !== el || args.length !== 9) return result;
        const grid = chart.getModel().getComponent('grid').coordinateSystem.getRect();
        const ratio = args[0].width / chart.getWidth();
        const delta = el.clientWidth - chart.getWidth();
        if (Math.abs(delta) >= 2 && Math.abs(args[3] / ratio - grid.width) < 1 && args[4] / ratio >= grid.height) {
          const right = (args[5] + args[7]) / ratio;
          window.plotMotionSamples.push({delta, error:Math.abs(right - grid.x - grid.width - delta)});
        }
        return result;
      };
    });
    await charts[2].click({position:{x:260,y:100}});
    await page.waitForFunction(el => document.body.classList.contains('history-inspecting') &&
      window.plotMotionSamples.some(p => p.delta < 0) && echarts.getInstanceByDom(el).getWidth() === el.clientWidth, diskEl);
    await page.locator('#inspector-close').click();
    await page.waitForFunction(el => window.plotMotionSamples.some(p => p.delta > 0) &&
      echarts.getInstanceByDom(el).getWidth() === el.clientWidth, diskEl);
    assert.ok(await page.evaluate(() => window.plotMotionSamples.every(p => p.error < 2)),
      'the plotted time axis must move with the card throughout open and close');
    console.log('Sparse disk hover stays beside the pointer in both directions, after zoom and at report end.');
  } finally { await browser.close(); }
}

check(process.argv[2], process.argv[3]).catch(error => { console.error(error); process.exitCode = 1; });
