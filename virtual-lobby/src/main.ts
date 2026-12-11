import {languageTask, taskFeed} from '../../web/public/js/languageTasks.js';
/**
 * Virtual Lobby - Main Entry Point
 *
 * A Tauri desktop app (also runnable in a browser via Vite) that hosts a
 * 3D virtual sandbox served as a lobby to the Robot Arena API server.
 *
 * - Edits world geometry in a 2D top-down canvas synced to the API DB
 * - Renders a live Three.js 3D world (overview + per-player first-person)
 * - Streams each active virtual player's first-person view over Hop 1 WebRTC
 * - Receives joystick controls over the Hop 1 `control` DataChannel and steps
 *   player physics with wall collision + state persistence
 */

/// <reference types="vite/client" />
import {confirmReplacement, registerHost} from './DesktopAccount';
import {invoke,isTauri} from './NativeRuntime';
import {by, origin, setupAccount, login, openHost, keyStore, mode} from './DesktopAccount';
import {setupScreen} from './ScreenStudio';
import {setupRos} from './RosStudio';
import {acceptOffer, supportedWorkflow, verifyPublication, type Publication} from './games/TableRound';
import {TableHost} from './games/TableHost';
import { Editor2D, ElementChangeCallback } from './editor/Editor2D';
import { Scene3D } from './renderer/Scene3D';
import { ApiClient } from './ApiClient';
import { WorldState, VirtualElement } from './WorldState';
import { Simulation } from './Simulation';
import { VideoStream } from './webrtc/VideoStream';

const STREAM_W = 320;
const STREAM_H = 240;
const STREAM_FPS = 20;
const TELEMETRY_INTERVAL_MS = 200;

// State management
const worldState = new WorldState();
const simulation = new Simulation(worldState);
let apiClient: ApiClient | null = null;
let cachedIceServers: RTCIceServer[] = [];

// Active Hop 1 WebRTC streams keyed by player namespace
const activeStreams: Map<string, VideoStream> = new Map();
// Queue of locally-created negative element IDs awaiting server `ack` IDs
const pendingAddLocalIds: number[] = [];

// UI elements
const lobbyKeyInput = document.getElementById('lobby-key') as HTMLInputElement;
const connectBtn = document.getElementById('connect-btn') as HTMLButtonElement;
const connectionStatus = document.getElementById('connection-status') as HTMLDivElement;
const connectionLabel = document.getElementById('connection-label') as HTMLSpanElement;
const streamCountEl = document.getElementById('stream-count') as HTMLSpanElement;
const elementCount = document.getElementById('element-count') as HTMLSpanElement;
const playerCount = document.getElementById('player-count') as HTMLSpanElement;
const playersList = document.getElementById('players-list') as HTMLDivElement;
const editorCanvas = document.getElementById('editor-canvas') as HTMLCanvasElement;
const rendererCanvas = document.getElementById('renderer-canvas') as HTMLCanvasElement;
const toolButtons = document.querySelectorAll('[data-tool]') as NodeListOf<HTMLButtonElement>;
const zoomSlider = document.getElementById('zoom-slider') as HTMLInputElement;
const zoomLabel = document.getElementById('zoom-label') as HTMLSpanElement;
const resetViewBtn = document.getElementById('reset-view') as HTMLButtonElement;
const overviewBtn = document.getElementById('overview-btn') as HTMLButtonElement | null;

// Initialize editor and renderer
const editor = new Editor2D(editorCanvas, worldState);
let scene: Scene3D | undefined;
let animation = 0;
function updateRenderer(){
  cancelAnimationFrame(animation);
  if(mode()!=='raycast')return;
  scene ??= new Scene3D(rendererCanvas,worldState);
  scene?.resize();
  animation=requestAnimationFrame(animate);
}

// Persist player poses back to API while moving
simulation.setPersistCallback((ns, x, y, z, yaw) => {
  if (apiClient?.isConnected()) {
    apiClient.updatePlayerState(ns, x, y, z, yaw);
  }
});

// Gameplay capability manifests (matches shared/capability.proto & api/app/capabilities.py)
const GAME_SCORE_MANIFEST = {
  mode: 'PERSISTENT',
  key: 'CONST',
  schema: { type: 'FLOAT', min: 0, max: 9999 },
  readOnly: true,
  description: 'Score',
};

const GAME_NEARBY_NOTE_MANIFEST = {
  mode: 'PERSISTENT',
  key: 'CONST',
  schema: { type: 'STRUCT', fields: { text: 'STRING' } },
  readOnly: true,
  description: 'Nearby note',
};

