// Exercise real dashboard polling with isolated authentication responses.
const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');

(async () => {
  const origin = process.env.ROBO1_TRIAL_ORIGIN || 'https://dev.robo1.app';
  const browser = await chromium.launch({channel:'chrome'});
  try {
    const page = await browser.newPage({viewport:{width:390,height:844}});
    await page.addInitScript(origin => {
      if (window !== top || location.origin !== origin) return;
      sessionStorage.setItem('arenaToken','expired-session');
      sessionStorage.setItem('arenaUserEmail','trial');
    }, origin);
    let lateResponse;
    await page.routeWebSocket('**/*', () => {});
    await page.route('**/api/**', async route => {
      const r = route.request(), path = new URL(r.url()).pathname;
      if (path.endsWith('/auth/login')) {
        return route.fulfill({json:{access_token:'renewed-session',user:{email:'trial'}}});
      }
      if (r.headers().authorization === 'Bearer expired-session') {
        if (!lateResponse && path.endsWith('/billing/wallet')) {
          lateResponse = () => route.fulfill({status:401,json:{}});
          return;
        }
        return route.fulfill({status:401,json:{}});
      }
      return route.fulfill({json:[]});
    });
    await page.goto(origin);
    const overlay = page.locator('#reauth-overlay'), password = page.locator('#reauth-password');
    await overlay.waitFor({state:'visible'});
    await password.fill('partially typed password');
    await page.waitForResponse(r => r.status()===401 && r.request().headers().authorization==='Bearer expired-session');
    await page.evaluate(()=>new Promise(requestAnimationFrame));
    assert.equal(await password.inputValue(),'partially typed password');
    await password.press('Enter');
    await overlay.waitFor({state:'hidden'});
    assert(lateResponse, 'Expected a pending request from before sign-in');
    const stale = page.waitForEvent('requestfinished',r => r.url().endsWith('/billing/wallet') && r.headers().authorization==='Bearer expired-session');
    await lateResponse();
    await stale;
    await page.evaluate(()=>new Promise(requestAnimationFrame));
    assert.equal(await overlay.isVisible(),false);
    assert.equal(await password.inputValue(),'');
    console.log('PASS password survives polling and stale responses cannot reopen the prompt');
  } finally { await browser.close(); }
})().catch(error=>{console.error(error.message);process.exitCode=1;});
