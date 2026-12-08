export function installDesktopHost({editing,token}){
  if(!window.stationDesktop)return {update(){},logout(){}};
  const by=id=>document.getElementById(id),panel=by('desktop-host'),toggle=by('host-toggle'),activity=by('host-activity'),status=by('host-status');
  const env=by('desktop-environment');
  env.hidden=!window.stationDesktop.developer;env.value=window.stationEnvironment;
  env.onchange=()=>{localStorage.setItem('studio-environment',env.value);location.reload();};
  let running=null,frame=null,starting=false;
  function update(){
    const station=editing();
    panel.hidden=!station?.can_edit_settings || station.game_style!=='remote';
    const here=!!running && station?.id===running.id;
    activity.hidden=!!running;toggle.disabled=starting || (!!running && !here);
    toggle.textContent=here?'Stop hosting':'Start hosting';
    if(frame)frame.hidden=!here;
    env.disabled=!!running;
    if(running)status.textContent=here?'Hosting on this computer':'Hosting '+running.name;
  }
  function stop(){
    const old=frame;frame=null;running=null;starting=false;
    old?.contentWindow?.stopStationHost?.();old?.remove();
    status.textContent='';update();
  }
  toggle.onclick=async()=>{
    if(running){stop();return;}
    const station=editing(),session=token();
    if(!session || !station?.can_edit_settings || station.game_style!=='remote')return;
    starting=true;running=station;update();status.textContent='Connecting…';
    const child=document.createElement('iframe');frame=child;child.title='Station host controls';
    child.allow='camera; microphone; display-capture; gamepad';child.src='./host/index.html';
    const ready=new Promise((resolve,reject)=>{child.onload=resolve;child.onerror=()=>reject(Error('Host controls could not load.'));});
    panel.append(child);
    try{
      await ready;if(child!==frame)return;
      await child.contentWindow.startStationHost(session,station.id,activity.value);
      if(child===frame){starting=false;update();}
    }catch(e){if(child===frame){stop();status.textContent=e.message||String(e);}}
  };
  window.addEventListener('station-host-disconnected',()=>{if(running&&!starting){stop();status.textContent='Host disconnected.';}});
  return {update,logout:stop};
}
window.installDesktopHost=installDesktopHost;
