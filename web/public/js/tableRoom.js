import {taskFeed,languageTask} from './languageTasks.js';
import {renderAuthoredMap} from './floorView.js';
import {waypointClient} from './waypoints.js';
import {guideControls} from './guideControls.js';
import {sharedScreen} from './sharedScreen.js';
window.renderRobo1Map=renderAuthoredMap;
// Game rules run on the desktop. The web client understands only keyed text and buttons.
const groups = ['header','players','dice','actions','scores'];
class Board {
  constructor(root, send) {
    this.root=root; this.send=send; this.nodes=new Map(); this.revision=-1;
    this.groups=new Map(groups.map(key=>{
      const el=document.createElement('div'); el.className='board-'+key; root.append(el);return [key,el];
    }));
    root.onclick=event=>{
      const button=event.target.closest('button[data-id]');
      if(button && !button.disabled) send({type:'action',id:button.dataset.id,revision:this.revision});
    };
  }
  spatial(msg){
    if(typeof msg.map_id!=='string')return;
    if(msg.type==='navigation/map')this.map=msg;
    else if(msg.type==='ui/minimap')this.minimap=msg;
    else this.waypoint=msg;
    if(!this.map || this.minimap?.map_id!==this.map.map_id || this.minimap.requested!==true){
      if(this.canvas)this.canvas.hidden=true;return;
    }
    if(!this.canvas){
      this.canvas=document.createElement('canvas');this.canvas.width=180;this.canvas.height=125;
      this.canvas.setAttribute('aria-label','Station minimap');this.root.append(this.canvas);
      this.canvas.onclick=event=>{
        if(this.waypoint?.map_id!==this.map?.map_id || !this.waypoint.inputs?.includes('map'))return;
        const point=this.canvas.mapPoint?.(event);
        if(point)this.send({type:'waypoint',input:'map',map_id:this.map.map_id,point});
      };
    }
    this.canvas.title=this.waypoint?.map_id===this.map.map_id && this.waypoint.inputs?.includes('map')?'Click to place a waypoint':'';
    this.canvas.hidden=!renderAuthoredMap(this.canvas,this.map,this.minimap,null);
  }
  frame(msg) {
    const full=msg.type==='snapshot';
    if(!full && this.revision!==msg.base) {this.send({type:'sync'});return;}
    if(!Array.isArray(msg.nodes) || msg.nodes.length>128) return;
    if(full) {for(const el of this.groups.values())el.replaceChildren();this.nodes.clear();}
    for(const key of msg.remove||[]){this.nodes.get(key)?.remove();this.nodes.delete(key);}
    for(const node of msg.nodes){
      const parent=this.groups.get(node.group);
      const tag={heading:'h2',text:'p',button:'button'}[node.kind];
      if(!parent || !['h2','p','button'].includes(tag) || typeof node.id!=='string') continue;
      let el=this.nodes.get(node.id);
      if(!el || el.localName!==tag){el?.remove();el=document.createElement(tag);this.nodes.set(node.id,el);parent.append(el);}
      el.textContent=String(node.text);
      if(tag==='button'){
        el.type='button';el.dataset.id=node.id;el.disabled=!!node.disabled;
        if(typeof node.pressed==='boolean'){el.setAttribute('aria-pressed',String(node.pressed));el.setAttribute('aria-label','Hold die '+(Number(node.id.split('-')[1])+1)+', '+node.text);}
        else el.removeAttribute('aria-pressed');
      }
    }
    if(Array.isArray(msg.order))for(const key of msg.order){const el=this.nodes.get(key);if(el)el.parentElement.append(el);}
    this.revision=msg.revision;
  }
}

