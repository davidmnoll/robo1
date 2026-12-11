import {setupDeviceNode} from './DeviceNode';
import {invoke,isTauri} from './NativeRuntime';
import {by} from './DesktopAccount';
export function setupRos(changed:()=>void) {
  const url=by<HTMLInputElement>('ros-url'),topic=by<HTMLSelectElement>('ros-topic'),sample=by('ros-sample'),status=by('ros-status');
  let socket:WebSocket|null=null, subscribed='',generation=0,localPort:number|undefined;
  const share=by<HTMLInputElement>('ros-share');
  const subscribe=()=>{
    if(socket?.readyState!==WebSocket.OPEN)return;
    if(subscribed)socket.send(JSON.stringify({op:'unsubscribe',topic:subscribed}));
    subscribed=topic.value;sample.textContent='';changed();
    if(subscribed)socket.send(JSON.stringify({op:'subscribe',topic:subscribed,type:topic.selectedOptions[0].dataset.type,throttle_rate:250,queue_length:1}));
  };
  const refresh=()=>{if(socket?.readyState===WebSocket.OPEN)socket.send(JSON.stringify({op:'call_service',service:'/rosapi/topics',id:'studio-topics'}));};
  function disconnect(){
    generation++;socket?.close();socket=null;subscribed='';topic.replaceChildren();sample.textContent='';status.textContent='Disconnected';changed();
  }
  async function connect(address:string,retries=0){
    await device.stop();disconnect();const version=generation;
    if(!/^wss?:\/\//i.test(address))throw Error('Enter a ws:// or wss:// rosbridge address.');
    for(let attempt=0;attempt<=retries && generation===version;attempt++){
      const ws=new WebSocket(address);socket=ws;
      const ok=await new Promise<boolean>(resolve=>{
        const timer=setTimeout(()=>{ws.close();resolve(false);},5000);
        ws.onopen=()=>{clearTimeout(timer);resolve(true);};ws.onclose=()=>{clearTimeout(timer);resolve(false);};
      });
      if(generation!==version)return;
      if(!ok){if(attempt<retries){await new Promise(r=>setTimeout(r,700));continue;}throw Error('Could not reach rosbridge at '+address);}
      ws.onmessage=e=>{
        if(socket!==ws)return;
        let msg;try{msg=JSON.parse(e.data);}catch{return;}
        if(msg.id==='studio-topics' && Array.isArray(msg.values?.topics)){
          const previous=topic.value;
          topic.replaceChildren(...msg.values.topics.map((name:string,i:number)=>{const o=new Option(name,name);o.dataset.type=msg.values.types[i];return o;}));
          if([...Array.from(topic.options)].some(o=>o.value===previous))topic.value=previous;
          subscribe();
        }else if(msg.op==='publish' && msg.topic===subscribed){
          sample.textContent=JSON.stringify(msg.msg,null,2).slice(0,6000);changed();
        }
      };
      ws.onclose=()=>{if(socket===ws)disconnect();};status.textContent='Connected to '+address;refresh();return;
    }
  }
  const device=setupDeviceNode(name=>{
    disconnect();subscribed=name;topic.replaceChildren(new Option(name,name));topic.disabled=true;
  },value=>{sample.textContent=value;changed();},()=>{
    topic.disabled=false;disconnect();
  });
  topic.onchange=subscribe;share.onchange=changed;by('ros-refresh').onclick=refresh;
  by('ros-connect').onclick=()=>connect(url.value.trim()).catch(e=>status.textContent=String(e));
  const start=by<HTMLButtonElement>('ros-local'),stop=by<HTMLButtonElement>('ros-stop');
  start.hidden=true;
  if(isTauri())void invoke<boolean>('mobile_host').then(mobile=>{start.hidden=mobile;});
  start.onclick=async()=>{
    start.disabled=true;status.textContent='Preparing native ROS 2. The first launch downloads packages…';
    try{localPort=await invoke<number>('start_ros',{domain:Number(by<HTMLInputElement>('ros-domain').value)});
      stop.hidden=false;url.value='ws://127.0.0.1:'+localPort;await connect(url.value,45);
    }catch(e){status.textContent=String(e);}finally{start.disabled=false;}
  };
  stop.onclick=async()=>{try{await invoke('stop_ros');stop.hidden=true;disconnect();}catch(e){status.textContent=String(e);}};
  return {disconnect(){void device.stop();disconnect();},async dispose(){await device.stop();disconnect();if(localPort)await invoke('stop_ros').catch(console.warn);},frame:()=>({type:'snapshot',revision:0,nodes:[
    {id:'topic',kind:'heading',group:'header',text:share.checked && subscribed ? subscribed:'No topic shared'},
    {id:'sample',kind:'text',group:'scores',text:share.checked?sample.textContent:''}
  ]})};
}
