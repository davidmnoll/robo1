import {drawFloorView,floorPixel,floorSample} from './floorView.js';
import {destinationPicker} from './waypoints.js';
export function guideControls(surface,send,video,client,guided=true){
  const origin=video.parentNode, anchor=video.nextSibling, keys=new Set(), held=new Map();
  if(!guided){
    surface.append(video);
    return {close(){origin.insertBefore(video,anchor);}};
  }
  const hint=document.createElement('p');hint.textContent='Waiting for the phone holder to enable guidance.';
  const controls=document.createElement('div');controls.className='guide-pad';
  const bindings=[['w','Forward'],['s','Back'],['a','Turn left'],['d','Turn right'],
    ['j','Aim left'],['l','Aim right'],['i','Tilt up'],['k','Tilt down']];
  const events=new AbortController(), options={signal:events.signal};
  surface.append(video,hint,controls);
  const minimap=document.createElement('canvas');minimap.width=180;minimap.height=125;minimap.hidden=true;
  minimap.setAttribute('aria-label','Surveyed floor and waypoint');surface.append(minimap);
  let floor=null,floorAt=0;
  video.addEventListener('click',event=>{
    if(!floor?.position || !floor.waypoint_inputs?.includes('camera') || performance.now()-floorAt>1600)return;
    const point=floorPixel(video,event),pixels=floorSample(video);
    if(point && pixels)send({type:'floor_pick',map_id:floor.map_id,...point,pixels});
  },options);
  minimap.addEventListener('click',event=>{
    if(!floor?.position || !floor.waypoint_inputs?.includes('map') || performance.now()-floorAt>1600)return;
    const point=minimap.mapPoint?.(event);
    if(point)send({type:'floor_pick',input:'map',map_id:floor.map_id,u:point[0],v:point[1]});
  },options);
  const closePicker=destinationPicker(surface,client);
  for(const [key,label] of bindings){
    const b=document.createElement('button');b.type='button';b.textContent=label;controls.append(b);
    b.onpointerdown=e=>{e.preventDefault();b.setPointerCapture(e.pointerId);held.set(e.pointerId,key);};
    b.onlostpointercapture=e=>held.delete(e.pointerId);
  }
  function reset(){keys.clear();held.clear();}
  function keyEvent(e){
    if(!surface.closest('dialog')?.open || e.ctrlKey || e.metaKey || e.altKey || e.target.closest?.('input,textarea,select,[contenteditable]'))return;
    const key=e.key.toLowerCase();if(!bindings.some(pair=>pair[0]===key))return;
    e.preventDefault();e.stopImmediatePropagation();
    if(e.type==='keyup')keys.delete(key);else keys.add(key);
  }
  window.addEventListener('keydown',keyEvent,{...options,capture:true});
  window.addEventListener('keyup',keyEvent,{...options,capture:true});
  window.addEventListener('blur',reset,options);
  document.addEventListener('visibilitychange',reset,options);
  let timeout,lastFrame=-1,frameTime=0;
  function tick(m){
    clearTimeout(timeout);controls.hidden=false;
    hint.textContent='W/S walk · A/D turn · I/J/K/L aim';
    timeout=setTimeout(()=>{reset();controls.hidden=true;hint.textContent='Guidance paused.';},650);
    const pressed=new Set([...keys,...held.values()]);
    const pad=Array.from(navigator.getGamepads?.()||[]).find(p=>p?.mapping==='standard');
    const axis=(pos,neg,stick)=>Math.max(-1,Math.min(1,Number(pressed.has(pos))-Number(pressed.has(neg))+(Math.abs(stick)>.18?stick:0)));
    const axes=[0,axis('w','s',-pad?.axes[1]),0,axis('a','d',-pad?.axes[0]),0,0];
    const camera={type:'camera_ptz',pan_delta:axis('j','l',-pad?.axes[2]),tilt_delta:axis('i','k',-pad?.axes[3])};
    const frame=video.getVideoPlaybackQuality?.().totalVideoFrames ?? video.currentTime;
    if(frame!==lastFrame){lastFrame=frame;frameTime=performance.now();}
    if(!document.hasFocus() || document.hidden || video.paused || video.readyState<2 || performance.now()-frameTime>500){
      axes.fill(0);camera.pan_delta=camera.tilt_delta=0;
    }
    send({type:'joy',axes,camera,tick:m.tick});
  }
  controls.hidden=true;
  return {tick,floor(map){
    if(map.type==='floor_unavailable'){floor=null;minimap.hidden=true;return;}
    floor=map;floorAt=performance.now();if(map.minimap_requested)drawFloorView(minimap,map);else minimap.hidden=true;
    minimap.setAttribute('aria-label',map.outcome==='succeeded'?'Floor waypoint reached':map.goal?'Floor map with current waypoint':'Surveyed floor');
    if(map.position)video.title='Click the floor to place a waypoint';
  },close(){closePicker();video.removeAttribute('title');clearTimeout(timeout);events.abort();origin.insertBefore(video,anchor);}};
}