const GAME_COLLECT_MANIFEST = {
  mode: 'LINEAR',
  key: 'FRESH',
  schema: { type: 'BOOL' },
  readOnly: false,
  description: 'Collect nearby fruit',
};

const GAME_DROP_NOTE_MANIFEST = {
  mode: 'LINEAR',
  key: 'FRESH',
  schema: { type: 'STRUCT', fields: { text: 'STRING' } },
  readOnly: false,
  description: 'Drop a note here',
};

// Sync collected fruit removals & emit capability proofs + telemetry
simulation.setFruitCollectedCallback((ns, elementId, newScore) => {
  if (apiClient?.isConnected() && elementId > 0) {
    apiClient.removeElement(elementId);
  }
  const stream = activeStreams.get(ns);
  const p = worldState.getPlayer(ns);
  if (stream) {
    stream.sendCapProof('game/score', {
      value: newScore,
      citation: { collected_element_id: elementId, kind: 'fruit' },
    });
    if (p) {
      const vel = simulation.getPlayerVelocity(ns);
      stream.sendTelemetry({
        type: 'telemetry',
        linear_speed: vel.linear,
        angular_speed: vel.angular,
        x: Number(p.x.toFixed(2)),
        y: Number(p.y.toFixed(2)),
        yaw: Number(p.yaw.toFixed(2)),
        score: newScore,
        fruit_collected: true,
        nearby_note: simulation.getNearbyNote(ns),
      });
    }
  }
  renderPlayersList();
});

// Emit game/nearby_note capability proof whenever player enters/leaves note proximity
simulation.setNearbyNoteChangedCallback((ns, text, elementId) => {
  const stream = activeStreams.get(ns);
  if (!stream) return;
  const body: Record<string, unknown> = { value: text ? { text } : null };
  if (elementId !== null) {
    body.citation = { element_id: elementId };
  }
  stream.sendCapProof('game/nearby_note', body);
});

// Element change callback - syncs with API when connected
const elementChangeCallback: ElementChangeCallback = (action, element, id) => {
  if (!apiClient?.isConnected()) {
    console.log(`[offline] ${action} element:`, element);
    return;
  }

  switch (action) {
    case 'add': {
      const fullEl = element as VirtualElement;
      const localId = typeof fullEl.id === 'number' && fullEl.id < 0 ? fullEl.id : undefined;
      const { id: _localId, ...rest } = fullEl;
      apiClient.addElement(rest, localId);
      break;
    }
    case 'update':
      if (id !== undefined && id > 0) {
        apiClient.updateElement(id, element as Partial<VirtualElement>);
      }
      break;
    case 'remove':
      if (id !== undefined && id > 0) {
        apiClient.removeElement(id);
      }
      break;
  }
};

editor.setOnElementChange(elementChangeCallback);

// ---- Hop 1 WebRTC stream management per virtual player ----

