// Run with Node, Playwright and local Edge. Only temporary reports are modified.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { chromium } = require('playwright');

async function historyService(folder) {
  const child = spawn('python', ['-u', '-c', [
    "import sys;sys.path.insert(0,'collector')",
    'from history_service import HistoryServer',
    'server = HistoryServer(sys.argv[1])',
    'print(server.start(), flush=True)',
    'sys.stdin.read()',
    'server.stop()'
  ].join('\n'), folder], { cwd: path.resolve(__dirname, '..', '..'), windowsHide: true, stdio: ['pipe','pipe','inherit'] });
  const exit = once(child, 'exit');
  const lines = readline.createInterface({ input: child.stdout });
  for await (const line of lines) {
    if (/^\d+$/.test(line)) {
      return { url: 'http://127.0.0.1:' + line, stop: async () => { child.stdin.end(); await exit; } };
    }
  }
  throw new Error('History service exited before publishing its port');
}

async function writeFilterReports(folder) {
  const reports = [
    ['harmonyos','局外复测','20261204_113000'], ['android','通用测试','20261203_120000'],
    ['ios','通用测试','20261202_133000'], ['harmonyos','局内基线','20261201_112000'],
    ['android','十一月记录','20261102_113000']
  ];
  const names = [];
  for (const [platform, label, stamp] of reports) {
    const name = platform + '/' + label + '_' + stamp + '/perfcollect_' + stamp + '.jsonl';
    await fs.mkdir(path.dirname(path.join(folder, name)), {recursive:true});
    const rows = platform === 'android' ? [
      {event:'meta',platform}, {t_ms:500,fps:{fps:55}}
    ] : [
      {event:'meta',platform,format:'perfcollect-platform-v1',execution:'synthetic',session_id:stamp},
      {event:'sample_batch',payload:{samples:[{sample_id:'1',source_timestamp:{value:1,unit:'s'},
        metrics:{fps:{unit:'fps',scope:'process',source:'fixture',value:55}}}]}},
      {event:'session_end',payload:{status:'complete',sample_count:1}}
    ];
    await fs.writeFile(path.join(folder, name), rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
    await fs.writeFile(path.join(folder, name.replace(/\.jsonl$/,'.html')),
      '<!doctype html><meta charset="utf-8"><main id="archive">'+name+'</main>');
    names.push(name);
  }
  await fs.writeFile(path.join(folder,'legacy.jsonl'), '{"event":"meta","platform":"android"}\n');
  return names.concat('legacy.jsonl');
}

async function checkCardLayout(browser, url, names) {
  const page = await browser.newPage({viewport:{width:1280,height:560},reducedMotion:'reduce'});
  const runs = await (await page.request.get(url+'/api/runs')).json();
  const [harmony, android, ios, recording, shortAndroid] = names.map(name=>runs.find(run=>run.name===name));
  Object.assign(android, {remark:'安卓连续两局测试'.repeat(5), points:12345678, size_kb:1234567.8});
  recording.is_recording = true;
  await page.route('**/api/runs', route=>route.fulfill({json:runs}));
  await page.goto(url+'/report.html#name='+encodeURIComponent(shortAndroid.name));
  await page.locator('#history-drawer-toggle').click();
  await page.locator('#runs .run-item').last().waitFor();
  assert.equal((await page.locator('#run-list').boundingBox()).width,290);
  // Reserve the Windows scrollbar gutter even when the host uses overlay scrollbars.
  await page.locator('#runs').evaluate(box => {
    if (box.clientWidth > 247) box.style.maxWidth = 247 + box.offsetWidth - box.clientWidth + 'px';
  });
  for (const run of [android, shortAndroid, harmony, ios, recording]) {
    const row = page.locator('.run-item[data-name="'+run.name+'"]');
    const result = await row.evaluate(el => {
      const bounds = selector=>el.querySelector(selector).getBoundingClientRect();
      const title=bounds('.run-name > span'), meta=bounds('.run-meta'), facts=bounds('.run-facts');
      const buttons = [...el.querySelectorAll('.run-actions > *, .run-trash')];
      const rects = buttons.map(button=>button.getBoundingClientRect());
      return {
        width:title.width, height:el.offsetHeight,
        title:el.querySelector('.run-name > span').textContent,
        meta:el.querySelector('.run-meta').textContent,
        stacked:title.bottom<=meta.top && meta.bottom<=facts.top && title.left===facts.left,
        content:[...el.querySelectorAll('.run-facts span')].map(item=>item.textContent),
        actions:buttons.map(button=>button.classList[0]),
        fits:rects.every((r,i)=>buttons[i].checkVisibility() && r.width>=32 && r.height>=32 &&
          r.top===rects[0].top && r.top<facts.bottom && r.bottom>facts.top &&
          r.left >= (i ? rects[i-1].right : facts.right) && r.right<=title.right+0.5),
        separated:!el.querySelector('.run-trash') || rects.at(-1).left > rects.at(-2).right,
        clipped:[el,...el.querySelectorAll('.run-name > span,.run-facts span')].some(node=>
          node.clientWidth<node.scrollWidth || node.clientHeight<node.scrollHeight)
      };
    });
    // The long Android title is allowed to grow. Single-line fixtures should stay near the 88px preview.
    if (run !== android) assert.ok(result.height<=92, run.name+' compact card height '+result.height);
    assert.ok(Math.abs(result.width-225)<=4, run.name+' full-width title');
    assert.equal(result.title, run.remark || run.name);
    assert.ok(result.meta.toLowerCase().includes(run.platform) && result.meta.includes(run.mtime));
    assert.deepEqual(result.content,[run.points+' 点',run.size_kb+' KB']);
    const actions = ['open-report-btn','rename-btn','report-favorite','compare-btn'];
    if (!run.is_recording) actions.push('run-trash');
    assert.deepEqual(result.actions,actions);
    assert.ok(result.stacked && result.fits && result.separated && !result.clipped,
      run.name+' '+JSON.stringify(result));
  }
  const archive = run=>page.locator('.run-item[data-name="'+run.name+'"] .open-report-btn');
  const selected = page.locator('#runs .run-item.active');
  const historyUrl = page.url();
  for (const run of [android, ios, harmony]) {
    const params = {name:run.name.replace(/\.jsonl$/,'.html')};
    if (run.platform!=='android') params.batch = '1';
    const button = archive(run);
    for (const key of [null,'Enter','Space']) {
      const [report] = await Promise.all([
        page.waitForEvent('popup',{timeout:5000}), key ? button.press(key) : button.click()
      ]);
      await report.waitForLoadState();
      const opened = new URL(report.url());
      assert.equal(opened.origin+opened.pathname,url+'/api/raw');
      assert.deepEqual(Object.fromEntries(opened.searchParams),params);
      assert.equal(await report.locator('#archive').textContent({timeout:3000}),run.name);
      assert.equal(page.context().pages().length,2);
      await report.close();
      assert.equal(page.url(),historyUrl);
      assert.equal(await selected.getAttribute('data-name'),shortAndroid.name);
    }
  }
  // An existing sidecar must not bypass the in-progress guard.
  await archive(recording).click();
  await page.locator('#pd-toast').getByText('采集结束后可打开独立报告',{exact:true}).waitFor({timeout:2000});
  assert.equal(page.context().pages().length,1);
  assert.equal(page.url(),historyUrl);
  assert.equal(await selected.getAttribute('data-name'),shortAndroid.name);
  await page.close();
}

async function checkFilters(browser, url, names) {
  const page = await browser.newPage({viewport:{width:1280,height:800},timezoneId:'Asia/Shanghai',reducedMotion:'reduce'});
  const errors = [];
  page.on('pageerror', error=>errors.push(error.message));
  await page.clock.setFixedTime(new Date('2026-12-04T12:00:00+08:00'));
  const [today, android, ios, baseline, november] = names;
  const row = name => page.locator('.run-item[data-name="' + name + '"]');
  const keyword = page.locator('#filter-keyword'), systems = page.getByRole('combobox', {name:'系统筛选'});
  const favorites = page.locator('#favorite-filter'), picker = page.locator('#filter-calendar');
  async function expectRows(wanted) {
    await page.waitForFunction(list => {
      const found = Array.from(document.querySelectorAll('#runs .run-item'), el=>el.dataset.name);
      return JSON.stringify(found) === JSON.stringify(list) &&
        document.querySelector('#filter-result-count').textContent.replace(/\s/g,'') === list.length+'份';
    }, wanted, {timeout:10000});
  }
  async function system(label) {
    await systems.click();
    await page.getByRole('option',{name:label,exact:true}).click();
  }
  async function openDates(width) {
    if (width) await page.setViewportSize({width,height:740});
    await page.locator('#filter-calendar-toggle').click();
    await picker.waitFor({state:'visible'});
    const bounds = await picker.boundingBox();
    const viewport = page.viewportSize();
    assert.ok(bounds.x >= -1 && bounds.y >= -1 && bounds.x+bounds.width <= viewport.width+1 &&
      bounds.y+bounds.height <= viewport.height+1, 'calendar stays within the viewport');
  }
  const day = (side, date) => picker.getByRole('button',{name:side+'日期 '+date,exact:true});
  const active = async name => assert.equal(await page.locator('#runs .active').getAttribute('data-name'),name);

  await page.goto(url+'/report.html#name='+encodeURIComponent(baseline));
  await page.locator('#history-drawer-toggle').click();
  await expectRows(names);
  await active(baseline);
  await keyword.fill('通用');
  await expectRows([android,ios]);
  await active(android);
  await system('iOS');
  await expectRows([ios]);
  await system('HarmonyOS');
  await expectRows([]);
  await page.getByRole('button',{name:'清除筛选'}).click();
  await expectRows(names);
  await row(android).locator('.compare-btn').click();
  await row(ios).locator('.compare-btn').click();
  await page.locator('#compare-panel .cmp-row').first().waitFor();

  // Applying a range is explicit, and both boundary dates are included.
  await openDates();
  assert.equal(await picker.evaluate(el=>getComputedStyle(el).transitionDuration),'0s');
  await day('开始','2026-12-02').click();
  await day('结束','2026-12-03').click();
  await expectRows(names);
  await page.locator('#filter-date-apply').click();
  await expectRows([android,ios]);
  await openDates();
  await day('开始','2026-12-04').click();
  assert.equal(await page.locator('#filter-date-apply').isDisabled(),true);
  await page.locator('#filter-date-cancel').click();
  await expectRows([android,ios]);
  await openDates(390);
  await day('开始','2026-12-04').click();
  await day('结束','2026-12-04').click();
  await page.locator('#filter-date-apply').click();
  await expectRows([today]);
  await openDates();
  await page.keyboard.press('Escape');
  await picker.waitFor({state:'hidden'});
  assert.equal(await page.locator('#filter-calendar-toggle').evaluate(el=>el===document.activeElement),true);
  await page.keyboard.press('Enter');
  await picker.waitFor({state:'visible'});
  await page.locator('#filter-date-clear').click();
  await expectRows(names);
  // November 2 is displayed without leading zeroes. The undated legacy file
  // returns when the range is cleared, and never matches an applied range.
  await openDates();
  await page.keyboard.press('PageUp');
  await page.keyboard.press('ArrowLeft');
  await page.keyboard.press('ArrowLeft');
  await page.keyboard.press('Enter');
  await picker.getByRole('button',{name:'结束日期 上个月'}).click();
  await day('结束','2026-11-02').click();
  await page.locator('#filter-date-apply').click();
  await expectRows([november]);
  assert.equal(await page.locator('#filter-start-button').innerText(),'26/11/2');
  await openDates();
  await page.locator('#filter-date-clear').click();
  await expectRows(names);
  assert.equal(await row(ios).locator('.compare-btn').getAttribute('class'),'compare-btn on');

  // Only-favorites follows server changes made outside this tab on the regular poll.
  await row(ios).locator('.report-favorite').click();
  await favorites.click();
  await expectRows([ios]);
  assert.equal(await favorites.locator('.favorite-particle').first().evaluate(el=>getComputedStyle(el).display),'none');
  const write = await page.request.post(url+'/api/report-favorite',{data:{file:android,favorite:true}});
  assert.equal((await write.json()).favorite,true);
  await expectRows([android,ios]);
  await page.emulateMedia({reducedMotion:'no-preference'});
  await row(ios).locator('.report-favorite').focus();
  await page.keyboard.press('Space');
  await expectRows([android]);
  assert.ok(await favorites.evaluate(el=>el===document.activeElement));
  await page.emulateMedia({reducedMotion:'reduce'});
  await row(android).locator('.rename-btn').click();
  await row(android).locator('.run-rename-input').fill('已复核');
  await row(android).locator('.run-rename-input').press('Enter');
  const renamed = android.replace('通用测试','已复核');
  await expectRows([renamed]);
  assert.equal(await row(renamed).locator('.report-favorite').getAttribute('aria-pressed'),'true');
  assert.equal(await row(renamed).locator('.compare-btn').getAttribute('class'),'compare-btn on');
  await page.locator('#compare-panel').getByText('已复核',{exact:false}).first().waitFor({state:'visible'});
  await row(renamed).locator('.report-favorite').click();
  await expectRows([]);
  await favorites.click();
  await keyword.fill('不存在'); await keyword.fill('已复核');
  await expectRows([renamed]);
  await active(renamed);
  assert.deepEqual(errors,[]);
  await page.close();
}

async function checkTwoBursts(button, initiallyFavorite) {
  const results = await button.evaluate(el => {
    const glyph = el.querySelector('.favorite-glyph');
    const particle = glyph.querySelector('circle');
    const previous = [];
    return [0,1].map(() => {
      el.click();
      const [flight] = glyph.getAnimations();
      // Sample two instants of the actual animation independently of machine speed.
      function sample(ms) {
        flight.currentTime = ms;
        const style = getComputedStyle(particle);
        return {y:new DOMMatrixReadOnly(style.transform).m42, opacity:Number(style.opacity)};
      }
      const early = sample(60), late = sample(180);
      const restarted = !previous.length || (flight !== previous[0] && previous[0].playState === 'idle');
      previous.push(flight);
      return {early, late, restarted, filled:getComputedStyle(glyph.querySelector('path')).fillOpacity};
    });
  });
  assert.deepEqual(results.map(r=>r.filled), initiallyFavorite ? ['0','1'] : ['1','0']);
  for (const {early, late, restarted} of results) {
    assert.ok(restarted && early.opacity > 0 && late.opacity > 0 && late.y < early.y,
      'each click starts a fresh, visible outward burst');
  }
  assert.deepEqual(results[0].early, results[1].early);
  assert.deepEqual(results[0].late, results[1].late);
}

async function check() {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), 'perfcollect-favorite-'));
  let service, browser;
  try {
    await fs.mkdir(path.join(folder, 'harmonyos'));
    const names = ['a.jsonl', 'harmonyos/b.jsonl'];
    for (const name of names) {
      await fs.writeFile(path.join(folder, name), '{"event":"meta","platform":"android"}\n{"fps":45,"t_ms":500}\n');
    }
    service = await historyService(folder);
    browser = await chromium.launch({channel:'msedge',headless:true,ignoreDefaultArgs:['--hide-scrollbars']});
    let page = await browser.newPage({reducedMotion:'no-preference'});
    await page.goto(service.url + '/report.html#name=a.jsonl');
    await page.locator('#history-drawer-toggle').click();
    const row = page.locator('.run-item[data-name="harmonyos/b.jsonl"]');
    const star = row.locator('.report-favorite');
    await star.waitFor();
    assert.deepEqual(await star.evaluate(el => [el.previousElementSibling.className, el.nextElementSibling.className]), ['rename-btn','compare-btn']);
    await row.locator('.rename-btn').press('Enter');
    await row.locator('.run-rename-input').press('Escape');
    assert.ok(await row.locator('.rename-btn').evaluate(el=>document.activeElement===el));
    await row.locator('.compare-btn').press('Space');
    assert.equal(await row.locator('.compare-btn').getAttribute('aria-pressed'),'true');
    await star.focus();
    await page.keyboard.press('Space');
    await page.waitForFunction(() => document.querySelector('[data-name="harmonyos/b.jsonl"] .report-favorite')?.getAttribute('aria-pressed') === 'true');
    const stored = async (wanted) => {
      await page.waitForFunction(async value => {
        const runs = await (await fetch('/api/runs')).json();
        return runs.find(r=>r.name==='harmonyos/b.jsonl')?.favorite===value;
      }, wanted);
    };
    await stored(true);
    assert.equal(await row.locator('.compare-btn').getAttribute('class'), 'compare-btn on');
    assert.equal(await page.locator('#runs .active').getAttribute('data-name'), 'a.jsonl');
    await checkTwoBursts(page.locator('#favorite-filter'), false);

    // A second intent arrives while the opposite request is still outstanding.
    await page.route('**/api/report-favorite', async route => {
      await new Promise(resolve=>setTimeout(resolve,250));
      await route.continue();
    });
    const reversed = page.waitForResponse(r=>r.url().endsWith('/api/report-favorite') && r.request().postDataJSON().favorite===true);
    await checkTwoBursts(star, true);
    await reversed;
    await stored(true);
    await page.close();
    await service.stop();
    service = await historyService(folder);
    page = await browser.newPage({reducedMotion:'reduce'});
    await page.goto(service.url + '/report.html#name=a.jsonl');
    await page.locator('#history-drawer-toggle').click();
    const reopened = page.locator('[data-name="harmonyos/b.jsonl"] .report-favorite');
    await reopened.waitFor();
    assert.equal(await reopened.getAttribute('aria-pressed'), 'true');
    assert.equal(await reopened.evaluate(el=>getComputedStyle(el.querySelector('circle')).display),'none');
    await reopened.focus();
    await page.keyboard.press('Enter');
    await stored(false);
    assert.equal(await reopened.getAttribute('aria-pressed'),'false');
    assert.equal(await reopened.locator('.favorite-glyph').evaluate(el=>el.getAnimations().length),0);
    await page.route('**/api/report-favorite', route=>route.fulfill({
      status:409, contentType:'application/json', body:JSON.stringify({ok:false,error:'fixture write failure'})
    }));
    await reopened.click();
    await page.getByText('fixture write failure').waitFor();
    assert.equal(await reopened.getAttribute('aria-pressed'),'false');
    await stored(false);
    await page.close();
    await service.stop();
    service = null;
    const filtered = path.join(folder,'filtered');
    const reports = await writeFilterReports(filtered);
    service = await historyService(filtered);
    await checkCardLayout(browser, service.url, reports);
    await checkFilters(browser, service.url, reports);
    console.log('History card layout, filters, date boundaries, favorites and comparison verified in Edge');
  } finally {
    if (browser) await browser.close();
    if (service) await service.stop();
    await fs.rm(folder,{recursive:true,force:true});
  }
}
check().catch(error=>{console.error(error);process.exitCode=1;});
