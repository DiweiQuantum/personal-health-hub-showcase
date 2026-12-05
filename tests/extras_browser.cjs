// Run by test_extras_browser.py against a guarded loopback fixture; never a real hub.
const assert = require('node:assert/strict');
const path = require('node:path');
const [origin, engine] = process.argv.slice(2);
const playwright = require(process.env.PHH_P4_PLAYWRIGHT);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);

async function fits(page, width, theme, where) {
  const got = await page.evaluate(width => {
    const wide = [...document.querySelectorAll('main .card, main .banner, main button, main input')].filter(n => {
      const b = n.getBoundingClientRect();
      return b.width > 0 && (b.left < -1 || b.right > width + 1);
    }).map(n => n.className || n.tagName);
    return {scroll: document.documentElement.scrollWidth <= width, wide, theme: getComputedStyle(document.documentElement).colorScheme};
  }, width);
  assert.deepEqual(got, {scroll: true, wide: [], theme}, `${engine} ${width} ${theme} ${where}`);
  if (process.env.PHH_EXTRAS_SCREENSHOTS) await page.screenshot({path: path.join(process.env.PHH_EXTRAS_SCREENSHOTS, `${engine}-${width}-${theme}-${where}.png`), fullPage: true});
}

async function recoveryRace(page, tab, text) {
  const endpoint = '**/api/analytics/hrv-beats?days=30';
  const pending = [];
  await page.route(endpoint, route => new Promise(resolve => pending.push(async (status, json) => {
    const finished = page.waitForEvent('requestfinished', request => request === route.request());
    await route.fulfill({status, json});
    await finished;
    // Let the response body and its UI continuation complete before negative DOM assertions.
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    resolve();
  })));
  const recovery = async () => {
    const requested = page.waitForRequest(endpoint);
    await tab('recovery');
    await requested;
    // All these conditions must hold while the HRV response is still gated.
    await page.getByText('HRV · 90 天', {exact: true}).waitFor();
    await page.getByText('静息心率 · 90 天', {exact: true}).waitFor();
    await page.getByText('正在读取逐拍数据……', {exact: true}).waitFor();
  };
  const beats = page.locator('.x-beats');
  const payload = note => ({note, agreement: {}, items: [
    {date_local: '2026-01-01', night_series: 4, night_ln_rmssd: 3, night_rmssd: 20},
    {date_local: '2026-01-02', night_series: 4, night_ln_rmssd: 4, night_rmssd: 55}
  ]});
  await recovery();
  await tab('load');
  await text('.x-consistency');
  await pending.shift()(503, {detail: 'stale failure'});
  assert.equal(await beats.count(), 0, 'late failure must not replace the load pane');
  assert.match(await text('.x-consistency'), /连续达标/);

  await recovery();
  await pending.shift()(500, {detail: 'synthetic unavailable'});
  assert.match(await text('.x-beats'), /读取失败.*500/);
  await page.getByText('静息心率 · 90 天', {exact: true}).waitFor();

  await tab('load');
  await text('.x-consistency');
  await recovery();
  await tab('load');
  await text('.x-consistency');
  await recovery();
  const [old, current] = pending.splice(0);
  await current(200, payload('current recovery'));
  assert.match(await text('.x-beats'), /current recovery/);
  await old(200, payload('stale recovery'));
  assert.match(await text('.x-beats'), /current recovery/);

  // The DOM guard alone is not enough: a late response can poison the next visit.
  const unexpectedRequests = [];
  const onRequest = request => {
    if (new URL(request.url()).pathname === '/api/analytics/hrv-beats') unexpectedRequests.push(request.url());
  };
  page.on('request', onRequest);
  await tab('load');
  await text('.x-consistency');
  assert.equal(await beats.count(), 0);
  await tab('recovery');
  assert.match(await text('.x-beats'), /current recovery/, 're-entry must reuse the current HRV response, not the late response');
  page.off('request', onRequest);
  assert.deepEqual(unexpectedRequests, [], 're-entry inside the cache TTL should not fetch HRV again');

  const chart = beats.locator('.cw');
  await chart.locator('svg').hover();
  await chart.locator('.tip').waitFor();
  await page.unroute(endpoint);
}

