// Used by the phone host and rider controls. All map and task access is checked by the API.
export function waypointClient(base, token, station){
  async function request(path,method='GET',data,headers={}){
    const response=await fetch(base+'/stations/'+station+'/navigation/'+path,{method,
      headers:{Authorization:'Bearer '+token,'Content-Type':'application/json',...headers},body:data?JSON.stringify(data):undefined});
    const value=await response.json();
    if(!response.ok)throw Error(typeof value.detail==='string'?value.detail:'Invalid navigation request.');
    return value;
  }
  return {async marker(landmark){
    const r=await fetch(base+'/stations/'+station+'/navigation/marker?landmark='+encodeURIComponent(landmark),{headers:{Authorization:'Bearer '+token}});
    if(!r.ok)throw Error('Could not load marker');return r.blob();
  },map:()=>request('map'),publish:map=>request('map','PUT',map),stitch:segment=>request('map/segments','POST',segment),list:()=>request('tasks'),
    submit:(destination,revision,{requestId=crypto.randomUUID(),onBlocked='pause',onDisconnect='pause'}={})=>
      request('tasks','POST',{destination,map_revision:revision,on_blocked:onBlocked,on_disconnect:onDisconnect},{'Idempotency-Key':requestId}),
    status:id=>request('tasks/'+id),cancel:id=>request('tasks/'+id+'/cancel','POST')};
}

export function destinationPicker(root,client){
  const details=document.createElement('details'),summary=document.createElement('summary');
  summary.textContent='Walking destination';
  const destinations=document.createElement('select'),start=document.createElement('button'),cancel=document.createElement('button'),status=document.createElement('p');
  destinations.setAttribute('aria-label','Destination');start.textContent='Request walk';cancel.textContent='Cancel task';cancel.hidden=true;
  const marker=document.createElement('button');marker.textContent='Download landmark marker';
  marker.onclick=async()=>{if(!map)return;try{
    const url=URL.createObjectURL(await client.marker(destinations.value)),a=document.createElement('a');
    a.href=url;a.download=destinations.value+'.png';a.click();setTimeout(()=>URL.revokeObjectURL(url),30000);
  }catch(e){status.textContent=e.message;}};
  details.append(summary,destinations,start,cancel,marker,status);root.append(details);
  let map,task,timer,closed=false,busy=false;
  start.disabled=true;
  function show(t){
    status.textContent=[t.destination,t.state,t.reason,t.next_landmark && 'Next: '+t.next_landmark].filter(Boolean).join(' · ');
    cancel.hidden=['cancelled','succeeded','error'].includes(t.state);
    start.textContent=cancel.hidden?'Request walk':'Replace waypoint';
  }
  async function poll(current){
    if(task!==current || closed || busy)return;
    try{
      const latest=await client.status(current.id);
      if(task!==current || closed || busy)return;
      show(latest);
    }catch(e){if(task!==current || closed || busy)return;status.textContent=e.message;}
    if(!cancel.hidden)timer=setTimeout(()=>poll(current),2000);
  }
  details.ontoggle=async()=>{
    if(!details.open)return;
    try{map=await client.map();destinations.replaceChildren(...Object.keys(map.points).map(n=>new Option(n,n)));
      start.disabled=busy;if(!task)status.textContent='';}
    catch(e){map=null;start.disabled=true;status.textContent=e.message;}
  };
  async function change(operation){
    if(busy || closed)return;
    busy=true;start.disabled=cancel.disabled=true;clearTimeout(timer);
    // Invalidate reads started before this change, even when the request fails.
    if(task)task={...task};
    try{
      const next=await operation();
      if(closed)return;
      task=next;show(task);
    }catch(e){if(!closed)status.textContent=e.message;}
    finally{
      busy=false;start.disabled=!map;cancel.disabled=false;
      if(!closed && task && !cancel.hidden)timer=setTimeout(()=>poll(task),2000);
    }
  }
  start.onclick=()=>map && change(()=>client.submit(destinations.value,map.revision));
  cancel.onclick=()=>task && change(()=>client.cancel(task.id));
  return ()=>{closed=true;clearTimeout(timer);};
}
