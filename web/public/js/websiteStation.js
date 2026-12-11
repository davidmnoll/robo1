const by=id=>document.getElementById(id);
const ticket=new URL(location.href).searchParams.get('station_signin');

export function installWebsites({request,token}){
  const consent=by('station-signin'), frame=by('station-website-frame'),link=by('station-website-open');
  let opened='',done=false,checking=false;
  function clear(){if(opened){frame.removeAttribute('src');opened='';}frame.hidden=true;by('station-website').hidden=true;}
  function show(station,visit,ready){
    const config=station?.website;
    if(!config || !ready || !visit){clear();return;}
    const target=new URL(config.url.replaceAll('{car}',encodeURIComponent(visit)));
    if(!['http:','https:'].includes(target.protocol)){clear();return;}
    by('station-website').hidden=false;
    link.href=target.href;link.textContent='Open '+target.hostname;
    link.onclick=window.__TAURI_INTERNALS__?async event=>{
      event.preventDefault();
      try{await window.__TAURI_INTERNALS__.invoke('plugin:shell|open',{path:target.href});}
      catch{by('website-launch-status').textContent='Could not open the default browser.';}
    }:null;
    if(config.embed){
      if(opened!==target.href){frame.src=target.href;opened=target.href;}
      frame.hidden=false;
    }else{frame.removeAttribute('src');opened='';frame.hidden=true;}
  }
  async function signin(){
    if(!ticket || done || !token() || window.top!==window.self || consent.open || checking)return;
    checking=true;
    try{
      const response=await request('/station-sso/request',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticket})});
      const data=await response.json();
      if(!response.ok)throw Error(data.detail || 'Invalid sign-in request.');
      by('station-signin-origin').textContent=data.origin;
      consent.showModal();
    }catch(e){
      done=true;
      by('station-approve').hidden=true;
      by('station-decline').onclick=()=>consent.close();
      by('station-signin-status').textContent=e.message;
      consent.showModal();
    }finally{checking=false;}
  }
  for(const approve of [true,false])by(approve?'station-approve':'station-decline').onclick=async()=>{
    try{
      const response=await request('/station-sso/consent',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({approve,ticket})});
      const data=await response.json();
      if(!response.ok)throw Error(data.detail || 'Could not sign in.');
      done=true;location.replace(data.redirect);
    }catch(e){by('station-signin-status').textContent=e.message;}
  };
  return {show,clear,signin};
}
window.installWebsites=installWebsites;
