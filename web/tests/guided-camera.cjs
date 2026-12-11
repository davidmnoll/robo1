const {chromium}=require('playwright-core');
const assert=require('node:assert/strict');
(async()=>{
// Run with playwright-core on the Node module path and the dedicated dev trial credentials.
const origin='https://dev.robo1.app';
const browser=await chromium.launch({channel:'chrome',args:['--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream','--autoplay-policy=no-user-gesture-required']});
let sid,ownerToken;
async function req(path,data,token,method=data?'POST':'GET'){
 const r=await fetch(origin+'/api'+path,{method,headers:{'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})},body:data?JSON.stringify(data):undefined});
 if(!r.ok)throw Error(path+' '+r.status);return r.json();
}
try {
const title='Camera trial '+Date.now();
async function page(host){
 const {access_token}=await req('/auth/login',{email:process.env.ROBO1_TRIAL_USER,password:process.env.ROBO1_TRIAL_PASSWORD});
 if(host){
   const car=await req('/car',null,access_token);
   if(car.station || car.proposal || car.members.length!==1)throw Error('Use an idle solo trial account');
   ownerToken=access_token;sid=(await req('/lobbies',{name:title,is_public:false,game_style:'remote'},ownerToken)).id;}
 const c=await browser.newContext({permissions:['camera']});const p=await c.newPage();p.setDefaultTimeout(20000);
 p.on('pageerror',e=>console.log('Page error:',e.message));
 await p.addInitScript(({access_token,name})=>{if(window!==top)return;localStorage.setItem('arenaToken',access_token);localStorage.setItem('arenaUserEmail',name);},{access_token,name:process.env.ROBO1_TRIAL_USER});
 await p.goto(origin+'/#search?q='+encodeURIComponent(title));return p;
}
const host=await page(true);
const card=p=>p.locator('.lobby-card').filter({hasText:title});
await card(host).waitFor({state:'attached'});
if(!await card(host).isVisible())await host.locator('#offline-toggle-btn').click();
await card(host).getByRole('button',{name:'Edit station'}).click();
await host.locator('#start-phone-guide').click();
await host.getByText('Camera shared with station viewers.').waitFor();
console.log('Phone host registered');
const rider=await page(false);
await card(rider).getByRole('button',{name:'Enter',exact:true}).click();
await rider.waitForFunction(()=>document.querySelector('#table-board #station-feed')?.getVideoPlaybackQuality().totalVideoFrames>3,null,{timeout:30000});
console.log('Desktop received live camera frames');
await rider.keyboard.down('w');await rider.waitForTimeout(600);
assert.equal(await host.locator('#guide-cue').textContent(),'Stand by');await rider.keyboard.up('w');
await host.locator('#guide-pilot').selectOption({index:1});
await rider.bringToFront();await rider.locator('.guide-pad').waitFor();
await rider.keyboard.down('w');await rider.keyboard.down('i');
await host.waitForFunction(()=>document.querySelector('#guide-cue').textContent==='Walk forward · Tilt camera up');
await rider.keyboard.up('w');await rider.keyboard.up('i');
await host.getByText('Stand by',{exact:true}).waitFor();
await rider.keyboard.down('a');await host.getByText('Turn left',{exact:true}).waitFor();
await rider.close();await host.getByText('Stand by',{exact:true}).waitFor();
const track=await host.evaluateHandle(()=>document.querySelector('#guide-preview').srcObject.getVideoTracks()[0]);
await host.locator('#guide-end').click();
assert.equal(await track.evaluate(t=>t.readyState),'ended');
console.log('PASS live FPV, selected rider, walking and camera cues, key release, disconnect and camera shutdown.');
}finally{await browser.close();if(sid)await req('/lobbies/'+sid,null,ownerToken,'DELETE');}
})().catch(e=>{console.error(e.message);process.exitCode=1});