async function startPlayerStream(namespace: string) {
  if (!apiClient?.isConnected()) return;
  if (!worldState.getPlayer(namespace)) {
    console.warn(`[stream] Ignoring start_stream for unknown player: ${namespace}`);
    return;
  }

  if (activeStreams.has(namespace)) return;

  const canvas = document.createElement('canvas');
  canvas.width = STREAM_W;
  canvas.height = STREAM_H;

  // Render an initial frame immediately so captureStream produces live video right away
  scene?.sync();
  scene?.renderPlayerView(namespace, canvas);

  const stream = new VideoStream(
    namespace,
    canvas,
    {
      onControlInput: (data) => {
        if (data?.type === 'joy' && Array.isArray(data.axes)) {
          simulation.setCommandFromJoy(namespace, data.axes);
        } else if (data?.type === 'camera_ptz') {
          scene?.moveCamera(namespace, data.pan_delta, data.tilt_delta);
        }
      },
      onCapOpen: () => {
        const note = simulation.getNearbyNote(namespace);
        stream.sendCapProof('game/score', {
          manifest: GAME_SCORE_MANIFEST,
          value: simulation.getPlayerScore(namespace),
        });
        stream.sendCapProof('game/nearby_note', {
          manifest: GAME_NEARBY_NOTE_MANIFEST,
          value: note ? { text: note } : null,
        });
        stream.sendCapProof('game/collect', {
          manifest: GAME_COLLECT_MANIFEST,
          value: null,
        });
        stream.sendCapProof('game/drop_note', {
          manifest: GAME_DROP_NOTE_MANIFEST,
          value: null,
        });
      },
      onCapGoal: (_wire, msg, goalHash) => {
        const path = String(msg?.path || '');
        const prefix = `bot:${namespace}/`;
        if (!path.startsWith(prefix)) return;
        const suffix = path.slice(prefix.length);

        if (suffix === 'game/collect') {
          const collected = simulation.collectNearestFruit(namespace, 1.8);
          const witnessId = collected ? String(collected.elementId) : goalHash.slice(0, 12);
          stream.sendCapProof(`game/collects/${witnessId}`, {
            value: collected
              ? { collected: true, element_id: collected.elementId, score: collected.newScore }
              : { collected: false, score: simulation.getPlayerScore(namespace) },
            provenance: { goal: goalHash, writer: 'browser' },
          });
        } else if (suffix === 'game/drop_note') {
          const player = worldState.getPlayer(namespace);
          if (!player) return;
          const rawBody = msg?.body;
          const text = (typeof rawBody === 'string'
            ? rawBody
            : (typeof rawBody?.text === 'string' ? rawBody.text : '')
          ).trim() || 'Note';
          const localId = worldState.generateLocalId();
          const newNote: VirtualElement = {
            id: localId,
            element_type: 'note',
            x: player.x,
            y: player.y,
            z: 0.5,
            width: 0.5,
            height: 0.5,
            rotation: 0,
            data: JSON.stringify({ text }),
          };
          worldState.addElement(newNote);
          if (apiClient?.isConnected()) {
            const { id: _id, ...rest } = newNote;
            apiClient.addElement(rest, localId);
          }
          stream.sendCapProof(`game/drop_notes/${goalHash.slice(0, 12)}`, {
            value: { text, x: Number(player.x.toFixed(2)), y: Number(player.y.toFixed(2)) },
            provenance: { goal: goalHash, writer: 'browser' },
          });
        }
      },
      onStateChange: (state) => {
        if (state === 'failed' || state === 'closed' || state === 'disconnected') {
          if (activeStreams.get(namespace) === stream) {
            stopPlayerStream(namespace, true);
          }
        }
      },
    },
    STREAM_FPS,
  );

  activeStreams.set(namespace, stream);
  updateStreamStatusUI();

  try {
    const offer = await stream.createOffer(cachedIceServers);
    if (activeStreams.get(namespace) !== stream || !apiClient?.isConnected()) {
      stream.close();
      return;
    }
    apiClient.sendWebRTCOffer(namespace, offer.sdp || '', offer.type || 'offer');
    console.log(`[stream] Sent Hop 1 WebRTC offer for ${namespace}`);
  } catch (err) {
    console.error(`[stream] Failed to start stream for ${namespace}:`, err);
    stopPlayerStream(namespace, true);
  }
}

function stopPlayerStream(namespace: string, persistPose = true) {
  const existing = activeStreams.get(namespace);
  if (existing) {
    activeStreams.delete(namespace);
    existing.close();
  }
  simulation.stopPlayer(namespace, persistPose);
  updateStreamStatusUI();
}

function stopAllStreams() {
  for (const ns of Array.from(activeStreams.keys())) {
    stopPlayerStream(ns, false);
  }
}

function updateStreamStatusUI() {
  if (streamCountEl) {
    streamCountEl.textContent = String(activeStreams.size);
  }
  renderPlayersList();
}

// Tool selection
let currentTool = 'select';
toolButtons.forEach(btn => {
  btn.addEventListener('click', () => {
    currentTool = btn.dataset.tool || 'select';
    toolButtons.forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    editor.setTool(currentTool);
  });
});

// Zoom controls
zoomSlider.addEventListener('input', () => {
  const zoom = parseFloat(zoomSlider.value);
  zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
  editor.setZoom(zoom);
});

resetViewBtn.addEventListener('click', () => {
  zoomSlider.value = '1';
  zoomLabel.textContent = '100%';
  editor.resetView();
});

overviewBtn?.addEventListener('click', () => {
  scene?.setActivePlayer(null);
  renderPlayersList();
});

