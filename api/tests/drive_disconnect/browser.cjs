// Launch a disposable Chrome process and kill it during a held drive gesture.
const {chromium} = require('playwright-core');
async function trial() {
  const url = process.argv[2];
  const direction = process.argv[3];
  const server = await chromium.launchServer({channel:'chrome', headless:true});
  try {
    const browser = await chromium.connect(server.wsEndpoint());
    const page = await browser.newPage();
    await page.addInitScript(() => {
      const send = RTCDataChannel.prototype.send;
      RTCDataChannel.prototype.send = function(data) {
        if (this.label === 'drive') console.debug('drive-sent', data, performance.now());
        return send.call(this, data);
      };
    });
    await page.goto(url);
    // Map the browser's monotonic clock to the API runner's monotonic clock.
    const calibration = await page.evaluate(async () => {
      let best;
      for (let i=0; i<12; i++) {
        const a=performance.now(), host=await (await fetch('/clock')).json(), b=performance.now();
        if (!best || b-a < best.rtt) best={offset:host-(a+b)/2000, rtt:b-a};
      }
      return best;
    });
    let count=0, last;
    const disconnected = new Promise(resolve => browser.once('disconnected', resolve));
    page.on('console', msg => {
      const [event, value, t] = msg.text().split(' ');
      if (event !== 'drive-sent' || value !== direction) return;
      last=Number(t)/1000+calibration.offset;
      if (++count === 8) server.process().kill('SIGKILL');
    });
    await page.locator('#connect:visible').click();
    const button=page.locator('[data-drive='+direction+']');
    await button.hover({timeout:25000});
    await page.mouse.down();
    let timer;
    try {
      await Promise.race([disconnected, new Promise((_,reject) => {
        timer=setTimeout(()=>reject(Error('Timed out waiting for held commands')),10000);
      })]);
    } finally {clearTimeout(timer);}
    if (count !== 8) throw Error('Chrome exited before the cut');
    console.log(JSON.stringify({last, clockErrorMs:calibration.rtt/2}));
  } finally {await server.close();}
}
trial().catch(err=>{console.error(err);process.exitCode=1;});