async function cell(browser, width, theme) {
  const context = await browser.newContext({viewport: {width, height: 844}, colorScheme: theme, hasTouch: true, serviceWorkers: 'block'});
  const external = [], errors = [], dialogs = [];
  await context.route('**/*', r => new URL(r.request().url()).origin === origin ? r.continue() : (external.push(r.request().url()), r.abort()));
  await context.addCookies([{name: 'phh_fixture', value: '1', url: origin, httpOnly: true}]);
  const page = await context.newPage();
  page.on('pageerror', e => errors.push(e.message));
  page.on('dialog', async d => { dialogs.push(d.message()); await d.accept(); });
  page.setDefaultTimeout(7000);
  const text = async selector => { await page.locator(selector).first().waitFor(); return page.locator(selector).first().textContent(); };
  const tab = async key => { await page.locator(`[data-act=ttab][data-v=${key}]`).click(); };
  try {
    await page.goto(origin + '/app/#/today');
    await text('.x-alert');
    assert.match(await text('.glu-stale'), /Nightscout 已 \d+ 小时没有新数据/);
    assert.equal(await page.locator('.staging-note').count(), 0, 'the real hub never shows the test-environment note');
    assert.match(await text('.x-alert'), /警示.*静息心率.*不是诊断/s);
    assert.match(await text('.x-bedtime'), /候选 · 未验证.*晚间提醒/s);
    assert.match(await text('.training-advice'), /恢复骑行 30 分钟.*身体异常预警为警示级别/s);
    assert.match(await text('.x-tension'), /压力.*\d+ \/ 100.*截至.*0 放松.*100 高.*运动.*平均.*最高.*50 以上.*不等于心理压力/s);
    assert.ok(await page.locator('.x-tension svg rect').count() > 50);
    assert.ok(await page.locator('.x-tension rect.x-q').evaluateAll(r => new Set(r.map(x => x.getAttribute('fill'))).size) > 4, 'the colour is continuous, not four bands');
    assert.equal(await page.locator('.x-tension rect.x-ex').count(), 12, 'workout slots are drawn separately');
    assert.equal(await page.locator('.x-tension rect.x-rec').count(), 24, 'two hours after the workout are drawn as recovery');
    assert.match(await text('.x-tension'), /运动后恢复.*运动后恢复 2 小时/s);
    assert.match(await text('.energy-card'), /睡眠充电\+41\.2.*训练−28\.0.*压力−12\.4.*休息回升\+3\.2.*起床值校准 −1\.5.*14:00–17:00 持续中度压力/s);
    assert.doesNotMatch((await page.locator('main').textContent()).replaceAll('身体紧绷状态', ''), /紧绷/);
    await fits(page, width, theme, 'today');
    // each save re-renders the page: wait for the new render before touching the card again
    for (const enabled of [false, true]) {
      await page.locator('[data-bed-enabled]').setChecked(enabled);
      await page.evaluate(() => document.querySelector('[data-bed-enabled]').dataset.old = '1');
      await page.locator('[data-act=x-bed-save]').click();
      await page.locator('[data-bed-enabled]:not([data-old])').waitFor();
      assert.equal(await page.locator('[data-bed-enabled]').isChecked(), enabled);
    }

    await page.goto(origin + '/app/#/training');
    assert.match(await text('.x-plan'), /阈值间歇.*245–269 W.*推送/s);
    assert.match(await text('.x-plan'), /×1\.15 封顶/);
    await fits(page, width, theme, 'training');
    await page.locator('[data-act=x-plan-push]').click();
    await page.getByText('需要用邮箱登录后才能确认，请刷新页面重新登录。').waitFor();   // no signed-in user yet
    assert.equal(dialogs.length, 1, 'pushing asks for confirmation');

    await page.goto(origin + '/app/#/training/3');
    assert.match(await text('.x-ride'), /血糖正常不代表糖原充足.*暂无补给记录/s);
    assert.match(await text('.x-ride'), /虚线：插值，仅显示.*断联未补齐/s);
    assert.equal(await page.locator('.x-ride path.interp').count(), 1, 'the short hole is joined dashed');
    assert.ok(await page.locator('.x-ride svg.chart').count() >= 1);
    await fits(page, width, theme, 'ride');

    await page.goto(origin + '/app/#/trends');
    await tab('power');
    assert.match(await text('.x-power'), /eFTP.*ramp/s);
    assert.equal(await page.locator('[data-act=x-ftp-confirm]').count(), 0, 'a low estimate cannot be confirmed');
    await fits(page, width, theme, 'power');
    assert.match(await text('.x-zones'), /193 bpm.*178 bpm.*确认使用这组区间/s);
    assert.match(await text('.x-mass'), /暂无体重数据，可用体重秤同步到 Apple 健康/);
    // the fixture database is shared by the four cells: only the first one starts unconfirmed
    if (width === 320 && theme === 'light') assert.match(await text('.x-ftp'), /确认 FTP 后启用功率负荷/);
    assert.match(await text('.x-durability'), /2000 kJ.*5 分钟功率.*20 分钟功率/s);
    assert.match(await text('.x-banister'), /沿用 42\/7/);
    await page.locator('[data-ftp-watts]').fill('250');
    await page.locator('[data-act=a-ftp-set]').click();
    await page.getByText('需要用邮箱登录后才能确认，请刷新页面重新登录。').waitFor();
    await context.addCookies([{name: 'phh_user', value: '1', url: origin, httpOnly: true}]);
    await page.locator('[data-ftp-watts]').fill('250');
    await page.locator('[data-act=a-ftp-set]').click();
    await page.locator('.x-ftp', {hasText: '已确认'}).waitFor();
    await tab('load');
    assert.match(await text('.x-consistency'), /连续达标/);
    assert.match(await text('.x-multisport'), /功率负荷/);
    await fits(page, width, theme, 'load');
    await tab('glucose');
    assert.match(await text('.x-fueling'), /血糖正常不代表糖原充足/);
    await fits(page, width, theme, 'fueling');
    await tab('recovery');
    assert.match(await text('.x-beats'), /还没有逐拍心跳数据.*心搏序列.*仍用 Apple 的 HRV/s);
    await fits(page, width, theme, 'hrv-beats');
    await tab('week');
    assert.match(await text('.x-weekly'), /下周重点/);
    await fits(page, width, theme, 'weekly');
    if (width === 390 && theme === 'light') {
      await page.reload(); // start with an empty in-memory API cache
      await text('.x-weekly');
      await recoveryRace(page, tab, text);
      console.log(`${engine} recovery: baseline cards before HRV, isolated HTTP failure, stale responses rejected, chart interactive`);
    }
    assert.deepEqual({external, errors}, {external: [], errors: []});
    console.log(`${engine} ${width}px ${theme}: new cards OK`);
  } finally { await context.close(); }
}

(async () => {
  const browser = await playwright[engine].launch();
  try {
    for (const width of [320, 390]) for (const theme of ['light', 'dark']) await cell(browser, width, theme);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
