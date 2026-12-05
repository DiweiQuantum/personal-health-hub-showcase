const assert = require('node:assert/strict');
const {chromium} = require(process.env.PHH_P2_TEST_PLAYWRIGHT);
const base = process.argv[2];
const map = '/api/maps/basemap.pmtiles';
const cdn = new Set([
  'https://cdn.jsdelivr.net/npm/pmtiles@4.3.0/dist/pmtiles.js',
  'https://cdn.jsdelivr.net/npm/maplibre-gl@4.7.1/dist/maplibre-gl.js',
  'https://cdn.jsdelivr.net/npm/maplibre-gl@4.7.1/dist/maplibre-gl.css'
]);

(async () => {
  const browser = await chromium.launch({args:['--enable-unsafe-swiftshader']});
  try {
    for (const [width, colorScheme, missing] of [[320,'dark',true],[390,'light',false]]) {
      const context = await browser.newContext({viewport:{width,height:640},colorScheme});
      assert.equal((await context.request.get(base+map,{headers:{Range:'bytes=0-10'}})).status(),401);
      await context.addCookies([{name:'phh_fixture',value:'1',url:base}]);
      const page=await context.newPage(), external=[], failures=[], ranges=[];
      page.on('pageerror', e => failures.push(e.message));
      page.on('response',r => {if (r.url() === base+map && r.status() === 206) ranges.push(r.headers()['content-range']);});
      await page.route('**/*', route => {
        const u=route.request().url();
        if (!u.startsWith(base+'/')) {
          external.push(u);
          if (!cdn.has(u)) return route.abort();
        }
        if (missing && u === base+map) return route.fulfill({status:404});
        return route.continue();
      });
      await page.goto(base+'/smoke');
      await page.waitForSelector('.ride-map__comparison');
      await page.locator('.ride-map select').selectOption('power_w');
      assert.match(await page.locator('.ride-map__legend').textContent(),/350 W/);
      assert.equal(await page.locator('table tbody tr').count(),3);
      if (missing) {
        await page.getByText(/仅显示轨迹/).waitFor();
        assert.ok(await page.locator('.ride-map svg polyline').count() > 1);
        assert.equal(await page.locator('.ride-map__canvas--ready').count(),0);
        assert.deepEqual(external,[]);
      } else {
        await page.waitForSelector('.ride-map__canvas--ready',{timeout:25000});
        assert.ok(await page.getByText('© OpenStreetMap').isVisible());
        assert.ok(ranges.length >= 2);
        assert.deepEqual(new Set(external),cdn);
      }
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth),width);
      assert.deepEqual(failures,[]);
      await context.close();
    }
  } finally {await browser.close();}
})().catch(e=>{console.error(e); process.exitCode=1;});
