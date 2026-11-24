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
            report: document.querySelector('#runs .active .run-name span[title]')?.title,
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
        const title = page.locator('.run-name span[title=' + JSON.stringify(name) + ']').first();
        await title.click();
      }
      await page.waitForFunction(i => window.labelEntrances.length > i, i);
      const entrance = await page.evaluate(() => window.labelEntrances.at(-1));
      assert.equal(entrance.report, name);
      assert.ok(entrance.segments > 0, name + ' must have visible saved segments');
      assert.equal(entrance.duration, '0.48s');
      await page.waitForSelector('.report-reveal .chart canvas');
    }
    for (const name of names) {
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await page.goto(base + '/report.html#name=' + encodeURIComponent(name));
      await page.reload();
      await page.waitForSelector('.report-reveal .label-reveal .label-segment');
      const track = page.locator('.report-reveal .label-track');
      assert.equal(await track.evaluate(el => getComputedStyle(el).animationName), 'none');
    }
  } finally {
    await browser.close();
  }
}
check(process.argv[2], process.argv.slice(3)).catch(error => { console.error(error); process.exitCode = 1; });