let studioSocket:WebSocket|undefined;
let table:TableHost|undefined;
const viewers=new Set<string>();
function frame(peer:string,frame:Record<string,unknown>){
  if(studioSocket?.readyState===WebSocket.OPEN && (frame.type!=='screen_frame' || studioSocket.bufferedAmount<1024*1024))
    studioSocket.send(JSON.stringify({type:'table_update',peer,frame}));
}
const screen=setupScreen(frame);
const ros=setupRos(()=>{for(const id of viewers)frame(id,ros.frame());});
function stopHosting(){
  by('studio-tasks').hidden=true;
  const socket=studioSocket;studioSocket=undefined;socket?.close();table?.dispose();table=undefined;viewers.clear();screen.clear();
  stopAllStreams();apiClient?.disconnect();apiClient=null;
  by('table-skip').hidden=true;by('table-reset').hidden=true;by('table-status').textContent='Connect a Yahtzee station to host a game.';
  by('table-preview').replaceChildren();by('account-status').textContent='';updateConnectionUI(false);
}
function retireHosting(){
  stopHosting();
  ros.disconnect();
  by('host-window-status').textContent=by('account-status').textContent='Hosting moved to another window.';
}
function changeMode(){
  stopHosting();ros.disconnect();document.body.dataset.mode=mode();
  by('studio-panel').hidden=mode()==='raycast';by('table-host').hidden=mode()!=='dom';
  by('ros-panel').hidden=mode()!=='ros';by('screen-panel').hidden=mode()!=='screen';
  lobbyKeyInput.value=localStorage.getItem(keyStore())||'';
  updateRenderer();
  window.dispatchEvent(new Event('resize'));
}
by<HTMLSelectElement>('lobby-type').onchange=()=>{
  const id=by<HTMLSelectElement>('lobbies').value;
  if(id)localStorage.setItem('studio-mode:'+origin+':'+id,mode());
  changeMode();
};
setupAccount(changeMode);
by('publish-round').onclick=async()=>{
  try{
    const account=login();
    if(!account)throw Error('Sign in and select a station to publish.');
    const response=await fetch(origin+'/api/stations/'+account.lobby+'/workflow',{method:'PUT',
      headers:{Authorization:'Bearer '+account.token,'Content-Type':'application/json'},body:JSON.stringify({entry:'PlayTable@1'})});
    const result=await response.json();
    if(!response.ok)throw Error(result.detail || 'Publication failed.');
    by('table-status').textContent='Two-seat workflow published.';
  }catch(error){by('table-status').textContent=String(error instanceof Error?error.message:error);}
};
async function connectStudio(key:string,account:ReturnType<typeof login>){
  const supported=mode()==='dom'?await supportedWorkflow():'';
  const ws=openHost(key,account);studioSocket=ws;
  return new Promise<void>((resolve,reject)=>{
    let offered:Publication|undefined;
    const renderTasks=taskFeed(by('studio-task-feed'),message=>ws.send(JSON.stringify(message)),true);
    const registration={capabilities:[languageTask],request_workflow:mode()==='dom',type:'register_studio',presentation:mode()==='screen'?'screen':'board',workflows:supported?[supported]:[]};
    ws.onopen=()=>registerHost(ws,registration);
    ws.onmessage=async event=>{
      if(studioSocket!==ws)return;
      const msg=JSON.parse(event.data);
      if(msg.type==='workflow_offer'){
        try {
          offered=await acceptOffer(msg.workflow);
          registration.request_workflow=false;
          registration.workflows=[offered.digest];
          if(ws.readyState===WebSocket.OPEN)registerHost(ws,registration);
        }catch(error){reject(error);ws.close();}
        return;
      }
      if(msg.type==='studio_retire'){retireHosting();return;}
      if(msg.type==='studio_error' && confirmReplacement(ws,msg.replace_host,registration))return;
      if(msg.type==='studio_error'){reject(Error(msg.detail));ws.close();return;}
      if(msg.type===languageTask){renderTasks(msg);return;}
      if(msg.type==='studio_ready'){
        by('studio-tasks').hidden=!msg.seat?.capabilities?.includes(languageTask);
        if(mode()==='dom'){
          try{
          const publication=verifyPublication(msg.workflow,supported,offered);
          table=new TableHost('yahtzee-v1:'+origin+':'+msg.lobby_id,m=>ws.send(JSON.stringify(m)),(text,tiles,absent)=>{
            const skip=by('table-skip');skip.hidden=!absent;
            if(absent){skip.textContent='Skip '+absent.name+' until they return';skip.onclick=()=>table?.skipAbsent(absent.id);}
            by('table-status').textContent=text;
            by('table-preview').replaceChildren(...tiles.map(tile=>{const el=document.createElement(tile.kind==='heading'?'h2':'p');el.textContent=tile.text;return el;}));
          },publication);
          }catch(error){reject(error);ws.close();return;}
          by('table-reset').hidden=false;by('table-reset').onclick=()=>{if(confirm('Start a new Yahtzee game?'))table?.reset();};
        }
        resolve();return;
      }
      if(msg.type!=='table_event')return;
      if(mode()==='dom')table?.event(msg);
      if(mode()==='screen')screen.event(msg);
      if(mode()==='ros'){
        if(msg.event==='sync'){viewers.add(msg.peer);frame(msg.peer,ros.frame());}
        if(msg.event==='leave')viewers.delete(msg.peer);
      }
    };
    ws.onclose=()=>{reject(Error('Connection closed. Check the station and sign-in.'));if(studioSocket===ws)stopHosting();};
    ws.onerror=()=>reject(Error('Could not connect to the gateway.'));
  });
}
async function toggleHost(session?:ReturnType<typeof login>) {
  if(apiClient?.isConnected() || studioSocket){stopHosting();return;}
  const apiUrl=origin;
  const lobbyKey = lobbyKeyInput.value.trim();


  try {
    connectBtn.textContent = 'Connecting...';
    connectBtn.disabled = true;
    pendingAddLocalIds.length = 0;

    const account=session || login();
    if(!account && !lobbyKey)throw Error('Sign in or enter a station key.');
    if(mode()!=='raycast'){
      await connectStudio(lobbyKey,account);
      if(!account)localStorage.setItem(keyStore(),lobbyKey);
      updateConnectionUI(true);return;
    }
    apiClient = new ApiClient(lobbyKey, worldState, apiUrl, {
      onStartStream: (ns) => {
        console.log('[main] start_stream requested for', ns);
        startPlayerStream(ns);
      },
      onStopStream: (ns) => {
        console.log('[main] stop_stream requested for', ns);
        stopPlayerStream(ns, true);
      },
      onWebRTCAnswer: async (payload) => {
        if (payload.error || !payload.sdp) {
          console.error('[main] WebRTC answer error for', payload.robot, payload.error);
          stopPlayerStream(payload.robot, false);
          return;
        }
        const stream = activeStreams.get(payload.robot);
        if (!stream) {
          console.warn('[main] Received WebRTC answer for inactive stream:', payload.robot);
          return;
        }
        try {
          await stream.setAnswer({
            type: payload.answer_type || 'answer',
            sdp: payload.sdp,
          });
          console.log('[main] Applied Hop 1 WebRTC answer for', payload.robot);
        } catch (err) {
          console.error('[main] Failed to apply WebRTC answer:', err);
          stopPlayerStream(payload.robot, false);
        }
      },
      onElementAck: (msgType, elementId) => {
        if (msgType === 'add_element' && pendingAddLocalIds.length > 0) {
          const localId = pendingAddLocalIds.shift()!;
          worldState.replaceElementId(localId, elementId);
        }
      },
      onCameraPose: (ns, pan, tilt) => scene?.setCameraAngles(ns, pan, tilt),
      onRetire: retireHosting,
      onDisconnect: () => {
        stopAllStreams();
        updateConnectionUI(false);
      },
    },account);

    const client=apiClient;
    await client.connect(true);
    const servers=await client.fetchIceServers();
    if(apiClient!==client || !client.isConnected())return;
    cachedIceServers=servers;

    if(!account)localStorage.setItem(keyStore(),lobbyKey);
    updateConnectionUI(true);
  } catch (error) {
    console.error('Connection failed:', error);
    stopAllStreams();
    apiClient = null;
    updateConnectionUI(false);
    by('account-status').textContent=String(error);
  } finally {
    connectBtn.disabled = false;
  }
}
connectBtn.onclick=()=>toggleHost();
async function startHostWindow(){
  const mobile=isTauri() && await invoke<boolean>('mobile_host');
  const stored=mobile && sessionStorage.getItem('mobile-host-session');
  if(mobile)sessionStorage.removeItem('mobile-host-session');
  if(mobile && !stored){location.replace('../index.html');return;}
  const session = stored ? JSON.parse(stored) : isTauri()
    ? await invoke<{token:string;station:number;activity:string}>('host_session')
    : await window.opener?.takeStationHost?.(window);
  if(!session)return;
  document.body.classList.add('embedded-host');
  by('host-window-bar').hidden=false;
  by('end-host').onclick=async()=>{stopHosting();await ros.dispose();if(mobile)location.replace('../index.html');else if(isTauri())void invoke('close_host');else window.close();};
  by<HTMLSelectElement>('lobby-type').value=session.activity;changeMode();
  by('host-window-status').textContent='Connecting…';
  await toggleHost({token:session.token,lobby:session.station});
  if(!connectionStatus.classList.contains('connected'))by('host-window-status').textContent=by('account-status').textContent || 'Disconnected';
}