export function installTableRoom({api, token, editing, copy, ice, device, watchGuide}) {
  const by=id=>document.getElementById(id);
  const modal=by('table-room'), joinForm=by('table-join'), status=by('table-status');
  let active=null, invitation=null, generation=0;
  const endpoint=path=>api()+path;
  async function request(path,options={},credential=token()){
    const r=await fetch(endpoint(path),{...options,headers:{'Content-Type':'application/json',...(credential?{Authorization:'Bearer '+credential}:{}),...options.headers}});
    const data=await r.json();if(!r.ok){const error=Error(typeof data.detail==='string'?data.detail:'Request failed');error.status=r.status;throw error;}return data;
  }
  function send(data){if(active?.dc.readyState==='open') active.dc.send(JSON.stringify(data));}
  function stop(){
    generation++;
    if(active){active.guide?.close();watchGuide(null);const {pc,mic,dc}=active; active=null;dc.close();pc.close();mic?.stop();}
    by('table-audio').srcObject=null;by('table-board').replaceChildren();by('table-chat-log').replaceChildren();
    by('table-mic').setAttribute('aria-pressed','false');by('table-mic').textContent='Mic off';
  }
  function openModal(){if(!modal.open)modal.showModal();}
  modal.addEventListener('close',()=>{if(!modal.open && !active?.background)stop();});
  by('table-exit').onclick=()=>{modal.close();if(invitation){const url=new URL(location.href);url.searchParams.delete('invite');history.replaceState(null,'',url);invitation=null;}};
  by('table-fullscreen').onclick=()=>{(document.fullscreenElement?document.exitFullscreen():modal.requestFullscreen()).catch(()=>{});};
  by('table-mic').onclick=async()=>{
    const room=active;if(!room)return;
    try{
      if(!room.mic){const stream=await navigator.mediaDevices.getUserMedia({audio:true});const track=stream.getAudioTracks()[0];
        if(active!==room){track.stop();return;} room.mic=track;await room.sender.replaceTrack(track);}
      else room.mic.enabled=!room.mic.enabled;
      by('table-mic').textContent=room.mic.enabled?'Mic on':'Mic off';by('table-mic').setAttribute('aria-pressed',String(room.mic.enabled));
      await by('table-audio').play().catch(()=>{});
    }catch(error){room.mic?.stop();room.mic=null;status.textContent='Microphone unavailable: '+error.message;}
  };
  by('table-chat-form').onsubmit=e=>{e.preventDefault();const input=by('table-chat-input');if(input.value.trim()&&active?.dc.readyState==='open'){send({type:'chat',text:input.value});input.value='';}};
  async function connect(room,credential,background=false){
    stop();const gen=generation;by('table-car').hidden=!!invitation;if(!background)openModal();joinForm.hidden=true;by('table-play').hidden=false;
    by('table-title').textContent=room.name;status.textContent='Connecting…';
    const iceServers=room.iceServers ?? await ice();
    if(gen!==generation)return;
    const pc=new RTCPeerConnection({iceServers}), dc=pc.createDataChannel('table',{ordered:true});
    const sender=pc.addTransceiver('audio',{direction:'sendrecv'}).sender;
    active={pc,dc,sender,mic:null,id:room.id,background};
    const surface=by('table-board');
    let board=null, screen=null;
    const taskPanel=by('rider-task-panel');
    taskPanel.hidden=true;
    const renderTasks=taskFeed(by('rider-task-feed'),send);
    function present(view,capabilities){
      if(active.guide){active.guide.close();active.guide=null;watchGuide(null);}
      surface.replaceChildren();board=null;screen=null;surface.hidden=false;
      if(view==='guide' && !invitation){active.guide=guideControls(surface,send,by('station-feed'),waypointClient(api(),credential,room.id),capabilities?.includes('guidance/receive') ?? true);watchGuide(room.id);status.textContent='';}
      else if(view==='board')board=new Board(surface,send);
      else if(view==='screen')screen=sharedScreen(surface,send);
      else surface.hidden=true;
    }
    present(null);
    pc.ontrack=e=>{by('table-audio').srcObject=new MediaStream([e.track]);by('table-audio').play().catch(()=>{});};
    dc.onopen=()=>{status.textContent=room.style==='dom'?'Waiting for the desktop host…':'';send({type:'sync'});};
    dc.onmessage=e=>{if(gen!==generation)return;const msg=JSON.parse(e.data);
      if(msg.type==='navigation/map'||msg.type==='ui/minimap'||msg.type==='navigation/waypoint')board?.spatial(msg);
      if(msg.type==='floor_view'||msg.type==='floor_unavailable')active.guide?.floor?.(msg);
      if(msg.type==='guide_tick')active.guide?.tick?.(msg);
      if(msg.type===languageTask)renderTasks(msg);
      if(msg.type==='presentation'){
        present(msg.view,msg.capabilities);
        taskPanel.hidden=!msg.capabilities?.includes(languageTask);
        if(!taskPanel.hidden){
          if(msg.view==='tasks')taskPanel.open=true;
          send({type:languageTask,action:'sync'});
        }
      }
      if(msg.type==='snapshot'||msg.type==='patch'){if(!board)present('board');board.frame(msg);status.textContent='';}
      if(screen && ['waiting','screen_frame','screen_access'].includes(msg.type)){screen(msg);if(msg.type==='screen_access')status.textContent=msg.sharing?(msg.allowed?'You can control this screen':'Viewing shared screen'):'Waiting for a shared screen…';}
      if(msg.type==='waiting'){taskPanel.hidden=true;present(null);status.textContent='Waiting for the desktop host…';for(const b of by('table-board').querySelectorAll('button'))b.disabled=true;}
      if(msg.type==='chat'){const line=document.createElement('p');line.textContent=msg.message.user_name+' · '+msg.message.content;const log=by('table-chat-log');log.append(line);if(log.childElementCount>100)log.firstChild.remove();log.scrollTop=log.scrollHeight;}
    };
    dc.onclose=()=>{if(gen===generation){taskPanel.hidden=true;if(active?.guide)present(null);screen?.({type:'waiting'});status.textContent='Disconnected. Rejoin to continue.';}};
    by('table-rejoin').onclick=()=>connect(room,credential);
    try{
      await pc.setLocalDescription(await pc.createOffer());
      if(pc.iceGatheringState!=='complete') await new Promise(resolve=>{const timer=setTimeout(resolve,2500);
        pc.addEventListener('icegatheringstatechange',()=>{if(pc.iceGatheringState==='complete'){clearTimeout(timer);resolve();}});});
      if(gen!==generation)return;
      let taskSession=sessionStorage.getItem('station-task-session');
      if(!taskSession){taskSession=crypto.randomUUID();sessionStorage.setItem('station-task-session',taskSession);}
      const answer=await request('/lobbies/'+room.id+'/table/offer',{method:'POST',body:JSON.stringify({sdp:pc.localDescription.sdp,device_id:device?.(),task_session:taskSession})},credential);
      if(gen===generation)await pc.setRemoteDescription(answer);
    }catch(e){if(gen===generation){stop();status.textContent=e.message;
        if(invitation && (e.status===401 || e.status===403)){sessionStorage.removeItem('table-invite:'+invitation);joinForm.hidden=false;by('table-play').hidden=true;}
      }}
  }
  function play(lobby,background=false){
    if(active?.id===lobby.id && active.dc.readyState==='open'){if(!background)openModal();return;}
    if(background && modal.open)modal.close();
    connect({id:lobby.id,name:lobby.name,style:lobby.game_style},token(),background);
  }

  function accessFields(data){
    by('guest-access-mode').value=data.mode;by('guest-access-password').value='';
    by('guest-password-label').hidden=data.mode!=='password';by('guest-invite-copy').hidden=!data.code;
    by('guest-invite-copy').onclick=()=>{const url=new URL(window.stationDesktop?.webUrls?.[window.stationEnvironment] || location.href);url.hash='';url.search='';url.searchParams.set('invite',data.code);copy(url.href,'Invitation copied');};
  }
  async function settings(lobby){
    const id=lobby?.id; by('guest-access-form').hidden=true;
    if(!id)return;
    const data=await request('/lobbies/'+id+'/guest-access');
    if(editing()?.id!==id)return;
    accessFields(data);by('guest-access-msg').textContent='';by('guest-access-form').hidden=false;
  }
  by('guest-access-mode').onchange=()=>{by('guest-password-label').hidden=by('guest-access-mode').value!=='password';};
  by('guest-access-form').onsubmit=async e=>{e.preventDefault();const id=editing()?.id;if(!id)return;
    try{const data=await request('/lobbies/'+id+'/guest-access',{method:'PUT',body:JSON.stringify({mode:by('guest-access-mode').value,password:by('guest-access-password').value})});
      if(editing()?.id===id){accessFields(data);by('guest-access-msg').textContent='Saved';}}
    catch(err){by('guest-access-msg').textContent=err.message;}
  };
  const code=new URL(location.href).searchParams.get('invite');
  if(code){
    invitation=code;openModal();by('table-play').hidden=true;joinForm.hidden=true;status.textContent='Opening invitation…';
    request('/invites/'+encodeURIComponent(code),{},'').then(info=>{
      by('table-title').textContent=info.name;by('table-guest-password-label').hidden=!info.password_required;
      joinForm.hidden=false;status.textContent='';by('table-guest-name').focus();
    }).catch(err=>{status.textContent=err.message;});
    joinForm.onsubmit=async e=>{
      e.preventDefault();try{
        const key='table-invite:'+code;
        let room;try{room=JSON.parse(sessionStorage.getItem(key));}catch{}
        const name=by('table-guest-name').value.trim();
        if(!room||room.displayName!==name||room.until<Date.now()){
          room=await request('/invites/'+encodeURIComponent(code)+'/join',{method:'POST',body:JSON.stringify({name,password:by('table-guest-password').value})},'');
          sessionStorage.setItem(key,JSON.stringify({...room,displayName:name,until:Date.now()+3.9*3600000}));
        }
        by('table-guest-password').value='';await connect(room,room.token);
      }catch(err){status.textContent=err.message;}
    };
  }
  return {play,settings,leave(){if(!invitation){stop();if(modal.open)modal.close();}}};
}
window.installTableRoom=installTableRoom;
