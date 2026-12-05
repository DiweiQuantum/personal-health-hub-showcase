// Run by test_p4_browser.py against a guarded loopback fixture; never a real hub.
const assert = require('node:assert/strict');
const path = require('node:path');
const [origin, engine] = process.argv.slice(2);
const playwright = require(process.env.PHH_P4_PLAYWRIGHT);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const read = (page, route) => page.evaluate(async route => {
  const response = await fetch(`/api/${route}`);
  if (!response.ok) throw Error(`${response.status} ${route}`);
  return response.json();
}, route);

async function fit(page, width, theme, ordered = []) {
  const layout = await page.evaluate(({width, theme, ordered}) => {
    const boxes = ordered.map(selector => document.querySelector(selector)?.getBoundingClientRect());
    const main = document.querySelector('main');
    const bottomTab = document.querySelector('.tabs');
    const cardBounds = [...main.querySelectorAll('.card')].every(node => {
      const {left, right} = node.getBoundingClientRect();
      return left >= -1 && right <= width + 1;
    });
    return [window.innerWidth === width, document.documentElement.scrollWidth <= width,
      getComputedStyle(document.documentElement).colorScheme === theme,
      boxes.every((b, i) => b && b.width > 0 && b.height > 0 && (!i || b.top >= boxes[i - 1].bottom)),
      cardBounds, Number.parseFloat(getComputedStyle(main).paddingBottom) >= bottomTab.offsetHeight];
  }, {width, theme, ordered});
  assert.deepEqual(layout, [true, true, true, true, true, true], `${engine} ${width} ${theme}: viewport, scroll width, theme, order, cards, bottom clearance`);
  const clear = await page.evaluate(ordered => ordered.every(selector => {
    const node = document.querySelector(selector);
    node.scrollIntoView({block:'center'});
    const box = node.getBoundingClientRect(), nav = document.querySelector('.tabs').getBoundingClientRect();
    return box.top >= -1 && box.bottom <= nav.top;
  }), ordered);
  assert.ok(clear, `${engine} ${width} ${theme}: each homepage card fits above the bottom tabs when scrolled`);
  if (ordered.length) await page.evaluate(() => scrollTo(0,0));
}

