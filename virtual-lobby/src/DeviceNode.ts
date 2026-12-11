import {checkPermissions,startScan,stopScan,connect,type BleConnection} from '@mnlphlp/plugin-blec';
import {by} from './DesktopAccount';
import {invoke,isTauri} from './NativeRuntime';

export function setupDeviceNode(onStart:(name:string)=>void,onSample:(data:string)=>void,onStop:()=>void){
  const controls=by('device-controls'),toggle=by<HTMLButtonElement>('device-toggle');
  const devices=by<HTMLSelectElement>('ble-device'),chars=by<HTMLSelectElement>('ble-characteristic');
  const status=by('ros-status'),bleStatus=by('ble-status');
  let running=false,version=0,timer:number|undefined,connection:BleConnection|undefined;
  let subscription:{id:string;service:string}|undefined;
  controls.hidden=!isTauri() || import.meta.env.VITE_DEVICE_NODE_DISABLED==='1';
  async function stop(){
    version++;clearInterval(timer);timer=undefined;
    const wasRunning=running;
    running=false;by('device-bluetooth').hidden=true;
    if(wasRunning){
      await stopScan().catch(()=>{});
      await connection?.disconnect().catch(()=>{});
      connection=undefined;subscription=undefined;
      await invoke('device_stop');
      toggle.textContent='Start device node';onStop();
    }
  }
  toggle.onclick=async()=>{
    toggle.disabled=true;
    try{
      if(running){await stop();return;}
      const topic=by<HTMLInputElement>('device-topic').value.trim();
      await invoke('device_start',{domain:Number(by<HTMLInputElement>('ros-domain').value),topic});
      running=true;const current=++version;
      onStart(topic);by('device-bluetooth').hidden=false;
      status.textContent='Listening on '+topic;toggle.textContent='Stop device node';
      let pending=false;
      timer=window.setInterval(async()=>{
        if(pending)return;pending=true;
        try{const value=await invoke<string|null>('device_sample');if(current===version && value!==null)onSample(value);}
        catch(e){status.textContent=String(e);}finally{pending=false;}
      },250);
    }catch(e){status.textContent=String(e);}finally{toggle.disabled=false;}
  };
  by('ble-scan').onclick=async()=>{
    const current=version;
    try{
      await invoke('enable_ble');
      if(!await checkPermissions(true))throw Error('Bluetooth permission is required to scan.');
      bleStatus.textContent='Scanning…';
      await startScan(rows=>{
        if(current!==version)return;
        const previous=devices.value;
        devices.replaceChildren(...rows.map(d=>new Option(d.name||d.address,d.address)));
        if(Array.from(devices.options).some(o=>o.value===previous))devices.value=previous;
        bleStatus.textContent=rows.length+' devices';
      },5000);
    }catch(e){bleStatus.textContent=String(e);}
  };
  by('ble-connect').onclick=async()=>{
    const current=version;
    try{
      if(!devices.value)throw Error('Select a device first.');
      await stopScan();await connection?.disconnect();subscription=undefined;chars.replaceChildren();
      const next=await connect(devices.value,()=>{if(connection===next){connection=undefined;subscription=undefined;chars.replaceChildren();bleStatus.textContent='Disconnected';}});
      if(current!==version){await next.disconnect();return;}
      connection=next;
      for(const service of await next.listServices())for(const c of service.characteristics){
        if(c.properties & 0x30)chars.add(new Option(c.uuid,JSON.stringify([service.uuid,c.uuid])));
      }
      bleStatus.textContent=chars.length?'Choose a notification characteristic.':'No notification characteristics.';
    }catch(e){bleStatus.textContent=String(e);}
  };
  by('ble-listen').onclick=async()=>{
    const current=version;
    try{
      if(!connection||!chars.value)throw Error('Select a notification characteristic.');
      if(subscription)await connection.unsubscribe(subscription.id,subscription.service);
      const [service,id]=JSON.parse(chars.value);
      await connection.subscribe(id,service,bytes=>{
        if(current===version && running)void invoke('device_publish',{data:JSON.stringify({characteristic:id,bytes})}).catch(e=>bleStatus.textContent=String(e));
      });
      subscription={id,service};bleStatus.textContent='Publishing notifications to ROS';
    }catch(e){bleStatus.textContent=String(e);}
  };
  return {stop,active:()=>running};
}
