// Same temporary history service and multi-chart fixtures as history_chart_contract.cjs.
// node tests/frontend/history_pin_motion.cjs <base> "<android name>" "<ios name>" "<harmonyos name>"
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function grid(chart) {
  return chart.evaluate(el => {
    const box = el.getBoundingClientRect();
    const model = echarts.getInstanceByDom(el).getModel();
    const g = model.getComponent('grid').coordinateSystem.getRect();
    const axis = model.getComponent('xAxis', model.getComponent('xAxis').get('show') ? 0 : 1).axis;
    const labels = axis.getViewLabels().map(t => t.formattedLabel);
    return { x: Math.round(box.left + g.x), y: Math.round(box.top + g.y),
      width: Math.round(g.width), height: Math.round(g.height), outer: box.width, labels };
  });
}

// Sample a thin strip through the plot. DOM lines and canvas lines must both be
// visible at the selected time, and disappear on release. Never save the image.
async function blueLine(page, chart, fraction) {
  const { x, y, width, height } = await grid(chart);
  const clip = { x: x + Math.round(width * fraction) - 12, y, width: 25, height };
  const image = await page.screenshot({ clip, scale: 'css' });
  return page.evaluate(async png => {
    const bytes = Uint8Array.from(atob(png), c => c.charCodeAt(0));
    const bitmap = await createImageBitmap(new Blob([bytes], { type: 'image/png' }));
    const { width, height } = bitmap;
    const ctx = new OffscreenCanvas(width, height).getContext('2d');
    ctx.drawImage(bitmap, 0, 0);
    bitmap.close();
    const pixels = ctx.getImageData(0, 0, width, height).data;
    const counts = new Uint16Array(width);
    for (let i = 0; i < pixels.length; i += 4) {
      if (Math.abs(pixels[i] - 79) < 18 && Math.abs(pixels[i+1] - 195) < 18 &&
          Math.abs(pixels[i+2] - 247) < 18) counts[(i / 4) % width]++;
    }
    return Math.max(...counts) > height * .6;
  }, image.toString('base64'));
}

async function settled(page, open) {
  await page.waitForFunction(open => {
    const panel = document.getElementById('history-inspector');
    const main = document.querySelector('.report-main');
    if (main.querySelector('.history-tick-motion, .history-overview-changing, .history-overview-ghost, .history-overview-held')) return false;
    if (panel.inert === open || (getComputedStyle(panel).visibility === 'visible') !== open ||
        [...main.getAnimations(), ...panel.getAnimations()].some(a => a.playState === 'running')) return false;
    const view = main.getBoundingClientRect();
    return [...main.querySelectorAll('.report-reveal .chart')].every(el => {
      const box = el.getBoundingClientRect(), chart = echarts.getInstanceByDom(el);
      return !chart || !box.width || box.bottom < view.top || box.top > view.bottom ||
        chart.getWidth() === el.clientWidth;
    });
  }, open);
}

