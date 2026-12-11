const el=id=>document.getElementById(id);
const deviceNames=['camera','microphone','gamepad'];
const capNames={driver:'Driving',camera_control:'Camera control',camera:'Camera input',microphone:'Microphone',gamepad:'Gamepad'};
const ruleNames=['owner','editor','pilot','viewer',...deviceNames];

function button(label,action){
  const b=document.createElement('button');b.type='button';b.className='secondary';b.textContent=label;b.onclick=action;return b;
}
function line(text,...buttons){
  const row=document.createElement('div');row.className='car-row';
  const name=document.createElement('span');name.textContent=text;row.append(name,...buttons);return row;
}

export function installCars({request,token,go,search,refreshStations,editing,wsBase}){
  let car=null,account='',lastView='',signature='',refreshing=false,lastDevice=0;
  let syncVersion=0, lastListRefresh=0;
  let queued=Promise.resolve();
  let socket=null, deviceId=null;
  function connectSession(){
    if(socket || !token())return;
    const ws=socket=new WebSocket(wsBase()+'/car/session');
    ws.onopen=()=>ws.send(JSON.stringify({type:'authenticate',token:token()}));
    ws.onmessage=e=>{
      if(socket!==ws)return;
      deviceId=JSON.parse(e.data).id;
      lastDevice=0;
      sync(true);
    };
    ws.onclose=()=>{if(socket===ws){socket=null;deviceId=null;}};
  }
  setInterval(()=>{if(socket?.readyState===WebSocket.OPEN)socket.send('alive');},20000);
  const panel=el('car-dialog'),info=el('car-message');
  async function api(path,method='GET',body){
    const res=await request(path,{method,headers:{'Content-Type':'application/json',...(deviceId && path==='/car'?{'X-Car-Session':deviceId}:{})},...(body?{body:JSON.stringify(body)}:{})});
    if(!res.ok){const err=await res.json().catch(()=>({}));throw Error(typeof err.detail==='string'?err.detail:'Could not update the car.');}
    return res.json();
  }
  async function report(force=false){
    if(!deviceId || !token() || (!force && Date.now()-lastDevice<30000))return;
    const media=await navigator.mediaDevices?.enumerateDevices().catch(()=>[]) || [];
    const capabilities=[];
    if(media.some(d=>d.kind==='videoinput'))capabilities.push('camera');
    if(media.some(d=>d.kind==='audioinput'))capabilities.push('microphone');
    try{if(Array.from(navigator.getGamepads?.()||[]).some(Boolean))capabilities.push('gamepad');}catch{}
    await api('/car/devices','PUT',{device_id:deviceId,capabilities,handlers:['TakeTurn@1','RenderMinimap@1','PlaceWaypoint@1']});
    lastDevice=Date.now();
  }
  async function act(path,method='POST',body){
    try {await api(path,method,body);info.textContent='';await sync(true);}
    catch(e){info.textContent=e.message;}
  }
  function render(){
    const group=car.members.length>1;
    const proposal=car.proposal;
    el('car-open').textContent=proposal?'Vote · '+proposal.name:'My car · '+car.members.length;
    el('table-car').textContent=proposal?'Vote · '+proposal.name:'My car';
    const votes=el('car-proposal');votes.replaceChildren();
    if(proposal){
      const approved=proposal.approvals.includes(car.me);
      const proposer=car.members.find(m=>m.id===proposal.by)?.name || 'A rider';
      const actions=approved?[]:[button('Approve',()=>act('/car/navigation','PUT',{driver_id:car.driver,station_id:proposal.station,ballot:proposal.ballot}))];
      votes.append(line(proposer+' suggested '+proposal.name+' · '+proposal.approvals.length+' of '+car.members.length+' approved',...actions));
    }
    el('car-pick').textContent=proposal?'Suggest another station':'Pick a station';
    el('car-riders').replaceChildren(...car.members.map(m=>line(m.name+(group && m.id===car.driver?' · driver':''))));
    el('car-leave').hidden=!group;el('car-leave').textContent=car.driver===car.me?'End ride':'Leave car';
    const layout=car.layout;
    const editor=el('car-layout');
    editor.replaceChildren();
    const split=layout?.separate_control;
    if(layout){
      const save=role=>act('/car/layout','PUT',{driver_id:car.driver,separate_control:role});
      editor.append(line(split?'Main seat · '+(split==='camera'?'Driving':'Camera control'):'Main seat · Driving and camera control'));
      if(split && !layout.groups.some(g=>g.split_control))editor.append(line(split==='camera'?'Camera operator':'Driver',...(car.me===car.driver?[button('Merge into main seat',()=>save(null))]:[])));
      else if(!split && car.me===car.driver)editor.append(button('Split camera control',()=>save('camera')),button('Split driving',()=>save('driver')));
      for(const seat of layout.device_seats)editor.append(line(capNames[seat.capability]+(seat.connected?' · Connected':' · Device needed')));
      for(const g of layout.groups){
        const caps=(g.split_control?[]:g.capabilities).map(c=>capNames[c]).join(', ');
        const actions=[];
        if((g.distinct_session || g.default_input) && (g.mine || !g.occupant))actions.push(button(g.mine?'Leave seat':'Use this session',()=>{
          const other=layout.groups.some(s=>s.occupant===car.me && !s.mine);
          if(!g.mine && other && !window.confirm('Your account already has another session in a seat. Take '+(g.label||g.name)+' here too?'))return;
          return act('/car/seats/'+layout.target,'PUT',{device_id:deviceId,seat:g.name,release:g.mine,acknowledge:other});
        }));
        if(g.split_control && car.me===car.driver)actions.push(button('Merge into main seat',()=>save(null)));
        const who=g.mine?'This session':g.occupant?car.members.find(m=>m.id===g.occupant)?.name:g.default_input?(g.split_control?'Open':'Shared with main seat'):g.distinct_session?'Open':g.available?'Ready':'Device needed';
        editor.append(line([g.label || g.name,caps,who].filter(Boolean).join(' · '),...actions));
      }
    }
    const invitations=car.invites.map(p=>line(p.name+' invited you to ride',button('Join car',()=>act('/car/join/'+p.id)),button('Decline',()=>act('/car/invite/'+p.id,'DELETE'))));
    el('car-invites').replaceChildren(...invitations);
    const rows=car.friends.map(f=>{
      const actions=[];
      if(f.status==='received')actions.push(button('Accept',()=>act('/friends','POST',{username:f.name})));
      if(f.status==='friend' && !car.members.some(m=>m.id===f.id) && !car.invited.includes(f.id))
        actions.push(button('Invite to car',()=>act('/car/invite/'+f.id)));
      actions.push(button(f.status==='friend'?'Remove friend':f.status==='sent'?'Cancel':'Decline',()=>act('/friends/'+f.id,'DELETE')));
      return line(f.name+(f.status==='sent'?' · request sent':f.status==='received'?' · friend request':car.invited.includes(f.id)?' · invited':''),...actions);
    });
    el('car-friends').replaceChildren(...rows);
  }
  function renderRoles(station){
    const box=el('station-role-choices'),data=car?.station_roles;
    box.hidden=car?.station!==station || !data?.roles.length;
    if(box.hidden)return;
    const choose=async role=>{
      try{await api('/stations/'+station+'/my-role','PUT',{role,visit:car.visit});el('station-role-status').textContent='';}
      catch(e){el('station-role-status').textContent=e.message;}
      await sync(true);
    };
    el('station-role-buttons').replaceChildren(...data.roles.map(role=>{
      const uid=data.claims[role],mine=uid===car.me;
      const b=button(mine?role+' · Release':uid?role+' · '+car.members.find(m=>m.id===uid)?.name:'Claim '+role,()=>choose(mine?null:role));
      b.disabled=!!uid&&!mine;return b;
    }));
  }
  async function sync(force=false){
    const t=token();
    el('car-open').hidden=!t;
    if(account!==t){socket?.close();socket=null;deviceId=null;account=t;car=null;lastView='';signature='';lastDevice=0;panel.close();}
    if(!t || (refreshing&&!force))return;
    connectSession();
    const version=++syncVersion;
    refreshing=true;
    try{
      await report();const next=await api('/car');if(token()!==t || version!==syncVersion)return;
      const prior=car;car=next;const sig=JSON.stringify(next);
      if(sig!==signature){signature=sig;render();if(next.station)renderRoles(next.station);}
      const view=[next.driver,next.revision,next.station,next.visit,next.station_roles?.ready,next.browse].join('/');
      if(lastView!==view){
        lastView=view;
        if(next.station){panel.close();await go(next.station);}
        else if(prior?.station)search('search');
      }
      if(prior && (Date.now()-lastListRefresh>15000 || prior.driver!==next.driver || JSON.stringify(prior.members)!==JSON.stringify(next.members))){lastListRefresh=Date.now();refreshStations();}
    }catch(e){if(panel.open)info.textContent=e.message;}
    finally{if(version===syncVersion)refreshing=false;}
  }
  function navigate(body){
    const run=async()=>{
      if(!car)await sync(true);
      if(!car)throw Error('Sign in to choose a station.');
      await api('/car/navigation','PUT',{driver_id:car.driver,...body});
      await sync(true);
    };
    queued=queued.catch(()=>{}).then(run);return queued;
  }
  el('car-open').onclick=()=>{panel.showModal();sync(true);};
  el('car-pick').onclick=()=>{panel.close();search('search');};
  el('car-close').onclick=()=>panel.close();
  el('car-leave').onclick=()=>act('/car/leave');
  el('friend-form').onsubmit=async e=>{e.preventDefault();const input=el('friend-name');await act('/friends','POST',{username:input.value.trim()});if(!info.textContent)input.value='';};
  const rules=el('station-rules');
  let workflowSeats=false;
  const choices=ruleNames.map(key=>{
    const label=document.createElement('label'),box=document.createElement('input');
    box.type='checkbox';box.value=key;label.append(box,document.createTextNode(' '+key));rules.querySelector('fieldset').append(label);return box;
  });
  function groupRow(group={name:'',capabilities:[],distinct_session:false}){
    const row=document.createElement('fieldset');
    const name=document.createElement('input');name.placeholder='Seat name';name.setAttribute('aria-label','Seat name');name.maxLength=48;name.value=group.name;name.required=true;row.append(name);
    const check=(key,label,checked)=>{
      const box=document.createElement('input');box.type='checkbox';box.value=key;box.checked=checked;
      if(key==='distinct' && workflowSeats)box.disabled=true;
      const wrapper=document.createElement('label');wrapper.append(box,document.createTextNode(' '+label));row.append(wrapper);
    };
    Object.entries(capNames).forEach(([key,label])=>check(key,label,group.capabilities.includes(key)));
    check('distinct','Requires a separate session',group.distinct_session);
    if(!group.workflow_input)row.append(button('Remove seat',()=>row.remove()));
    el('seat-group-list').append(row);
  }
  el('add-seat-group').onclick=()=>groupRow();
  function readGroups(){
    return [...el('seat-group-list').children].map(row=>({name:row.querySelector('input').value.trim(),
      capabilities:[...row.querySelectorAll('input[type=checkbox]:checked')].map(box=>box.value).filter(c=>c!=='distinct'),
      distinct_session:row.querySelector('[value="distinct"]').checked}));
  }
  async function settings(station){
    rules.hidden=true;rules.dataset.sid='';if(!station?.id)return;
    const data=await api('/stations/'+station.id+'/entry');
    if(editing()?.id!==station.id)return;
    workflowSeats=data.groups.some(group=>group.workflow_input);
    el('seat-group-list').replaceChildren();data.groups.filter(g=>!g.default_input).forEach(groupRow);
    choices.forEach(box=>box.checked=data.requirements.includes(box.value));
    el('station-play-roles').value=(data.roles||[]).join('\n');
    rules.dataset.sid=station.id;rules.hidden=false;el('rule-status').textContent='';
  }
  rules.onsubmit=async e=>{
    e.preventDefault();const id=Number(rules.dataset.sid);if(!id||editing()?.id!==id)return;
    try{await api('/stations/'+id+'/entry','PUT',{groups:readGroups(),requirements:choices.filter(c=>c.checked).map(c=>c.value),roles:el('station-play-roles').value.split(/\r?\n/).map(r=>r.trim()).filter(Boolean)});el('rule-status').textContent='Saved';refreshStations();await sync(true);}
    catch(e){el('rule-status').textContent=e.message;}
  };
  const updateDevices=()=>{lastDevice=0;sync();};
  navigator.mediaDevices?.addEventListener('devicechange',updateDevices);
  window.addEventListener('gamepadconnected',updateDevices);window.addEventListener('gamepaddisconnected',updateDevices);
  setInterval(()=>sync(),4000);sync();
  return {sync,settings,renderRoles,get deviceId(){return deviceId;},separateControl:()=>car?.layout?.separate_control,
    async prepare(sid){await act('/car/prepare/'+sid);el('car-editor').open=true;if(!panel.open)panel.showModal();},visit:()=>car?.visit,ready:id=>car?.station===id && car?.station_roles?.ready!==false,group:()=>car?.members.length>1,at:id=>car?.station===id,
    async choose(id){
      if(car?.station===id && !car.proposal){await go(id);return;}
      await navigate({station_id:id});
      if(car?.proposal && !panel.open)panel.showModal();
    }};

}
window.installCars=installCars;