function updateConnectionUI(connected: boolean) {
  by<HTMLSelectElement>('lobby-type').disabled=connected;
  by<HTMLSelectElement>('lobbies').disabled=connected;
  by<HTMLSelectElement>('environment').disabled=connected;
  by<HTMLFormElement>('signin').querySelector('button')!.disabled=connected;
  connectionStatus.classList.toggle('connected', connected);
  connectionLabel.textContent = connected ? 'Connected' : 'Disconnected';
  connectBtn.textContent = connected ? 'Disconnect' : 'Connect';
  by('host-window-status').textContent=connected?'Hosting on this computer':'Disconnected';
}

// World state update handlers
worldState.onUpdate(() => {
  elementCount.textContent = String(worldState.elements.length);
  playerCount.textContent = String(worldState.players.length);

  // Clean up streams for any player that was deleted
  for (const ns of Array.from(activeStreams.keys())) {
    if (!worldState.getPlayer(ns)) {
      stopPlayerStream(ns, false);
      simulation.removePlayer(ns);
    }
  }

  renderPlayersList();
  editor.render();
});

function renderPlayersList() {
  if (worldState.players.length === 0) {
    playersList.innerHTML = `
      <div class="player-item" style="color:#64748b;font-style:italic;">
        No players yet
      </div>
    `;
    return;
  }

  const previewNs = scene?.getActivePlayer();
  playersList.innerHTML = '';

  for (const player of worldState.players) {
    const item = document.createElement('div');
    item.className = 'player-item';
    item.style.cursor = 'pointer';
    if (previewNs === player.namespace) {
      item.style.outline = '2px solid #60a5fa';
    }
    const isStreaming = activeStreams.has(player.namespace);
    const score = simulation.getPlayerScore(player.namespace);
    item.innerHTML = `
      <div class="player-color" style="background:${player.color}"></div>
      <span class="player-name">${player.name}</span>
      ${score > 0 ? `<span style="font-size:0.75rem;color:#f59e0b;font-weight:600;">★ ${score}</span>` : ''}
      ${isStreaming ? '<span style="font-size:0.7rem;color:#22c55e;font-weight:600;">LIVE</span>' : ''}
    `;
    item.title = 'Click to preview first-person view (click again for overview)';
    item.addEventListener('click', () => {
      if (scene?.getActivePlayer() === player.namespace) {
        scene?.setActivePlayer(null);
      } else {
        scene?.setActivePlayer(player.namespace);
      }
      renderPlayersList();
    });
    playersList.appendChild(item);
  }
}

