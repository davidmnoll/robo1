// Run with a private dev Webots station, its test account, and playwright-core.
const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');

(async () => {
  const base = 'https://dev.robo1.app';
  const email = process.env.ROBO1_USERNAME;
  const login = await fetch(base+'/api/auth/login', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({email,password:process.env.ROBO1_PASSWORD}),
  });
  assert(login.ok, 'Dev test account could not sign in');
  const {access_token} = await login.json();
  const browser = await chromium.launch({channel:'chrome',args:['--autoplay-policy=no-user-gesture-required']});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(60000);
    page.on('pageerror',error=>console.log('Dashboard error',error.name,error.message.slice(0,150)));
    page.on('console',msg=>{
      if(msg.type()==='error')console.log('Browser error:',msg.text().replace(/(?:https?|wss?):\/\/[^ ]+/g,'<url>').slice(0,180));
    });
    await page.addInitScript(({email,access_token})=>{
      if(window.top!==window || location.origin!=='https://dev.robo1.app')return;
      localStorage.setItem('arenaToken',access_token);
      localStorage.setItem('arenaUserEmail',email);
      window.observations=[];window.aimEvents=[];
      const send=RTCDataChannel.prototype.send;
      RTCDataChannel.prototype.send=function(data){
        if(typeof data==='string' && data.includes('"aim_')){
          const cmd=JSON.parse(data);
          window.aimEvents.push({type:cmd.type,lease:cmd.lease,at:Math.round(performance.now())});
        }
        return send.call(this,data);
      };
      const pc=RTCPeerConnection.prototype, original=pc.setRemoteDescription;
      window.navigationFacts={};
      const create=pc.createDataChannel;
      pc.createDataChannel=function(...args){
        const channel=create.apply(this,args);
        if(channel.label==='cap')channel.addEventListener('message',event=>{
          const msg=JSON.parse(event.data);
          if(msg.path?.includes('/navigation/'))window.navigationFacts[msg.path]=msg.body?.value;
        });
        return channel;
      };
      pc.setRemoteDescription=function(...args){
        this.addEventListener('datachannel',({channel})=>{
          if(channel.label==='telemetry')channel.addEventListener('message',event=>{
            const data=JSON.parse(event.data);
            if(data.navigation)window.observations.push({...data,receivedAt:Math.round(performance.now())});
          });
        },{once:false});
        return original.apply(this,args);
      };
    },{email,access_token});
    await page.goto(base+'/#search?q=Webots%20Apartment');
    const bot=page.locator('.robot-card').filter({hasText:'bot_alpha'});
    if(!await bot.isVisible()){
      const card=page.locator('.lobby-card').filter({hasText:'Webots Apartment'});
      await card.getByRole('button',{name:'Enter',exact:true}).click();
    }
    await bot.getByRole('button',{name:/stream/i}).click();
    await page.getByRole('button',{name:'Drive',exact:true}).click({timeout:2500}).catch(()=>{});
    await page.waitForFunction(()=>document.querySelector('#robot-video').getVideoPlaybackQuality().totalVideoFrames>5);
    console.log('Dev camera is receiving frames');
    await page.locator('#aim-reticle').waitFor({state:'visible'}).catch(async error=>{
      console.log('Waypoint availability',await page.evaluate(()=>({
        navigation:window.navigationFacts, telemetry:window.observations.length,
        reticleHidden:document.querySelector('#aim-reticle').hidden, visiblePanels:[...document.querySelectorAll('[data-panel]:not([hidden])')].map(el=>el.dataset.panel),
        driveButton:document.querySelector('#take-controls')?.textContent,
      })));
      throw error;
    });
    await page.waitForFunction(()=>window.observations.length>0);
    const video=page.locator('#robot-video');
    const point=await video.evaluate(v=>{
      const rect=v.getBoundingClientRect();
      const height=Math.min(rect.height,rect.width*v.videoHeight/v.videoWidth);
      return {x:rect.x+rect.width/2,y:rect.y+rect.height/2+.43*height};
    });
    await page.mouse.click(point.x,point.y,{button:'right'});
    await page.waitForFunction(()=>window.observations.some(t=>t.navigation.state==='active'),null,{timeout:30000});
    const lease=await page.evaluate(()=>window.aimEvents.find(cmd=>cmd.type==='aim_point').lease);
    await page.waitForFunction(id=>window.observations.some(t=>t.navigation.lease===id && ['arrived','blocked','paused'].includes(t.navigation.state)),lease,{timeout:100000});
    const terminal=await page.evaluate(id=>window.observations.find(t=>t.navigation.lease===id && ['arrived','blocked','paused'].includes(t.navigation.state)),lease);
    assert.equal(terminal.navigation.state,'arrived',JSON.stringify({terminal,sent:await page.evaluate(()=>({first:window.aimEvents[0],last:window.aimEvents.slice(-4),progress:window.observations.slice(-4).map(t=>[t.receivedAt,t.navigation.state])}))}));
    const [gx,gy]=terminal.navigation.goal;
    assert(Math.hypot(terminal.x-gx,terminal.y-gy)<.06);
    assert.deepEqual(terminal.wheel_rad_s,[0,0]);
    assert(terminal.gps_speed_mps<.015);
    await page.getByText('Waypoint reached',{exact:true}).waitFor();
    console.log('PASS dev browser camera click, ROS waypoint, observed arrival and zero wheel commands',JSON.stringify(terminal));
  } finally {await browser.close();}
})().catch(error=>{console.error(error.stack);process.exitCode=1;});
