import {taskFeed,languageTask} from './languageTasks.js';
import {floorSample} from './floorView.js';
import {waypointClient} from './waypoints.js';
// A guide's input is a suggestion to the person holding the camera.
export function guidance(axes,camera){
  const direction=(v,positive,negative)=>v>.28?positive:v<-.28?negative:'';
  return [direction(axes[1],'Walk forward','Step back'),direction(axes[3],'Turn left','Turn right'),
    direction(camera.pan_delta,'Aim camera left','Aim camera right'),direction(camera.tilt_delta,'Tilt camera up','Tilt camera down')]
    .filter(Boolean).join(' · ') || 'Stand by';
}

export function installPhoneGuide({api,request,editing,token,wsBase,ice}){
  const by=id=>document.getElementById(id);
  const modal=by('phone-guide'), preview=by('guide-preview'), pilot=by('guide-pilot'), cue=by('guide-cue'), status=by('guide-status');
  let active=null;
  const progress=by('guide-progress'), tasks=by('guide-task'), position=by('guide-position');
  async function refresh(){
    const room=active;if(!room)return;
    try{const rows=await room.client.list();if(active!==room)return;
      room.tasks=rows;const selected=room.task || tasks.value;
      tasks.replaceChildren(...rows.map(t=>new Option(t.destination+' · '+t.state,t.id)));
      if(rows.some(t=>t.id===selected))tasks.value=selected;
      if(!room.task)progress.textContent=rows.length?'Choose a task to accept.':'No pending walks.';
    }catch(e){progress.textContent=e.message;}
  }
  by('guide-refresh').onclick=refresh;
  by('guide-walk').ontoggle=()=>{if(by('guide-walk').open)refresh();};
  by('guide-map-file').onchange=async e=>{
    try{const file=e.target.files[0];if(!file)return;
      if(file.size>65536)throw Error('Map exceeds 64 KiB');
      await active.client.publish(JSON.parse(await file.text()));progress.textContent='Station map published.';
    }catch(error){progress.textContent=error.message;}
  };
  function action(room,op,extra={}){
    if(!room?.task)return;
    const request=++room.serial;
    if(op==='heartbeat' || op==='observe')room.observation={request,issued:performance.now()};
    send(room,{type:'walking_task',task:room.task,action:op,request,epoch:room.epoch,...extra});
    return room.serial;
  }
  function releaseTask(room){
    if(!room?.task)return;
    action(room,'pause');room.task=null;room.observation=null;
    by('guide-localize').hidden=true;clearCue();progress.textContent='Task paused.';
  }
  async function capture(room,m){
    const task=m.id,nonce=m.capture;
    const draw=()=>{
      if(active!==room || (room.task!==task && room.inspect!==task) || preview.readyState<2)return;
      const canvas=document.createElement('canvas');canvas.width=320;canvas.height=240;
      const ctx=canvas.getContext('2d');ctx.drawImage(preview,0,0,320,240);
      const rgba=ctx.getImageData(0,0,320,240).data;
      let pixels='';
      for(let i=0;i<rgba.length;i+=4)pixels+=String.fromCharCode((rgba[i]+2*rgba[i+1]+rgba[i+2])>>2);
      send(room,{type:'walking_task',task,action:m.action==='inspect'?'verify':'sample',epoch:m.epoch,
        nonce,pixels:btoa(pixels),request:++room.serial});
    };
    if(preview.requestVideoFrameCallback)preview.requestVideoFrameCallback(draw);
    else {const time=preview.currentTime;setTimeout(()=>{if(preview.currentTime!==time)draw();},100);}
  }
  by('guide-check').onclick=()=>{
    const room=active;if(!room || !tasks.value)return;
    room.inspect=tasks.value;send(room,{type:'walking_task',task:room.inspect,action:'inspect',request:++room.serial});
  };
  by('guide-accept').onclick=()=>{
    const room=active,t=room?.tasks?.find(t=>t.id===tasks.value);if(!t)return;
    releaseTask(room);pilot.value='';forget(room);room.task=t.id;room.epoch=null;
    position.replaceChildren(new Option('Select current landmark',''),...t.landmarks.map(n=>new Option(n,n)));
    room.acceptRequest=action(room,'accept');
  };
  function observe(blocked){
    const room=active;if(!position.value || !room?.task)return;
    const request=action(room,'observe',{landmark:position.value,heading:Number(by('guide-heading').value),blocked});
    room.observation={request,issued:performance.now()};
  }
  by('guide-observe').onclick=()=>observe(false);
  by('guide-blocked').onclick=()=>observe(true);
  by('guide-pause').onclick=()=>releaseTask(active);
  function clearCue(){if(cue.textContent!=='Stand by')cue.textContent='Stand by';}
  function stop(close=true){
    const room=active; active=null;
    if(room){
      room.sensors?.abort();clearInterval(room.timer);clearTimeout(room.expiry);
      room.pc?.close();room.ws?.close();room.stream?.getTracks().forEach(t=>t.stop());
    }
    preview.srcObject=null;pilot.replaceChildren(new Option('Nobody',''));clearCue();
    if(close && modal.open)modal.close();
  }
  function fail(room,error){
    if(active!==room)return;
    stop(false);status.textContent=error.message || String(error);by('guide-end').textContent='Close';
  }
  function send(room,msg){if(active===room && room.ws.readyState===WebSocket.OPEN)room.ws.send(JSON.stringify(msg));}
  function forget(room){room.ticks.clear();clearTimeout(room.expiry);clearCue();}
  function releaseFloor(room,action='release'){
    const peer=room.floorPilot || room.previousFloorPilot;
    if(peer)send(room,{type:'floor_view',action,peer});
    room.previousFloorPilot=action==='unlocalized'?peer:null;
    room.floorPilot=null;room.floorRequest=null;room.floorCue=null;
  }
  pilot.onchange=()=>{if(active){releaseFloor(active);releaseTask(active);forget(active);}};
  modal.addEventListener('close',()=>{if(!modal.open)stop(false);});
  by('guide-end').onclick=()=>stop();
  window.addEventListener('pagehide',()=>stop());
  document.addEventListener('visibilitychange',()=>{if(document.hidden && active?.camera)stop();});
  const picker=by('host-picker'), choice=by('host-station-choice');
  const cameraChoice=by('host-camera'), guidanceChoice=by('host-guidance'), taskChoice=by('host-tasks');
  let stations=[], generation=0;
  function refreshChoice(){
    guidanceChoice.disabled=!cameraChoice.checked;
    by('host-start').disabled=!stations.length || !(cameraChoice.checked || taskChoice.checked);
  }
  let preferredGuidance=true;
  guidanceChoice.onchange=()=>{preferredGuidance=guidanceChoice.checked;};
  cameraChoice.onchange=()=>{
    guidanceChoice.checked=cameraChoice.checked && preferredGuidance;
    refreshChoice();
  };
  taskChoice.onchange=refreshChoice;
  async function choose(station) {
    const version=++generation;
    picker.showModal();choice.replaceChildren();stations=[];
    by('host-picker-status').textContent='';preferredGuidance=cameraChoice.checked=guidanceChoice.checked=taskChoice.checked=true;refreshChoice();
    try {
      if(station) stations=[station];
      else {
        const r=await request('/stations/hostable');
        if(!r.ok)throw Error('Could not load stations.');
        const result=await r.json();
        if(version!==generation || !picker.open)return;
        stations=result;
      }
      choice.replaceChildren(...stations.map(s=>new Option(s.name,s.id)));
      if(!stations.length) by('host-picker-status').textContent='Create a remote station or ask its owner for the Host role.';
      refreshChoice();
    } catch(error){by('host-picker-status').textContent=error.message;}
  }
  by('home-host-station').onclick=()=>choose();
  by('host-picker-close').onclick=()=>picker.close();
  by('host-start').onclick=()=>{
    const station=stations.find(s=>s.id===Number(choice.value));
    picker.close();start(station,cameraChoice.checked,cameraChoice.checked && guidanceChoice.checked,taskChoice.checked);
  };
  by('start-phone-guide').onclick=()=>choose(editing());
  async function start(station,camera,guided,receiveTasks){
    const auth=token();
    if(active || !station || !auth)return;
    const room=active={camera,ticks:new Map(), serial:0,client:waypointClient(api(),auth,station.id)};
    room.sensors=new AbortController();
    const orientation=window.DeviceOrientationEvent;
    if(guided && orientation){
      const listen=()=>window.addEventListener('deviceorientation',event=>{
        if(!Number.isFinite(event.beta)||!Number.isFinite(event.gamma))return;
        room.floorFacing=Math.cos(event.beta*Math.PI/180)*Math.cos(event.gamma*Math.PI/180)>.96;
        room.orientationAt=performance.now();
      },{signal:room.sensors.signal});
      if(orientation.requestPermission)orientation.requestPermission().then(p=>{if(p==='granted')listen();}).catch(()=>{});
      else listen();
    }
    by('guide-walk').open=false;by('guide-localize').hidden=true;tasks.replaceChildren();progress.textContent='';
    preview.hidden=!camera;
    for(const el of [cue,pilot.closest('label'),by('guide-walk')])el.hidden=!guided;
    by('host-task-feed').hidden=!receiveTasks;
    by('host-station-title').textContent=station.name;
    const renderTasks=taskFeed(by('host-task-feed'),msg=>send(room,msg),true);
    modal.showModal();by('guide-end').textContent='Stop hosting';
    status.textContent=camera?'Opening camera…':'Connecting…';
    try{
      if(camera && !navigator.mediaDevices?.getUserMedia)throw Error('Open Robo1 over HTTPS to share your camera.');
      const stream=camera?await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:960},height:{ideal:540}},audio:false}):null;
      if(active!==room){stream?.getTracks().forEach(t=>t.stop());return;}
      room.stream=preview.srcObject=stream;
      const track=stream?.getVideoTracks()[0];
      if(track)track.onended=()=>fail(room,Error('Camera disconnected.'));
      const servers=camera?await ice():[];if(active!==room)return;
      const ws=room.ws=new WebSocket(wsBase()+'/internal/ws/lobbies?desktop=1');
      ws.onopen=()=>{
        send(room,{lobby:station.id,token:auth});
        send(room,{type:'join_station',role:'host',capabilities:[...(camera?['video/produce']:[]),...(guided?['guidance/receive']:[]),...(receiveTasks?[languageTask]:[])],host_protocol:1});
      };
      ws.onclose=()=>fail(room,Error('Disconnected from the station.'));
      ws.onmessage=async({data})=>{
        if(active!==room)return;
        try{
          const m=JSON.parse(data);
          if(m.type==='studio_error'||m.type==='studio_retire')throw Error(m.detail || 'Hosting moved to another device.');
          if(m.type===languageTask)renderTasks(m);
          if(m.type==='studio_ready'){
            if(!camera){status.textContent='Hosting tasks.';return;}
            status.textContent='Camera shared with station viewers.';
            send(room,{type:'station_feed',available:true});
            if(!guided)return;
            room.timer=setInterval(()=>{
              const canScan=pilot.value && !room.task && room.floorFacing && performance.now()-room.orientationAt<2500;
              if(canScan && room.stream?.getVideoTracks()[0]?.getSettings().facingMode!=='user' && performance.now()-(room.sampleAt||0)>430 && ws.bufferedAmount<32000){
                const pixels=floorSample(preview);
                if(pixels){
                  room.sampleAt=performance.now();room.floorPilot=pilot.value;
                  room.floorRequest=++room.serial;
                  send(room,{type:'floor_view',action:'sample',peer:pilot.value,request:room.floorRequest,pixels});
                }
              }else if(!canScan && room.floorPilot){releaseFloor(room,'unlocalized');clearCue();}
              if(room.task && performance.now()-(room.heartbeat||0)>1200){
                room.heartbeat=performance.now();action(room,'heartbeat');
              }
              if(!pilot.value || ws.bufferedAmount>16000)return;
              const now=performance.now();
              for(const [id,time] of room.ticks)if(now-time>450)room.ticks.delete(id);
              room.ticks.set(++room.serial,now);
              send(room,{type:'table_update',peer:pilot.value,frame:{type:'guide_tick',tick:room.serial}});
            },160);
          }
          if(m.type==='floor_cue' && room.floorPilot===m.peer && room.floorRequest===m.request && performance.now()-room.sampleAt<650){
            room.floorCue=m.cue?{text:m.cue,until:room.sampleAt+650}:null;
            if(room.floorCue){cue.textContent=m.cue;clearTimeout(room.expiry);room.expiry=setTimeout(clearCue,Math.max(0,room.floorCue.until-performance.now()));}
          }
          if(m.type==='walking_error'){
            progress.textContent=m.detail;clearCue();
            if(m.request===room.acceptRequest){room.task=null;room.epoch=null;by('guide-localize').hidden=true;}
          }
          if(m.type==='walking_task' && m.capture)capture(room,m);
          if(m.type==='walking_task' && m.action==='verify' && m.id===room.inspect){
            progress.textContent=m.state==='succeeded'?'Destination marker verified.':'Destination marker did not match.';room.inspect=null;
          }
          if(m.type==='walking_task' && m.id===room.task){
            if(m.action==='accept')room.epoch=m.epoch;
            if(m.last_landmark)position.value=m.last_landmark;
            by('guide-localize').hidden=m.state!=='active';
            progress.textContent=[m.destination,m.state,m.reason,m.next_landmark && 'Next: '+m.next_landmark].filter(Boolean).join(' · ');
            if(m.state!=='active'){room.task=null;clearCue();}
            else if((m.action==='observe' || m.action==='heartbeat') && room.observation?.request===m.request){
              const remaining=450-(performance.now()-room.observation.issued);
              if(remaining>0){cue.textContent=guidance(m.axes,{pan_delta:0,tilt_delta:0});clearTimeout(room.expiry);room.expiry=setTimeout(clearCue,remaining);}
            }
          }
          if(m.type==='station_feed_offer'){
            room.pc?.close();
            const pc=room.pc=new RTCPeerConnection({iceServers:servers});room.feed=m.session;
            pc.addTrack(track,stream);await pc.setRemoteDescription({type:'offer',sdp:m.sdp});
            await pc.setLocalDescription(await pc.createAnswer());
            if(pc.iceGatheringState!=='complete')await new Promise(resolve=>{
              const timer=setTimeout(resolve,3000);
              pc.onicegatheringstatechange=()=>{if(pc.iceGatheringState==='complete'){clearTimeout(timer);resolve();}};
            });
            if(room.pc===pc)send(room,{type:'station_feed_answer',session:m.session,sdp:pc.localDescription.sdp});
          }
          if(m.type==='station_feed_stop' && m.session===room.feed){room.pc?.close();room.pc=null;forget(room);}
          if(m.type==='table_event' && !m.guest){
            const option=Array.from(pilot.options).find(o=>o.value===m.peer);
            if(m.event==='sync' && !option)pilot.add(new Option(m.name,m.peer));
            if(m.event==='leave' && option){if(option.selected)forget(room);option.remove();}
            if(m.event==='floor_pick' && room.floorPilot===m.peer && pilot.value===m.peer && !room.task){
              send(room,{type:'floor_view',action:'pick',input:m.input,peer:m.peer,pixels:m.pixels,u:m.u,v:m.v,map_id:m.map_id});
            }
            if(m.event==='joy' && pilot.value===m.peer){
              const issued=room.ticks.get(m.tick),age=performance.now()-issued;
              if(issued===undefined || age>=450 || m.tick<= (room.lastTick||0))return;
              room.lastTick=m.tick;room.ticks.delete(m.tick);
              const text=guidance(m.axes,m.camera);
              if(text==='Stand by' && room.floorCue?.until>performance.now())return;
              if(text!=='Stand by' && room.floorCue){releaseFloor(room);}
              if(cue.textContent!==text)cue.textContent=text;
              clearTimeout(room.expiry);room.expiry=setTimeout(clearCue,450-age);
            }
          }
        }catch(error){if(active===room && error.name!=='InvalidStateError')fail(room,error);}
      };
    }catch(error){fail(room,error);}
  }
  return {choose};
}
if(typeof window!=='undefined')window.installPhoneGuide=installPhoneGuide;