// Main simulation + rendering loop
let lastFrameTime = performance.now();
let lastTelemetryTime = 0;

function animate(now: number) {
  const dt = Math.min((now - lastFrameTime) / 1000, 0.1);
  lastFrameTime = now;

  const moved = mode()==='raycast' && simulation.step(dt);
  if (moved) {
    editor.render();
  }

  // Sync Three.js scene once per frame
  scene?.sync();

  // Render each active streaming player's first-person view to its offscreen canvas
  for (const [ns, stream] of activeStreams) {
    scene?.renderPlayerView(ns, stream.canvas);
  }

  // Periodically send telemetry for streaming players
  if (activeStreams.size > 0 && now - lastTelemetryTime >= TELEMETRY_INTERVAL_MS) {
    lastTelemetryTime = now;
    for (const [ns, stream] of activeStreams) {
      const p = worldState.getPlayer(ns);
      if (!p) continue;
      const vel = simulation.getPlayerVelocity(ns);
      stream.sendTelemetry({
        type: 'telemetry',
        linear_speed: vel.linear,
        angular_speed: vel.angular,
        x: Number(p.x.toFixed(2)),
        y: Number(p.y.toFixed(2)),
        yaw: Number(p.yaw.toFixed(2)),
        score: simulation.getPlayerScore(ns),
        nearby_note: simulation.getNearbyNote(ns),
      });
    }
  }

  // Render preview window (overview or selected player first-person)
  scene?.renderPreview();

  animation=requestAnimationFrame(animate);
}

// Handle window resize
window.addEventListener('resize', () => {
  editor.resize();
  scene?.resize();
});

// Initialize
editor.resize();
void startHostWindow().catch(error=>{by('account-status').textContent=String(error);}).finally(updateRenderer);

console.log('Robo1 initialized');
