// Headless driver for the desktop host entry point used by the loopback WebRTC trial.
import {TableHost} from '../src/games/TableHost.ts';

import {supportedWorkflow, verifyPublication} from '../src/games/TableRound.ts';
const supported=await supportedWorkflow();
const url = process.argv[2];
const socket = new WebSocket(url);
let host;
socket.onopen = () => socket.send(JSON.stringify({lobby:Number(process.env.TABLE_TRIAL_STATION), token:process.env.TABLE_TRIAL_TOKEN}));
socket.onmessage = ({data}) => {
  const msg=JSON.parse(data);
  if(msg.type==='studio_ready'){
    host=new TableHost('trial', frame=>socket.send(JSON.stringify(frame)), ()=>{},verifyPublication(msg.workflow,supported));
    console.log('ready');
  }else if(msg.type==='table_event'){
    host.event(msg);
  }else if(msg.type==='studio_error'){
    throw Error(msg.detail);
  }
};
socket.addEventListener('open',()=>socket.send(JSON.stringify({type:'register_studio',presentation:'board',workflows:[supported]})));
socket.onclose=()=>{host?.dispose();process.exit(0);};