async function exercise(page, width, reduced) {
  await page.emulateMedia({ reducedMotion: reduced ? 'reduce' : 'no-preference' });
  await page.setViewportSize({ width, height: width < 900 ? 1500 : 960 });
  const chart = page.locator('.report-reveal .chart:visible').first();
  const panel = page.locator('#history-inspector');
  await chart.locator('canvas').first().waitFor();
  await chart.evaluate(el => Promise.allSettled(el.closest('.chart-card').getAnimations().map(a => a.finished)));
  await settled(page, false);
  const initial = await grid(chart);
  const summary = page.locator('.report-reveal .summary:visible').first();
  const readOverview = () => summary.evaluate(el => {
    const items = [...el.querySelectorAll(':scope > .item')];
    const resources = items.filter(c => c.hasAttribute('data-overview-resource'));
    const frames = items.filter(c => !c.hasAttribute('data-overview-resource'));
    const y = c => c.getBoundingClientRect().top;
    return {values: items.map(c => c.textContent), height:el.offsetHeight,
      hasGroups: frames.length > 0 && resources.length > 0,
      rows:new Set(items.map(y)).size, grouped:frames.length && resources.length &&
        frames.every(c => y(c) === y(frames[0])) && resources.every(c => y(c) > y(frames[0]))};
  });
  const before = await readOverview();
  assert.equal(before.rows,1,'unlocked summary must occupy one row');
  // Capture the incoming ticks at the beginning of the fade. The graph
  // model can already be new while the canvas still contains the old scale.
  const ticks = await chart.evaluateHandle(el => {
    const painted = [];
    const observer = new MutationObserver(records => {
      for (const record of records) for (const band of record.addedNodes) {
        if (!band.classList?.contains('history-tick-motion')) continue;
        const [fixed, old, next] = band.querySelectorAll('canvas');
        const ctx = new OffscreenCanvas(fixed.width, fixed.height).getContext('2d');
        ctx.drawImage(fixed,0,0);
        ctx.drawImage(next,0,0);
        painted.push({ctx, count:band.getAnimations({subtree:true}).length});
      }
    });
    observer.observe(el,{childList:true});
    return {
      check() {
        const current = painted.splice(0);
        if (!current.length) return null;
        const {ctx, count} = current[0], {width,height} = ctx.canvas;
        const pixels = () => ctx.getImageData(0,0,width,height).data;
        const expected = pixels();
        ctx.clearRect(0,0,width,height);
        const layer = echarts.getInstanceByDom(el).getZr().painter.getViewportRoot();
        for (const c of layer.querySelectorAll('canvas'))
          ctx.drawImage(c,0,c.height-height,width,height,0,0,width,height);
        const actual = pixels();
        const diff = expected.reduce((n,v,i) => n + (i%4 === 3 && Math.abs(v-actual[i]) > 16),0);
        return {count, diff, runs:current.length, clip:layer.style.clipPath};
      },
      stop(){ observer.disconnect(); }
    };
  });
  const stop = await chart.evaluateHandle(el => {
    const summary = el.closest('.report-reveal').querySelector('.summary');
    // The panel intentionally grows above the first chart. The chart must
    // follow that height exactly, including the last frame on release.
    const relativeY = () => el.getBoundingClientRect().top - summary.getBoundingClientRect().bottom;
    const y = relativeY();
    let frame, drift = 0, stretch = 0;
    function sample() {
      drift = Math.max(drift, Math.abs(relativeY() - y));
      for (const canvas of el.querySelectorAll('canvas')) {
        if (canvas.offsetWidth && getComputedStyle(canvas).visibility === 'visible')
          stretch = Math.max(stretch, Math.abs(canvas.getBoundingClientRect().width / canvas.offsetWidth - 1));
      }
      frame = requestAnimationFrame(sample);
    }
    sample();
    return () => { cancelAnimationFrame(frame); return { drift, stretch }; };
  });
  async function click(fraction) {
    const g = await grid(chart);
    await page.mouse.click(g.x + Math.round(g.width * fraction), g.y + Math.round(g.height / 2));
    await page.mouse.move(2, 2);
  }
  async function reading(fraction) {
    await settled(page, true);
    const values = await panel.locator('.pin-reading-value:visible').allInnerTexts();
    assert.ok(values.some(value => /\d/.test(value)), 'no readings in the inspector');
    assert.ok(await blueLine(page, chart, fraction), 'no visible blue line at ' + fraction);
    return panel.locator('.pin-snapshot-label').innerText();
  }

  await click(.33);
  const first = await reading(.33);
  const locked = await grid(chart);
  const during = await readOverview();
  assert.deepEqual(during.values,before.values,'pin must preserve summary values and order');
  if (width === 1920 || width < 900) {
    assert.equal(during.rows,1);
    assert.equal(during.height,before.height,'single-row pin must preserve summary height');
  }
  if (width === 1440 && before.values.length >= 12 && before.hasGroups) assert.equal(during.rows,2);
  if (during.rows > 1) {
    assert.equal(during.rows,2);
    assert.equal(during.grouped,true,'frame and resource groups must remain distinct');
  }
  assert.ok(width < 900 ? locked.width === initial.width : locked.width < initial.width);
  const changed = JSON.stringify(locked.labels) !== JSON.stringify(initial.labels);
  async function checkTicks(expect) {
    const result = await ticks.evaluate(probe => probe.check());
    if (expect) {
      assert.ok(result && result.runs === 1 && result.count === 2, 'one exit and one entry for changed ticks');
      assert.ok(result.diff < 8, 'tick preview differs from settled native axis by ' + result.diff + ' pixels');
      assert.equal(result.clip, '', 'native axis left clipped');
    } else assert.equal(result,null,'unchanged ticks or reduced motion must skip the transition');
  }
  await checkTicks(changed && !reduced);
  await click(.62);
  assert.notEqual(await reading(.62), first, 'moving the lock must update the timestamp');
  assert.deepEqual(await readOverview(),during,'relocking must not rebuild or reflow the overview');
  await checkTicks(false);
  assert.equal(await blueLine(page, chart, .33), false, 'previous lock still visible');
  await page.keyboard.press('Escape');
  await settled(page, false);
  assert.deepEqual(await readOverview(),before,'release must restore the full-width summary');
  assert.equal(await blueLine(page, chart, .62), false, 'line survived Escape');
  await checkTicks(changed && !reduced);
  await ticks.evaluate(probe => probe.stop());
  await ticks.dispose();

  const id = await chart.getAttribute('id');
  await click(.44);
  assert.ok(await panel.evaluate(el => !el.inert), 'rapid lock not activated');
  if (width > 900 && !reduced) {
    // Reverse while the plot is still moving, without relying on a fixed duration.
    await page.waitForFunction(([id, start, end]) => {
      const w = document.getElementById(id).getBoundingClientRect().width;
      return w < start - 1 && w > end + 1;
    }, [id, initial.outer, locked.outer]);
  }
  await page.keyboard.press('Escape');
  await settled(page, false);
  assert.equal(await blueLine(page, chart, .44), false, 'line survived rapid release');
  assert.equal((await grid(chart)).width, initial.width);
  assert.deepEqual(await readOverview(),before,'rapid reversal must leave no stale split or ghost');
  const { drift, stretch } = await stop.evaluate(done => done());
  await stop.dispose();
  assert.ok(drift <= 1, 'first chart jumped by ' + drift + 'px');
  assert.ok(stretch < .005, 'canvas stretched by ' + stretch);
}

async function check(base, names) {
  assert.deepEqual(names.map(name => name.split('/')[0]).sort(), ['android', 'harmonyos', 'ios']);
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try {
    for (const name of names) {
      const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
      const errors = [];
      page.setDefaultTimeout(8000);
      page.on('pageerror', e => errors.push(e.message));
      await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
      for (const [width, reduced] of [[1440,false], [1240,false], [1920,false], [768,false], [1240,true]]) {
        await exercise(page, width, reduced);
        assert.deepEqual(errors, []);
        console.log(name.split('/')[0], width, reduced ? 'reduced' : 'motion', 'OK');
      }
      await page.close();
    }
  } finally { await browser.close(); }
}

check(process.argv[2], process.argv.slice(3)).catch(err => { console.error(err); process.exitCode = 1; });