async function testCell(browser, width, theme) {
  const context = await browser.newContext({viewport: {width, height: 844}, colorScheme: theme, deviceScaleFactor: 1, hasTouch: true, timezoneId: 'America/Los_Angeles'});
  let external = [], dialogs = [], errors = [], basemapChecks = 0, energyRefreshes = 0;
  await context.route('**/*', r => {
    if (new URL(r.request().url()).origin !== origin) { external.push(r.request().url()); return r.abort(); }

    if (r.request().url().endsWith('/api/maps/basemap.pmtiles')) basemapChecks++;
    return r.continue();
  });
  await context.addCookies([{name:'phh_fixture', value:'1', url:origin, httpOnly:true}]);
  const page = await context.newPage();
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname === '/api/analytics/energy' && url.searchParams.has('revision')) energyRefreshes++;
  });
  page.on('pageerror', e => errors.push(e.message));
  page.on('dialog', async d => { dialogs.push(d.message()); await d.dismiss(); });
  page.setDefaultTimeout(7000);
  const order = ['.training-advice', '.today-scores', '.energy-card', '.checkin-card', '.latest-ride', '.weekly-target'];
  const home = () => page.locator('.latest-ride .ride-map__comparison').waitFor();
  const byFeel = n => page.locator(`[data-act=feel][data-v="${n}"]`);
  const savedFeel = n => page.locator(`[data-act=feel][data-v="${n}"][aria-pressed=true]`).waitFor();
  const savedMode = mode => page.locator(`[data-act=training-setting][data-saved="${mode}"]:enabled`).waitFor();
  try {
    await page.goto(origin + '/p4-bootstrap');
    await page.evaluate(async () => {
      const old = await caches.open('phh-shell-v29');
      await old.put('/app/', new Response('old fixture shell'));
    });
    await page.clock.install();
    await page.goto(origin + '/app/');
    await home();
    await fit(page, width, theme, order);
    const live = (await read(page, 'coach/training-advice')).advice;
    const brief = await read(page, 'coach/daily/latest');
    assert.equal(await page.locator('.advice-summary').textContent(), live.plan);
    assert.ok(brief.content.includes(live.plan), 'same default inputs give the same deterministic advice');
    assert.equal(live.auto_increase, live.status === 'planned');
    assert.deepEqual(await page.locator('.today-scores .blbl').allTextContents(), ['恢复', '睡眠', '负荷']);
    assert.match(await page.locator('.today-scores .bring').last().textContent(), /0\.0/); // an actual zero, not missing
    assert.match(await page.locator('.energy-reading').textContent(), /58.*截至 \d\d:\d\d，距今 \d+ 分钟/);
    const ageAtNextTick = ms => page.evaluate(ms => {
      document.querySelector('.energy-card').dataset.energyAsOf = new Date(Date.now() + 30000 - ms).toISOString();
    }, ms);
    await ageAtNextTick(179 * 60000);
    await page.clock.runFor(30000);
    assert.match(await page.locator('.energy-reading').textContent(), /58.*距今 17[89] 分钟/);
    await ageAtNextTick(180 * 60000 + 5000);
    await page.clock.runFor(30000);
    assert.match(await page.locator('.energy-reading').textContent(), /数据未同步.*距今 180 分钟/);
    await ageAtNextTick(-60000);
    await page.clock.runFor(30000);
    assert.match(await page.locator('.energy-card').textContent(), /数据未同步/);
    await page.evaluate(() => { document.cookie = 'phh_energy_refresh=1; path=/'; });
    for (let i = 0; i < 3 && !(await page.getByText('73', {exact:true}).count()); i++) {
      await page.clock.runFor(31000);
      await page.waitForTimeout(100);
    }
    await page.getByText('73', {exact:true}).waitFor();
    const unchanged = page.waitForResponse(r => new URL(r.url()).pathname === '/api/analytics/energy/sync');
    await page.clock.runFor(30000);
    await unchanged;
    assert.equal(energyRefreshes, 1, 'a published revision refreshes the energy card once');
    await page.evaluate(() => { document.cookie = 'phh_energy_refresh=; Max-Age=0; path=/'; });
    assert.match(await page.locator('.energy-events').textContent(), /11:30 骑行 −28\.0/);
    assert.match(await page.locator('.energy-card path').first().getAttribute('d'), /^M[^M]+L[^M]+M[^M]+$/);
    assert.equal(await page.locator('.energy-card svg circle').count(), 3);
    assert.match(await page.locator('.latest-ride').textContent(), /各隐藏 200 米/);
    assert.match(await page.locator('.latest-ride .ride-map__comparison').textContent(), /此前 2 次同向骑行的中位数/);
    assert.equal(await page.locator('.latest-ride svg polyline').count(), 1);
    assert.equal(await page.locator('.latest-ride select,.latest-ride table').count(), 0);
    assert.equal(basemapChecks, 0, 'preview does not request a basemap');
    assert.match(await page.locator('.weekly-target').textContent(), /暂无周目标.*暂无完成负荷/s);
    assert.equal(await page.locator('.weekly-target progress').count(), 0);
    if (process.env.PHH_P4_SCREENSHOTS) await page.screenshot({path:path.join(process.env.PHH_P4_SCREENSHOTS, `${engine}-${width}-${theme}.png`), fullPage:true});

    const day = (await read(page, 'checkin?days=1')).today;
    await byFeel(4).click(); await savedFeel(4);
    await context.setExtraHTTPHeaders({'x-phh-matrix':'fail-write'});
    await byFeel(2).click();
    await page.getByText('保存失败，请重试。', {exact:true}).waitFor();
    await savedFeel(4);
    await context.setExtraHTTPHeaders({});
    await byFeel(2).click(); await savedFeel(2);
    const checks = (await read(page, 'checkin?days=1')).items;
    assert.deepEqual(checks.map(x => [x.date_local,x.feel]), [[day, 2]]);

    await page.locator('.latest-ride a').click();
    await page.getByText(/底图不可用，仅显示轨迹/).waitFor();
    const colors = page.locator('.ride-map__controls select'), strokes = page.locator('.ride-map__stage polyline');
    let previous = await strokes.evaluateAll(nodes => nodes.map(n => n.getAttribute('stroke')).join());
    for (const metric of ['power_w', 'heart_rate_bpm', 'speed_mps']) {
      await colors.selectOption(metric);
      const next = await strokes.evaluateAll(nodes => nodes.map(n => n.getAttribute('stroke')).join());
      assert.notEqual(next, previous); previous = next;
    }
    assert.equal(await page.locator('.ride-map__table tbody tr').count(), 3);
    await fit(page, width, theme);
    await page.locator('.back').click();
    const settings = page.locator('[data-act=training-setting]');
    await settings.waitFor();
    const initial = await settings.inputValue();
    const other = initial === 'standard' ? 'conservative' : 'standard';
    await context.setExtraHTTPHeaders({'x-phh-matrix':'fail-write'});
    await settings.selectOption(other);
    await page.getByText('训练积极度保存失败，请重试。', {exact:true}).waitFor();
    assert.equal(await settings.inputValue(), initial);
    await context.setExtraHTTPHeaders({});
    for (const mode of ['conservative', 'standard', 'aggressive']) {
      if (await settings.inputValue() !== mode) await settings.selectOption(mode);
      await savedMode(mode);
      assert.equal((await read(page, 'coach/training-settings')).training_aggressiveness, mode);
      assert.equal((await read(page, 'coach/training-advice')).advice.mode, mode);
    }
    await fit(page, width, theme);
    const appScript = await page.locator('script[src^="app.js?v="]').getAttribute('src');
    const version = new URLSearchParams(appScript.split('?')[1]).get('v');
    assert.match(version, /^\d+$/);
    const shell = `phh-shell-v${version}`;
    await page.waitForFunction(async name => navigator.serviceWorker.controller && (await caches.keys()).includes(name), shell);
    const cache = await page.evaluate(async name => ({names:await caches.keys(), urls:(await (await caches.open(name)).keys()).map(r => r.url)}), shell);
    assert.ok(!cache.names.includes('phh-shell-v29'));
    for (const asset of ['app.css', 'app.js', 'components/ride-map/ride-map.js', 'components/ride-map/ride-map.css']) {
      assert.ok(cache.urls.includes(`${origin}/app/${asset}?v=${version}`));
    }
    assert.ok(cache.urls.every(u => !new URL(u).pathname.includes('/api/')));
    await page.reload(); await savedMode('aggressive');

    await context.setExtraHTTPHeaders({'x-phh-matrix':theme === 'dark' ? 'rich-zero' : 'rich'});
    await page.goto(origin + '/app/'); await home();
    assert.match(await page.locator('.training-advice').textContent(), /35 分钟.*120–135 bpm/s);
    assert.equal(await page.locator('.weekly-target progress').getAttribute('max'), '100');
    assert.equal(await page.locator('.weekly-target progress').getAttribute('value'), theme === 'dark' ? '0' : '42');
    await fit(page, width, theme, order);

    await context.setExtraHTTPHeaders({'x-phh-matrix':'signed-ctl'});
    await page.reload(); await home();
    assert.match(await page.locator('.weekly-target').textContent(), /-2 ΔCTL/);
    assert.equal(await page.locator('.weekly-target progress').count(), 0);

    await context.setExtraHTTPHeaders({'x-phh-matrix':'missing'});
    await page.reload(); await home();
    assert.equal(await page.locator('.today-scores .bring svg[aria-label*=暂无分数]').count(), 3, 'yesterday cannot impersonate today');
    assert.match(await page.locator('.energy-card').textContent(), /暂无最新电量估算/);
    assert.equal(await page.locator('.energy-card .big,.latest-ride svg').count(), 0);
    assert.match(await page.locator('.latest-ride').textContent(), /隐私遮罩后没有可显示的路段/);
    assert.match(await page.locator('.latest-ride .ride-map__comparison').textContent(), /暂无可比较/);
    await fit(page, width, theme, order);
    assert.deepEqual({external, dialogs, errors}, {external:[], dialogs:[], errors:[]});
    console.log(`${engine} ${width}px ${theme}: populated + empty home, detail, settings, check-in and shell upgrade OK`);
  } finally { await context.close(); }
}

(async () => {
  const browser = await playwright[engine].launch();
  try {
    for (const width of [320, 390]) for (const theme of ['light', 'dark']) await testCell(browser, width, theme);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
