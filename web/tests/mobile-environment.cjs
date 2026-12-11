// Run against the mobile dashboard built with VITE_ROBO1_MOBILE=1 and VITE_MOBILE_TESTER_IDS=1.
const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');
const {readFile} = require('node:fs/promises');
const {resolve, extname} = require('node:path');
const http = require('node:http');

(async () => {
  const root = resolve(__dirname, '../../virtual-lobby/dist');
  const server = http.createServer(async (req, res) => {
    const path = new URL(req.url, 'http://localhost').pathname;
    try {
      const file = await readFile(resolve(root, '.' + (path === '/' ? '/index.html' : path)));
      res.setHeader('Content-Type', {'.js':'text/javascript','.css':'text/css','.html':'text/html'}[extname(path)] || 'text/html');
      res.end(file);
    } catch { res.writeHead(404).end(); }
  });
  await new Promise(done => server.listen(0, '127.0.0.1', done));
  const origin = 'http://127.0.0.1:' + server.address().port;
  const browser = await chromium.launch({channel:'chrome'});
  try {
    const page = await browser.newPage();
    let identity = 2;
    const crossed = [];
    await page.route(/^https?:\/\/(?!127\.0\.0\.1)/, async route => {
      const request = route.request(), url = new URL(request.url());
      const dev = url.hostname === 'dev.robo1.app';
      const token = request.headers().authorization;
      if (token && token !== 'Bearer ' + (dev ? 'dev-token' : 'prod-token')) crossed.push(url.hostname);
      const data = url.pathname.endsWith('/auth/login')
        ? {user:{email:'tester'},access_token:dev ? 'dev-token' : 'prod-token'}
        : url.pathname.endsWith('/billing/wallet') ? {wallet:{user_id:identity}} : [];
      await route.fulfill({json:data});
    });
    await page.goto(origin);
    const selector = page.locator('#desktop-environment');
    const login = async () => {
      await page.locator('#auth-email').fill('tester');
      await page.locator('#auth-password').fill('test-password');
      await page.locator('#login-btn').click();
      await page.locator('#dashboard-card').waitFor({state:'visible'});
    };
    await login();
    await page.reload();
    await page.locator('#dashboard-card').waitFor({state:'visible'});
    assert.equal(await selector.isVisible(), false);
    identity = 1;
    await page.reload();
    await selector.waitFor({state:'visible'});
    assert.equal(await selector.inputValue(), 'prod');
    assert.equal(await selector.locator('option').count(), 2);
    await selector.selectOption('dev');
    await page.waitForFunction(()=>window.stationEnvironment==='dev');
    await page.locator('#account-card').waitFor({state:'visible'});
    await login();
    await page.reload();
    await page.waitForFunction(()=>window.stationEnvironment==='dev');
    await page.locator('#dashboard-card').waitFor({state:'visible'});
    await selector.selectOption('prod');
    await page.waitForFunction(()=>window.stationEnvironment==='prod');
    await page.locator('#dashboard-card').waitFor({state:'visible'});
    await selector.selectOption('dev');
    await page.waitForFunction(()=>window.stationEnvironment==='dev');
    identity = 2;
    await page.reload();
    await page.waitForFunction(()=>window.stationEnvironment==='prod');
    assert.equal(await selector.isVisible(), false);
    assert.deepEqual(crossed, []);
    console.log('PASS tester-only selector, environment isolation, return to production, revocation');
  } finally { await browser.close(); server.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
