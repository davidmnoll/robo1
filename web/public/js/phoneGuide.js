// A guide's input is a suggestion to the person holding the camera.
export function guidance(axes,camera){
  const direction=(v,positive,negative)=>v>.28?positive:v<-.28?negative:'';
  return [direction(axes[1],'Walk forward','Step back'),direction(axes[3],'Turn left','Turn right'),
    direction(camera.pan_delta,'Aim camera left','Aim camera right'),direction(camera.tilt_delta,'Tilt camera up','Tilt camera down')]
    .filter(Boolean).join(' · ') || 'Stand by';
}

export function installPhoneGuide({editing,token,wsBase,ice}){
  const by=id=>document.getElementById(id);
  const modal=by('phone-guide'), preview=by('guide-preview'), pilot=by('guide-pilot'), cue=by('guide-cue'), status=by('guide-status');
  let active=null;
  function clearCue(){if(cue.textContent!=='Stand by')cue.textContent='Stand by';}
  function stop(close=true){
    const room=active; active=null;
    if(room){
      clearInterval(room.timer);clearTimeout(room.expiry);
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
  pilot.onchange=()=>{if(active)forget(active);};
  modal.addEventListener('close',()=>{if(!modal.open)stop(false);});
  by('guide-end').onclick=()=>stop();
  window.addEventListener('pagehide',()=>stop());
  document.addEventListener('visibilitychange',()=>{if(document.hidden && active)stop();});
  by('start-phone-guide').onclick=async()=>{
    const station=editing(), auth=token();
    if(active || !station?.can_edit_settings || !auth)return;
    const room=active={ticks:new Map(), serial:0};modal.showModal();by('guide-end').textContent='Stop sharing';
    status.textContent='Opening rear camera…';
    try{
      if(!navigator.mediaDevices?.getUserMedia)throw Error('Open Robo1 over HTTPS to share your camera.');
      const stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:960},height:{ideal:540}},audio:false});
      if(active!==room){stream.getTracks().forEach(t=>t.stop());return;}
      room.stream=preview.srcObject=stream;
      const track=stream.getVideoTracks()[0];
      track.onended=()=>fail(room,Error('Camera disconnected.'));
      const servers=await ice();if(active!==room)return;
      const ws=room.ws=new WebSocket(wsBase()+'/internal/ws/lobbies?desktop=1');
      ws.onopen=()=>{
        send(room,{lobby:station.id,token:auth});
        send(room,{type:'register_studio',presentation:'guide',host_protocol:1});
      };
      ws.onclose=()=>fail(room,Error('Station disconnected. Camera stopped.'));
      ws.onmessage=async({data})=>{
        if(active!==room)return;
        try{
          const m=JSON.parse(data);
          if(m.type==='studio_error'||m.type==='studio_retire')throw Error(m.detail || 'Hosting moved to another device.');
          if(m.type==='studio_ready'){
            status.textContent='Camera shared with station viewers.';
            send(room,{type:'station_feed',available:true});
            room.timer=setInterval(()=>{
              if(!pilot.value || ws.bufferedAmount>16000)return;
              const now=performance.now();
              for(const [id,time] of room.ticks)if(now-time>450)room.ticks.delete(id);
              room.ticks.set(++room.serial,now);
              send(room,{type:'table_update',peer:pilot.value,frame:{type:'guide_tick',tick:room.serial}});
            },160);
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
            if(m.event==='joy' && pilot.value===m.peer){
              const issued=room.ticks.get(m.tick),age=performance.now()-issued;
              if(issued===undefined || age>=450 || m.tick<= (room.lastTick||0))return;
              room.lastTick=m.tick;room.ticks.delete(m.tick);
              const text=guidance(m.axes,m.camera);if(cue.textContent!==text)cue.textContent=text;
              clearTimeout(room.expiry);room.expiry=setTimeout(clearCue,450-age);
            }
          }
        }catch(error){if(active===room && error.name!=='InvalidStateError')fail(room,error);}
      };
    }catch(error){fail(room,error);}
  };
}
if(typeof window!=='undefined')window.installPhoneGuide=installPhoneGuide;
