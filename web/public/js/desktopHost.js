export function installDesktopHost({editing,token}){
  if(!window.stationDesktop)return {update(){},logout(){}};
  const by=id=>document.getElementById(id),panel=by('desktop-host'),toggle=by('host-toggle'),activity=by('host-activity'),status=by('host-status');
  const native=window.__TAURI_INTERNALS__,windows=new Map();
  const mobile=native?native.invoke("mobile_host").catch(()=>false):Promise.resolve(false);
  const env=by('desktop-environment');
  env.hidden=!window.stationDesktop.developer;env.value=window.stationEnvironment;
  env.onchange=()=>{localStorage.setItem('studio-environment',env.value);location.reload();};
  // The browser preview also opens separate windows. Only the window we created can claim its session.
  window.takeStationHost=child=>{
    for(const item of windows.values())if(item.child===child)return item.session;
  };
  let revision=0;
  async function update(){
    const version=++revision,station=editing();
    panel.hidden=!station?.can_edit_settings || station.game_style!=='remote';
    for(const [id,item] of windows)if(item.child.closed)windows.delete(id);
    if(await mobile){
      activity.value='ros';activity.hidden=true;
      toggle.textContent='Start hosting';
      return;
    }
    const ids=native?await native.invoke('host_stations'):[...windows.keys()];
    if(version!==revision)return;
    const open=ids.includes(station?.id);
    env.disabled=ids.length>0;activity.hidden=open;
    toggle.textContent=open?'Show host window':'Start hosting';
  }
  toggle.onclick=async()=>{
    const station=editing(),sessionToken=token();
    if(!sessionToken || !station?.can_edit_settings || station.game_style!=='remote')return;
    toggle.disabled=true;status.textContent='';
    try{
      const session={token:sessionToken,station:station.id,activity:activity.value};
      if(await mobile){
        sessionStorage.setItem('mobile-host-session',JSON.stringify({...session,activity:'ros',environment:window.stationEnvironment}));
        location.assign('./host/index.html');
        return;
      }
      if(native)await native.invoke('open_host',{...session,name:station.name});
      else{
        const existing=windows.get(station.id)?.child;
        if(existing && !existing.closed)existing.focus();
        else{
          const child=window.open('./host/index.html','station-'+station.id,'popup,width=1120,height=760');
          if(!child)throw Error('Allow pop-up windows to open the station host.');
          windows.set(station.id,{child,session});
        }
      }
      await update();
    }catch(e){status.textContent=String(e);}finally{toggle.disabled=false;}
  };
  function logout(){
    if(native)void mobile.then(isMobile=>{if(!isMobile)native.invoke('close_hosts').catch(console.warn);});
    for(const {child} of windows.values())child.close();
    windows.clear();
  }
  window.addEventListener('focus',update);
  if(!native)window.addEventListener('pagehide',logout);
  return {update,logout};
}
window.installDesktopHost=installDesktopHost;
