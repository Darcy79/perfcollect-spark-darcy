// Run with Playwright, a local history-service URL, and three real report names.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

async function check(base, [android, ios, harmony]) {
  assert.ok(android && ios && harmony, 'pass Android, iOS and HarmonyOS report names');
  const browser = await chromium.launch({channel:'msedge', headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1260,height:850}});
    const listResponse = await page.request.get(base + '/api/runs');
    const records = await listResponse.json();
    const originals = [android, ios, harmony].map(name => records.find(record => record.name === name));
    assert.ok(originals.every(Boolean));
    const reports = originals.map((record, index) => ({
      ...record, favorite:index !== 1, remark:['Android 实报','iOS 实报','鸿蒙实报'][index]
    }));
    const fillers = Array.from({length:80}, (_, index) => ({
      ...reports[0], name:'fixture/report-' + index + '.jsonl', remark:'Android 实报 · 补充记录 ' + index,
      mtime:'2000-01-01 12:00:00', favorite:false
    }));
    const rows = page.locator('#runs > .run-item');
    const stars = page.locator('#favorite-filter');
    const tag = page.locator('.report-reveal .report-header-platform');
    const filter = page.locator('#filter-platform');
    const keyword = page.locator('#filter-keyword');
    const ghosts = page.locator('.run-filter-exits > .run-item');
    const row = name => rows.filter({has:page.locator('.run-name > span[title=' + JSON.stringify(name) + ']')});
    const hasMoves = () => page.locator('#runs').evaluate(box =>
      box.getAnimations({subtree:true}).some(animation => animation.id === 'run-filter-move' ||
        animation.animationName === 'platform-panel-in'));
    await page.route('**/api/runs', route => route.fulfill({json:reports.concat(fillers)}));
    await page.route('**/api/report-favorite', async route => {
      const data = route.request().postDataJSON();
      reports.find(record => record.name === data.file).favorite = data.favorite;
      await route.fulfill({json:{ok:true,favorite:data.favorite}});
    });
    await page.goto(base + '/report.html#name=' + encodeURIComponent(android));
    await page.locator('#history-drawer-toggle').click();
    await page.locator('#history-drawer-pin').click();
    await tag.filter({hasText:'Android'}).waitFor();
    await page.waitForFunction(() => document.querySelectorAll('#runs > .run-item').length === 83);
    assert.equal(await tag.evaluate(el => el.classList.contains('is-filter-match')), false);
    await filter.selectOption('android', {force:true});
    assert.equal(await tag.evaluate(el => el.classList.contains('is-filter-match')), true);
    await filter.selectOption('', {force:true});
    assert.equal(await tag.evaluate(el => el.classList.contains('is-filter-match')), false);
    for (const platform of ['ios','harmonyos']) {
      await filter.selectOption(platform,{force:true});
      await page.waitForFunction(id => {
        const label = document.querySelector('.report-reveal .report-header-platform.is-filter-match');
        return label?.dataset.reportPlatform === id;
      },platform);
    }

    await filter.selectOption('', {force:true});
    await page.waitForFunction(() => !document.querySelector('.run-filter-exits'));
    await row(harmony).evaluate(el => {window.qaRetainedReportRow = el;});
    // A filter triggered while focus is on a surviving row keeps the same DOM
    // node and focus, while outgoing cards immediately become inert.
    await row(harmony).locator('.report-favorite').focus();
    const narrowed = await stars.evaluate(button => {
      button.click();
      return {count:document.querySelectorAll('#runs > .run-item').length,
        exits:document.querySelector('.run-filter-exits')?.children.length,
        inert:document.querySelector('.run-filter-exits')?.inert,
        active:document.activeElement.closest('.run-item') === window.qaRetainedReportRow};
    });
    assert.equal(narrowed.count, 2);
    assert.ok(narrowed.exits > 0 && narrowed.exits < 20);
    assert.equal(narrowed.inert, true);
    assert.equal(narrowed.active, true);
    await stars.click();
    assert.equal(await rows.count(),83);
    assert.equal(await hasMoves(), true);
    await stars.evaluate(button => {button.click();button.click();button.click();});
    assert.equal(await rows.count(),2);
    await row(harmony).locator('.report-favorite').press('Enter');
    await page.waitForFunction(() => document.querySelectorAll('#runs > .run-item').length === 1);
    await page.waitForFunction(name => document.querySelector('.report-reveal [data-report-title]')?.dataset.reportTitle === name,android);
    assert.equal(await stars.evaluate(el => document.activeElement === el), true);

    await keyword.fill('无匹配测试用词');
    assert.equal(await rows.count(),0);
    await page.getByText('无匹配记录',{exact:false}).first().waitFor();
    await page.getByRole('button',{name:'清除筛选'}).click();
    assert.equal(await rows.count(),83);
    await page.waitForFunction(name => document.querySelector('.report-reveal [data-report-title]')?.dataset.reportTitle === name,android);
    await page.waitForFunction(() => !document.querySelector('.run-filter-exits'));
    await page.waitForFunction(() => !document.querySelector('#runs').getAnimations({subtree:true}).length);
    const anchored = await keyword.evaluate(input => {
      const box = document.getElementById('runs');
      box.scrollTop = 1750;
      const top = box.getBoundingClientRect().top;
      const anchor = [...box.querySelectorAll('.run-item')].find(el => el.getBoundingClientRect().top >= top);
      const from = anchor.getBoundingClientRect().top;
      input.value = 'Android 实报';
      input.dispatchEvent(new Event('input',{bubbles:true}));
      return {same:anchor.isConnected, shift:Math.abs(anchor.getBoundingClientRect().top - from)};
    });
    assert.ok(anchored.same && anchored.shift <= 1);
    await keyword.clear();
    assert.equal(await rows.count(),83);
    await page.waitForFunction(() => !document.querySelector('#runs').getAnimations({subtree:true}).length);
    // A listing poll with changed metadata should stay quiet.
    await page.route('**/api/runs', route => route.fulfill({json:reports.concat(fillers).map((record, index) =>
      index === 2 ? {...record, points:record.points + 1} : record)}));
    await page.waitForFunction(() => document.querySelectorAll('#runs > .run-item').length === 83);
    await page.waitForResponse(response => new URL(response.url()).pathname === '/api/runs',{timeout:8000});
    assert.equal(await hasMoves(), false);

    const date = reports[0].mtime.slice(0,10);
    await page.locator('#filter-start').evaluate((input, value) => {
      input.value = value;
      input.dispatchEvent(new Event('change',{bubbles:true}));
    },date);
    assert.equal(await rows.count(),reports.filter(record => record.mtime.slice(0,10) >= date).length);
    await page.locator('#filter-calendar-toggle').click();
    await page.locator('#filter-date-clear').click();
    assert.equal(await rows.count(),83);

    await page.emulateMedia({reducedMotion:'reduce'});
    await stars.click();
    assert.equal(await rows.count(),1);
    assert.equal(await ghosts.count(),0);
    assert.equal(await hasMoves(), false);
    assert.equal(await rows.first().evaluate(el => getComputedStyle(el).transitionDuration), '0s');
    await stars.click();
    await page.route('**/api/report?*', async route => {
      const response = await route.fetch(), data = await response.json();
      Object.assign(data[0], {platform:'unrecognized', format:'android-samples-v3'});
      await route.fulfill({json:data});
    });
    await row(android).locator('.run-name > span[title='+JSON.stringify(android)+']').click();
    await tag.filter({hasText:'平台信息未记录'}).waitFor();
    await filter.selectOption('android',{force:true});
    assert.equal(await tag.evaluate(el => el.classList.contains('is-filter-match')),false);
    console.log('History filter motion passes platform identity, visible exits, rapid toggles, scroll/focus, date and empty states, silent polling and reduced motion.');
  } finally {
    await browser.close();
  }
}

check(process.argv[2], process.argv.slice(3)).catch(error => {console.error(error);process.exitCode=1});
