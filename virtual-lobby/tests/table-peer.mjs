// Headless driver for the desktop host entry point used by the loopback WebRTC trial.
import {TableHost} from '../src/games/TableHost.ts';

import {acceptOffer, supportedWorkflow, verifyPublication} from '../src/games/TableRound.ts';
const supported=await supportedWorkflow();
const url = process.argv[2];
const socket = new WebSocket(url);
let host, offered;
const registration={request_workflow:true,type:'register_studio',presentation:'board',workflows:[supported],host_protocol:1};
socket.onopen = () => socket.send(JSON.stringify({lobby:Number(process.env.TABLE_TRIAL_STATION), token:process.env.TABLE_TRIAL_TOKEN}));
socket.onmessage = async ({data}) => {
  const msg=JSON.parse(data);
  if(msg.type==='workflow_offer'){
    offered=await acceptOffer(msg.workflow);
    registration.request_workflow=false;registration.workflows=[offered.digest];
    socket.send(JSON.stringify(registration));
  }else if(msg.type==='studio_ready'){
    host=new TableHost('trial', frame=>socket.send(JSON.stringify(frame)), ()=>{},verifyPublication(msg.workflow,supported,offered));
    console.log('ready');
  }else if(msg.type==='table_event'){
    host.event(msg);
  }else if(msg.type==='studio_retire'){
    host?.dispose();host=undefined;socket.close();
  }else if(msg.type==='studio_error' && msg.replace_host && process.env.TABLE_TRIAL_REPLACE==='1'){
    socket.send(JSON.stringify({...registration,replace_host:msg.replace_host}));
  }else if(msg.type==='studio_error'){
    throw Error(msg.detail);
  }
};
socket.addEventListener('open',()=>socket.send(JSON.stringify(registration)));
socket.onclose=()=>{host?.dispose();process.exit(0);};
