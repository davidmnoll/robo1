const {chromium}=require('playwright-core');
const assert=require('node:assert/strict');
(async()=>{
// Run with playwright-core on the Node module path and the dedicated dev trial credentials.
const origin=process.env.ROBO1_TRIAL_ORIGIN || 'https://dev.robo1.app';
const spatial=process.argv.includes('--spatial');
const waypoints=spatial || process.argv.includes('--waypoints');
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
if(waypoints)await host.evaluate(spatial=>{
  const canvas=document.createElement('canvas');canvas.width=320;canvas.height=240;
  const ctx=canvas.getContext('2d');let marker;
  window.setMarker=async url=>{marker=null;if(url){const img=new Image();img.src=url;await img.decode();marker=img;}};
  let floor=false,offset=0;
  const tile=document.createElement('canvas');tile.width=320;tile.height=360;
  const paint=tile.getContext('2d');paint.fillStyle='white';paint.fillRect(0,0,320,360);
  let seed=12345;
  function rand(){seed=(Math.imul(seed,1664525)+1013904223)>>>0;return seed/4294967296;}
  for(let i=0;i<1800;i++){paint.fillStyle='rgb('+Math.round(rand()*220)+' 80 80)';paint.fillRect(rand()*320,rand()*360,2+rand()*7,2+rand()*7);}
  window.showFloor=(enabled,shift=0)=>{floor=enabled;offset=shift;};
  if(spatial && window.DeviceOrientationEvent)Object.defineProperty(DeviceOrientationEvent,'requestPermission',{configurable:true,value:async()=>'granted'});
  if(spatial)setInterval(()=>{const e=new Event('deviceorientation');e.beta=floor?0:90;e.gamma=0;window.dispatchEvent(e);},100);
  navigator.mediaDevices.getUserMedia=async()=>{
    setInterval(()=>{ctx.fillStyle='white';ctx.fillRect(0,0,320,240);if(floor)ctx.drawImage(tile,0,offset,320,240,0,0,320,240);else if(marker)ctx.drawImage(marker,55,15,210,210);},50);
    return canvas.captureStream(15);
  };
},spatial);
await host.locator('#start-phone-guide').click();
await host.locator('#host-start').click();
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
if(spatial){
  await host.evaluate(()=>window.showFloor(true,60));
  await rider.getByLabel('Surveyed floor',{exact:true}).waitFor();
  const video=rider.locator('#table-board #station-feed');
  await rider.waitForFunction(()=>{
    const video=document.querySelector('#table-board #station-feed');
    const ctx=document.createElement('canvas').getContext('2d');ctx.drawImage(video,0,0,32,24);
    const rgba=ctx.getImageData(0,0,32,24).data;
    return rgba.filter((v,i)=>i%4===0 && v<200).length>90;
  });
  await video.evaluate(el=>{
    const r=el.getBoundingClientRect(), h=Math.min(r.height,r.width*el.videoHeight/el.videoWidth);
    el.dispatchEvent(new MouseEvent('click',{bubbles:true,clientX:r.left+r.width/2,clientY:r.top+r.height/2-h*.22}));
  });
  await rider.getByLabel('Floor map with current waypoint',{exact:true}).waitFor();
  await host.getByText('Walk forward',{exact:true}).waitFor();
  for(const shift of [48,36,24,12]){await host.evaluate(y=>window.showFloor(true,y),shift);await host.waitForTimeout(650);}
  const reached=rider.getByLabel('Floor waypoint reached',{exact:true});
  await reached.waitFor();
  await reached.click({position:{x:90,y:88}});
  await rider.getByLabel('Floor map with current waypoint',{exact:true}).waitFor();
  await host.evaluate(()=>window.showFloor(false));
  console.log('PASS click on the streamed floor, registered map point, measured camera movement and observed arrival.');
}
async function disconnectRider(){
  await rider.locator('.guide-pad').click({position:{x:1,y:1}});
  await rider.keyboard.down('a');await host.getByText('Turn left',{exact:true}).waitFor();
  await rider.close();await host.getByText('Stand by',{exact:true}).waitFor();
}
if(waypoints){
  const base='/stations/'+sid+'/navigation';
  const map=await req(base+'/map',{points:{Door:[0,0],Hall:[2,0]},links:[['Door','Hall']]},ownerToken,'PUT');
  const stitched=await req(base+'/map/segments',{base_revision:map.revision,points:{Door:[0,0],Hall:[0,2],Desk:[0,4]},links:[['Hall','Desk']]},ownerToken);
  const submit=()=>req(base+'/tasks',{map_revision:stitched.revision,destination:'Desk'},ownerToken);
  async function presentMarker(name){
    const r=await fetch(origin+'/api'+base+'/marker?landmark='+name,{headers:{Authorization:'Bearer '+ownerToken}});
    assert(r.ok);await host.evaluate(url=>window.setMarker(url),'data:image/png;base64,'+Buffer.from(await r.arrayBuffer()).toString('base64'));
  }
  await rider.getByText('Walking destination',{exact:true}).click();
  const destination=rider.getByLabel('Destination',{exact:true});
  await destination.selectOption('Hall');
  await rider.getByRole('button',{name:'Request walk',exact:true}).click();
  const replace=rider.getByRole('button',{name:'Replace waypoint',exact:true});
  await replace.waitFor();
  const [previous]=await req(base+'/tasks',null,ownerToken);
  await destination.selectOption('Desk');
  await replace.click();
  await rider.getByText('Desk · waiting',{exact:true}).waitFor();
  const [task]=await req(base+'/tasks',null,ownerToken);
  assert.equal(task.destination,'Desk');
  assert.equal((await req(base+'/tasks/'+previous.id,null,ownerToken)).reason,'replaced');
  await disconnectRider();
  await host.locator('#guide-walk summary').click();
  await host.locator('#guide-task').selectOption(task.id);
  await presentMarker('Door');
  await host.locator('#guide-accept').click();
  await host.waitForFunction(()=>document.querySelector('#guide-position').value==='Door');
  await host.locator('#guide-heading').selectOption('90');
  await host.locator('#guide-observe').click();
  await host.getByText('Walk forward',{exact:true}).waitFor();
  assert.equal((await req(base+'/tasks/'+task.id,null,ownerToken)).next_landmark,'Hall');
  await presentMarker('Desk');
  await host.waitForFunction(()=>document.querySelector('#guide-progress').textContent.includes('succeeded'));
  const complete=await req(base+'/tasks/'+task.id,null,ownerToken);
  assert.equal(complete.evidence.landmark,'Desk');
  const independent=await submit();
  await host.locator('#guide-refresh').click();
  await host.locator('#guide-task').selectOption(independent.id);
  await host.locator('#guide-check').click();
  await host.getByText('Destination marker verified.',{exact:true}).waitFor();
  assert.equal((await req(base+'/tasks/'+independent.id,null,ownerToken)).evidence.attempt,null);
  console.log('PASS stitched route, server joystick cue, camera discharge before intermediate waypoint and discharge without an attempt.');
}else await disconnectRider();
const track=await host.evaluateHandle(()=>document.querySelector('#guide-preview').srcObject.getVideoTracks()[0]);
await host.locator('#guide-end').click();
assert.equal(await track.evaluate(t=>t.readyState),'ended');
if(spatial){
  await host.evaluate(async({sid,ownerToken})=>{
    const ws=new WebSocket(location.origin.replace(/^http/,'ws')+'/api/internal/ws/lobbies?desktop=1');
    await new Promise((resolve,reject)=>{
      ws.onopen=()=>{ws.send(JSON.stringify({lobby:sid,token:ownerToken}));ws.send(JSON.stringify({type:'register_studio',presentation:'board',host_protocol:1}));};
      ws.onerror=()=>reject(Error('Custom host connection failed'));
      ws.onmessage=event=>{
        const msg=JSON.parse(event.data);
        if(msg.type==='studio_error')reject(Error(msg.detail));
        if(msg.type==='studio_ready')resolve();
        if(msg.event==='waypoint')window.receivedWaypoint=msg;
        if(msg.event==='sync'){
          const publish=frame=>ws.send(JSON.stringify({type:'table_update',car:msg.car.id,frame}));
          publish({type:'snapshot',revision:1,nodes:[{id:'ready',group:'header',kind:'text',text:'Map fixture ready'}]});
          publish({type:'navigation/map',map_id:'track',units:'m',polygons:[[[0,0],[6,0],[6,4],[0,4]]]});
          window.enableMinimap=()=>publish({type:'ui/minimap',requested:true,map_id:'track',bounds:[0,0,6,4],width:1,height:1,rgba:'AJlV/w=='});
          window.enableWaypoints=()=>publish({type:'navigation/waypoint',map_id:'track',inputs:['map']});
          window.mapSent=true;
        }
      };
    });
  },{sid,ownerToken});
  const viewer=await page(false);
  await viewer.locator('#table-room[open]').waitFor();
  await viewer.getByText('Map fixture ready',{exact:true}).waitFor();
  assert.equal(await viewer.locator('canvas[aria-label="Station minimap"]:visible').count(),0);
  await host.evaluate(()=>window.enableMinimap());
  await viewer.waitForFunction(()=>{
    const canvas=document.querySelector('canvas[aria-label="Station minimap"]');
    if(!canvas)return false;
    const [r,g,b]=canvas.getContext('2d').getImageData(90,62,1,1).data;
    return r===0 && g===153 && b===85;
  });
  const minimap=viewer.getByLabel('Station minimap',{exact:true});
  await minimap.click();
  await host.evaluate(()=>window.enableWaypoints());
  await viewer.getByTitle('Click to place a waypoint',{exact:true}).click();
  await host.waitForFunction(()=>window.receivedWaypoint?.map_id==='track');
  const selected=await host.evaluate(()=>window.receivedWaypoint.point);
  assert(Math.abs(selected[0]-3)<.1 && Math.abs(selected[1]-2)<.1);
  console.log('PASS independent authored game map and custom rendered minimap over the station channel.');
}
console.log('PASS live FPV, selected rider, walking and camera cues, key release, disconnect and camera shutdown.');
}finally{await browser.close();if(sid)await req('/lobbies/'+sid,null,ownerToken,'DELETE');}
})().catch(e=>{console.error(e.stack);process.exitCode=1});
