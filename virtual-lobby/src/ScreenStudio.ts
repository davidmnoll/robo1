import {invoke} from '@tauri-apps/api/core';
import type RFB from '@novnc/novnc';
import {by} from './DesktopAccount';
type Payload=Record<string,unknown>;
export function setupScreen(send:(peer:string,frame:Payload)=>void){
  const status=by('screen-status'),preview=by<HTMLVideoElement>('screen-preview'),target=by('vnc-preview');
  const peers=new Map<string,{name:string;allowed:boolean}>();
  const canvas=document.createElement('canvas'),context=canvas.getContext('2d')!;
  let stream:MediaStream|undefined,rfb:RFB|undefined,ready=false,version=0;
  function access(peer:string){send(peer,{type:'screen_access',allowed:!!rfb && ready && !!peers.get(peer)?.allowed,sharing:ready});}
  function roster(){
    by('screen-peers').replaceChildren(...Array.from(peers,([id,p])=>{
      const row=document.createElement('label'), box=document.createElement('input');box.type='checkbox';box.checked=p.allowed;box.disabled=!rfb || !ready;
      box.onchange=()=>{p.allowed=box.checked;access(id);};row.append(box,document.createTextNode(' Allow control · '+p.name+' ('+id.slice(-5)+')'));return row;
    }));
  }
  function stop(){
    version++;ready=false;
    const old=rfb;rfb=undefined;old?.disconnect();stream?.getTracks().forEach(t=>t.stop());stream=undefined;
    preview.srcObject=null;target.hidden=true;target.replaceChildren();by('stop-screen').hidden=true;
    for(const [id,p] of peers){p.allowed=false;access(id);}roster();status.textContent='Sharing stopped';
  }
  function started(){ready=true;by('stop-screen').hidden=false;status.textContent='Sharing';for(const id of peers.keys())access(id);roster();}
  by('pick-screen').onclick=async()=>{
    stop();const v=version;
    try{
      if(!navigator.mediaDevices?.getDisplayMedia)throw Error('The system picker is unavailable in this webview. Connect a VNC source to share.');
      const media=await navigator.mediaDevices.getDisplayMedia({video:true,audio:false});
      if(v!==version){media.getTracks().forEach(t=>t.stop());return;}
      stream=media;preview.srcObject=media;media.getVideoTracks()[0].onended=()=>{if(v===version)stop();};started();
    }catch(e){if(v===version)status.textContent=String(e);}
  };
  by('start-vnc').onclick=async()=>{
    stop();const v=version;
    try{
      const source=new URL(by<HTMLInputElement>('vnc-url').value);
      let address=source.href;
      if(source.protocol==='vnc:' && ['127.0.0.1','localhost'].includes(source.hostname))
        address=await invoke<string>('local_vnc',{port:Number(source.port||5900)});
      else if(!['wss:','ws:'].includes(source.protocol))throw Error('Use a local vnc:// address or a ws:// or wss:// VNC endpoint.');
      if(v!==version)return;
      const password=by<HTMLInputElement>('vnc-password'), credentials={username:by<HTMLInputElement>('vnc-user').value,password:password.value};password.value='';
      target.hidden=false;status.textContent='Connecting to VNC…';by('stop-screen').hidden=false;
      const {default:VncClient}=await import("@novnc/novnc");
      if(v!==version)return;
      const client=new VncClient(target,address,{credentials,shared:true,wsProtocols:["binary"]});rfb=client;client.scaleViewport=true;
      client.addEventListener('connect',()=>{if(rfb===client)started();});
      client.addEventListener('disconnect',()=>{if(rfb===client){stop();status.textContent='VNC disconnected. Check the address and credentials.';}});
      client.addEventListener('credentialsrequired',()=>{if(rfb===client){stop();status.textContent='Enter the VNC credentials and reconnect.';}});
    }catch(e){if(v===version){stop();status.textContent=String(e);}}
  };
  by('stop-screen').onclick=stop;
  setInterval(()=>{
    if(!ready || !peers.size)return;
    const source=rfb?target.querySelector('canvas'):preview;
    if(!source)return;
    const w=source instanceof HTMLVideoElement?source.videoWidth:source.width,h=source instanceof HTMLVideoElement?source.videoHeight:source.height;
    if(!w||!h)return;
    const ratio=Math.min(1,1152/w,800/h);canvas.width=Math.max(1,Math.round(w*ratio));canvas.height=Math.max(1,Math.round(h*ratio));
    context.drawImage(source,0,0,canvas.width,canvas.height);
    let data=canvas.toDataURL('image/jpeg',0.57);
    if(data.length>56500){canvas.width=Math.max(1,canvas.width>>1);canvas.height=Math.max(1,canvas.height>>1);context.drawImage(source,0,0,canvas.width,canvas.height);data=canvas.toDataURL('image/jpeg',0.4);}
    if(data.length<=56500)for(const id of peers.keys())send(id,{type:'screen_frame',data});
  },250);
  return {stop,clear(){peers.clear();stop();},event(msg:Payload){
    const id=String(msg.peer);
    if(msg.event==='sync'){if(!peers.has(id))peers.set(id,{name:String(msg.name),allowed:false});access(id);roster();return;}
    if(msg.event==='leave'){peers.delete(id);roster();return;}
    if(msg.event!=='screen_input'|| !ready || !rfb || !peers.get(id)?.allowed)return;
    const input=msg.input as Payload|undefined;if(!input)return;
    if(input.kind==='key' && Number.isInteger(input.sym) && Number(input.sym)>0 && Number(input.sym)<=0x110ffff){
      rfb.sendKey(Number(input.sym));return;
    }
    const surface=target.querySelector('canvas');if(!surface || input.kind!=='click')return;
    const x=Number(input.x), y=Number(input.y),mask=Number(input.mask);
    if(!Number.isFinite(x)||!Number.isFinite(y)||x<0||x>1||y<0||y>1||![1,4,8,16].includes(mask))return;
    const rect=surface.getBoundingClientRect();
    // noVNC 1.7 converts viewport coordinates to framebuffer coordinates.
    rfb._sendMouse(x*Math.max(0,rect.width-1),y*Math.max(0,rect.height-1),mask);
    rfb._sendMouse(x*Math.max(0,rect.width-1),y*Math.max(0,rect.height-1),0);
  }};
}
