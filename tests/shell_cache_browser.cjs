const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { createHash } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { createServer } = require('node:http');
const { resolve } = require('node:path');
const { once } = require('node:events');
const engine = process.argv[2];
const { [engine]: browserType } = require(process.env.PHH_P4_PLAYWRIGHT);
const web = 'backend/app/web';
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const git = (...args) => execFileSync('git', args);
// Freeze the deployed baseline even when the candidate branch moves.
const old = 'ea136eb99bc7b5c650cef81670c03c9e3847bad7';
const prefix = git('rev-parse', '--show-prefix').toString().trim();
const assets = root => {
  const index = root('index.html');
  const urls = [...index.toString().matchAll(/(?:src|href)="([^"?]+\.(?:js|css)\?v=\d+)"/g)].map(m => m[1]);
  assert.equal(new Set(urls).size, 8);
  const versions = new Set(urls.map(url => url.split('?v=')[1]));
  assert.equal(versions.size, 1);
  const [version] = versions;
  const sw = root('sw.js').toString();
  assert.ok(sw.includes(`"phh-shell-v${version}"`));
  assert.deepEqual([...sw.matchAll(/"([^"?]+\.(?:js|css)\?v=\d+)"/g)].map(m => m[1]).sort(), urls.toSorted());
  const files = new Map([['index.html', index], ['sw.js', Buffer.from(sw)]]);
  for (const name of [...urls.map(u => u.split('?')[0]), 'manifest.webmanifest', 'icon.svg']) files.set(name, root(name));
  return { version, files, app: urls.find(u => u.startsWith('app.js?')), urls };
};

async function main() {
  const baseline = assets(name => git('show', `${old}:${prefix}${web}/${name}`));
  const candidate = assets(name => readFileSync(resolve(web, name)));
  assert.notEqual(candidate.version, baseline.version, 'changed app.js must use a new shell version');
  assert.notEqual(digest(candidate.files.get('app.js')), digest(baseline.files.get('app.js')));
  let active = baseline, failInstall = false, offline = false, denied = 0;
  const mime = { html: 'text/html', js: 'text/javascript', css: 'text/css', webmanifest: 'application/manifest+json', svg: 'image/svg+xml' };
  const server = createServer((req, res) => {
    if (offline) return req.socket.destroy();
    const url = new URL(req.url, 'http://localhost');
    res.setHeader('Cache-Control', 'no-store'); // offline assertions must use Cache Storage, not HTTP cache
    if (url.pathname.startsWith('/api/') || url.pathname === '/map-frame') {
      res.setHeader('Content-Type', 'application/json');
      return res.end('{"items":[],"agreement":{}}'); // synthetic only; these paths must not be cached
    }
    if (!url.pathname.startsWith('/app/')) { res.statusCode = 404; return res.end(); }
    const file = url.pathname.slice(5) || 'index.html';
    if ((failInstall && file === 'icon.svg') || !active.files.has(file)) {
      if (file === 'icon.svg') denied++;
      res.statusCode = 404; return res.end();
    }
    res.setHeader('Content-Type', mime[file.split('.').at(-1)]);
    res.end(active.files.get(file));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const origin = `http://127.0.0.1:${server.address().port}`;
  const url = `${origin}/app/#/trends`;
  let browser;
  try {
    browser = await browserType.launch({ headless: true });
    const context = await browser.newContext({ serviceWorkers: 'allow', viewport: { width: 390, height: 844 } });
    const name = pkg => `phh-shell-v${pkg.version}`;
    const waitControl = page => page.waitForFunction(() => !!navigator.serviceWorker.controller, null, {timeout: 10000});
    const open = async (page, pkg, reload = false) => {
      const js = page.waitForResponse(r => r.url() === `${origin}/app/${pkg.app}`, {timeout: 10000});
      const html = await (reload ? page.reload({timeout: 10000}) : page.goto(url, {timeout: 10000}));
      assert.equal(digest(await html.body()), digest(pkg.files.get('index.html')));
      assert.equal(digest(await (await js).body()), digest(pkg.files.get('app.js')));
    };
    const offlineOpen = async pkg => {
      offline = true;
      const page = await context.newPage();
      try { await open(page, pkg); await waitControl(page); }
      finally { await page.close(); offline = false; }
    };
    const installed = async (page, pkg, previous) => {
      await page.waitForFunction(async ({current, previous}) => {
        const names = await caches.keys();
        return navigator.serviceWorker.controller && names.includes(current) && !names.includes(previous);
      }, {current: name(pkg), previous: name(previous)}, {timeout: 12000});
      const cached = await page.evaluate(async ({cache, urls}) => {
        const store = await caches.open(cache);
        const hashes = {};
        for (const url of urls) {
          const response = await store.match(url);
          if (!response) throw Error(`Missing precache entry ${url}`);
          const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', await response.arrayBuffer()));
          hashes[url] = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
        }
        for (const url of ['/api/analytics/hrv-beats', '/map-frame']) {
          if (!(await fetch(url)).ok) throw Error(`Synthetic request failed: ${url}`);
        }
        const entries = await Promise.all((await caches.keys()).filter(n => n.startsWith('phh-shell-')).map(async n => (await (await caches.open(n)).keys()).map(r => new URL(r.url).pathname)));
        return { hashes, entries: entries.flat(), marker: await (await (await caches.open('unrelated-cache')).match('/marker')).text() };
      }, {cache: name(pkg), urls: pkg.urls});
      for (const item of pkg.urls) assert.equal(cached.hashes[item], digest(pkg.files.get(item.split('?')[0])), item);
      assert.ok(cached.entries.every(p => !p.startsWith('/api/') && p !== '/map-frame'));
      assert.equal(cached.marker, 'keep');
    };
    const update = page => page.evaluate(async () => {
      const registration = await navigator.serviceWorker.getRegistration();
      // update() can resolve before install; observe its terminal state separately.
      const settled = new Promise((resolve, reject) => {
        const deadline = setTimeout(() => reject(Error('Service worker install did not settle')), 10000);
        registration.addEventListener('updatefound', () => {
          const worker = registration.installing;
          const check = () => {
            if (!['activated', 'redundant'].includes(worker.state)) return;
            clearTimeout(deadline);
            worker.removeEventListener('statechange', check);
            resolve(worker.state);
          };
          worker.addEventListener('statechange', check);
          check();
        }, {once: true});
      });
      const [, state] = await Promise.all([registration.update(), settled]);
      return state;
    });

    const oldTab = await context.newPage();
    const errors = [];
    oldTab.on('pageerror', error => errors.push(error.message));
    await open(oldTab, baseline);
    await waitControl(oldTab);
    await oldTab.evaluate(async () => (await caches.open('unrelated-cache')).put('/marker', new Response('keep')));
    await offlineOpen(baseline);
    await oldTab.evaluate(() => { window.originalController = navigator.serviceWorker.controller; });
    active = candidate;
    failInstall = true;
    assert.equal(await update(oldTab), 'redundant');
    assert.ok(denied > 0, 'failed candidate install must have actually fetched the failing asset');
    assert.ok(await oldTab.evaluate(() => navigator.serviceWorker.controller === window.originalController));
    await offlineOpen(baseline);

    failInstall = false;
    await update(oldTab);
    await installed(oldTab, candidate, baseline);
    assert.ok(await oldTab.evaluate(() => navigator.serviceWorker.controller !== window.originalController));
    await oldTab.locator('[data-act="ttab"][data-v="recovery"]').click({timeout: 10000});
    await oldTab.getByText('静息心率 · 90 天', {exact: true}).waitFor({timeout: 10000});
    assert.deepEqual(errors, []);
    const newTab = await context.newPage();
    await open(newTab, candidate);
    await open(oldTab, candidate, true);
    await offlineOpen(candidate);

    active = baseline;
    await update(oldTab);
    await installed(oldTab, baseline, candidate);
    await open(oldTab, baseline, true);
    await offlineOpen(baseline);
    console.log(`${engine}: v${baseline.version} → failed install → v${candidate.version} → rollback v${baseline.version}; online/offline bytes, old-tab interaction and cache isolation verified`);
  } finally {
    try { await browser?.close(); }
    finally { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); }
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
