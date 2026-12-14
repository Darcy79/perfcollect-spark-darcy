// Run with Playwright, a local history service URL and three reports with saved Labels.
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function check(base, names) {
  const platforms = names.map(name => name.split('/')[0]);
  assert.deepEqual([...new Set(platforms)].sort(), ['android', 'harmonyos', 'ios']);
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  try {
    const page = await browser.newPage({ reducedMotion: 'no-preference' });
    await page.addInitScript(() => {
      window.labelEntrances = [];
      document.addEventListener('animationstart', event => {
        if (event.animationName === 'label-track-in') {
          window.labelEntrances.push({
            report: event.target.closest('#report-body, #platform-report')?.querySelector('[data-report-title]')?.dataset.reportTitle,
            segments: event.target.querySelectorAll('.label-segment').length,
            duration: getComputedStyle(event.target).animationDuration,
          });
        }
      });
    });
    for (const [i, name] of [...names, names[0]].entries()) {
      if (i === 0) {
        await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
      } else {
        await page.locator('#history-drawer-toggle').click();
        const title = page.locator('.run-name span[title=' + JSON.stringify(name) + ']').first();
        await title.press('Enter');
      }
      await page.waitForFunction(i => window.labelEntrances.length > i, i);
      const entrance = await page.evaluate(() => window.labelEntrances.at(-1));
      assert.equal(entrance.report, name);
      assert.ok(entrance.segments > 0, name + ' must have visible saved segments');
      assert.equal(entrance.duration, '0.48s');
      await page.waitForSelector('.report-reveal .chart canvas');
      const slider = page.locator('.report-reveal .pd-slider:visible').first();
      const painted = await slider.locator('.pd-wave').evaluate(canvas => {
        const pixels = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height);
        return pixels.data.some((value, i) => i % 4 === 3 && value > 0);
      });
      assert.ok(painted, name + ' time range should include a visible waveform');
      const before = await slider.getAttribute('aria-valuetext');
      assert.ok(before);
      await slider.press('-');
      assert.notEqual(await slider.getAttribute('aria-valuetext'), before);
      await slider.press('Home');
      assert.equal(await slider.getAttribute('aria-valuetext'), before);
    }
    for (const name of names) {
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
      // A direct link may finish drawing before the report list supplies the remark.
      let releaseList;
      const listReady = new Promise(resolve => { releaseList = resolve; });
      await page.route('**/api/runs', async route => { await listReady; await route.continue(); });
      try {
        await page.reload({ waitUntil: 'domcontentloaded' });
        await page.waitForSelector('.report-reveal .label-reveal .label-segment');
      } finally {
        releaseList();
      }
      await page.waitForFunction(name => {
        const row = document.querySelector('#runs .active .run-name span[title]');
        const title = document.querySelector('.report-reveal [data-report-title]');
        const fallback = name.split('/').pop().replace(/\.jsonl$/, '');
        return row?.title === name && title?.textContent === (row.textContent === name ? fallback : row.textContent);
      }, name);
      await page.unroute('**/api/runs');
      const track = page.locator('.report-reveal .label-track');
      assert.equal(await track.evaluate(el => getComputedStyle(el).animationName), 'none');
    }
  } finally {
    await browser.close();
  }
}
check(process.argv[2], process.argv.slice(3)).catch(error => { console.error(error); process.exitCode = 1; });
