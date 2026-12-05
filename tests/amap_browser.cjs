// Run by test_amap_browser.py against a guarded loopback fixture; AMap's script is replaced by a stand-in.
const assert = require('node:assert/strict');
const [origin, engine, mode, key, code] = process.argv.slice(2);
const playwright = require(process.env.PHH_P4_PLAYWRIGHT);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);

const standIn = `window.__maps = [];
window.AMap = {
  Map: class { constructor(c, o) { this.options = o; this.layers = []; window.__maps.push(this); }
    on(name, f) { if (name === 'complete') setTimeout(f, 20); } add(x) { this.layers.push(...x); }
    remove(x) { this.layers = this.layers.filter(l => !x.includes(l)); } setFitView() { this.fitted = true; } destroy() {} },
  Polyline: class { constructor(o) { Object.assign(this, o); } }
};`;

(async () => {
  const browser = await playwright[engine].launch();
  try {
    const context = await browser.newContext({viewport: {width: 390, height: 844}});
    const external = [], errors = [], bodies = [];
    await context.route('**/*', r => {
      const u = new URL(r.request().url());
      if (u.origin === origin) return r.continue();
      external.push(u.href);
      if (mode === 'amap' && u.origin === 'https://webapi.amap.com' && u.pathname === '/maps')
        return r.fulfill({status: 200, contentType: 'application/javascript', body: standIn});
      return r.abort();
    });
    // every message each window receives, recorded before any page script
    await context.addInitScript(() => addEventListener('message', e => (window.__got ||= []).push(e.data)));
    await context.addCookies([{name: 'phh_fixture', value: '1', url: origin, httpOnly: true}]);
    const page = await context.newPage();
    page.on('pageerror', e => errors.push(e.message));
    page.on('response', async r => { if (r.url().startsWith(origin) && !r.url().endsWith('/api/maps/config')) bodies.push(await r.text().catch(() => '')); });
    page.setDefaultTimeout(10000);
    await page.goto(origin + '/smoke');
    await page.locator('#ride polyline').first().waitFor();
    await page.locator('#thumb polyline').first().waitFor();
    if (mode === 'amap') {
      await page.locator('#ride .ride-map__canvas--ready').waitFor();
      await page.locator('#thumb .ride-map__canvas--ready').waitFor();
      assert.deepEqual(await page.locator('iframe').evaluateAll(f => f.map(x => x.getAttribute('sandbox'))), ['allow-scripts', 'allow-scripts']);
      assert.equal(await page.evaluate(() => [typeof window.AMap, typeof window._AMapSecurityConfig].join()), 'undefined,undefined',
        'nothing of AMap runs in the health page');
      const frames = page.frames().filter(f => f.url() === origin + '/map-frame');
      assert.equal(frames.length, 2);
      const seen = [];
      for (const frame of frames) {
        await frame.waitForFunction(() => window.__maps?.length);
        seen.push(await frame.evaluate(() => {
          const blocked = f => { try { f(); return false; } catch (e) { return e.name === 'SecurityError'; } };
          return {origin: self.origin, parentDocument: blocked(() => parent.document.body), parentStorage: blocked(() => parent.localStorage.length),
            storage: blocked(() => localStorage.length), cookie: blocked(() => document.cookie),
            security: window._AMapSecurityConfig, messages: window.__got,
            maps: window.__maps.map(m => ({zoom: m.options.zoomEnable, fitted: !!m.fitted, lines: m.layers.map(l => ({color: l.strokeColor, path: l.path}))}))};
        }));
      }
      for (const f of seen) {
        assert.deepEqual([f.origin, f.parentDocument, f.parentStorage, f.storage, f.cookie], ['null', true, true, true, true]);
        assert.deepEqual(f.security, {securityJsCode: code});
        assert.equal(f.messages.length, 1);
        assert.deepEqual(Object.keys(f.messages[0]).sort(), ['interactive', 'key', 'lines', 'securityCode', 'type', 'version']);
        assert.ok(f.messages[0].lines.every(l => Object.keys(l).sort().join() === 'color,path' && l.path.every(p => p.length === 2)),
          'only colours and coordinate pairs are posted');
      }
      const maps = seen.flatMap(f => f.maps);
      assert.deepEqual(maps.map(m => m.zoom).sort(), [false, true], 'the thumbnail cannot be zoomed');
      assert.ok(maps.every(m => m.fitted && m.lines.length && m.lines.every(l => /^#[0-9a-f]{6}$/.test(l.color))));
      const wgs = await page.evaluate(async () => (await (await fetch('/api/activities/3/track')).json()).segments[0][0]);
      const drawn = maps.find(m => m.zoom).lines[0].path[0];
      assert.ok(Math.abs(drawn[0] - wgs[0]) + Math.abs(drawn[1] - wgs[1]) > 0.001, 'converted coordinates are drawn');
      const detail = frames[seen.findIndex(f => f.maps[0].zoom)];
      await page.locator('#ride select').selectOption('power_w');
      await detail.waitForFunction(() => new Set(window.__maps[0].layers.map(l => l.strokeColor)).size > 3);
      assert.ok((await detail.evaluate(() => window.__got.slice(1))).every(m => Object.keys(m).sort().join() === 'lines,type'));
      // malformed posts change nothing
      const before = await detail.evaluate(() => window.__maps[0].layers.length);
      await page.evaluate(() => { for (const f of document.querySelectorAll('iframe')) {
        f.contentWindow.postMessage({type: 'phh-map-lines', lines: [{color: 'red', path: [[0, 0], [1, 1]]}]}, '*');
        f.contentWindow.postMessage({type: 'phh-map-lines', lines: [{color: '#000000', path: [[0, 0, 7], [1, 1, 7]]}]}, '*'); } });
      await detail.waitForFunction(() => window.__got.length >= 4);
      assert.equal(await detail.evaluate(() => window.__maps[0].layers.length), before);
      const kept = await page.evaluate(async () => JSON.stringify([document.documentElement.outerHTML, {...localStorage}, {...sessionStorage},
        document.cookie, location.href, performance.getEntries().map(e => e.name), 'caches' in window ? await caches.keys() : []]));
      assert.ok(!kept.includes(code), 'the health page keeps the code nowhere');
      assert.equal(external.length, 2, 'one script request per frame');
      assert.ok(external.every(u => u === `https://webapi.amap.com/maps?v=2.0&key=${key}`));
    } else if (mode === 'blocked') {
      await page.getByText('底图不可用，仅显示轨迹').waitFor();
      assert.equal(await page.locator('#ride .ride-map__canvas--ready, #thumb .ride-map__canvas--ready').count(), 0);
      assert.ok(await page.locator('#thumb svg').isVisible());
    } else {
      await page.getByText('底图不可用，仅显示轨迹').waitFor();
      assert.deepEqual(external, [], 'nothing is requested from outside without a key');
    }
    assert.deepEqual(errors, []);
    assert.ok(bodies.length > 3 && !bodies.some(b => b.includes(code)) && !external.some(u => u.includes(code)),
      'the security code is in no other response and in no request URL');
    console.log(`${engine} ${mode}: OK`);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
