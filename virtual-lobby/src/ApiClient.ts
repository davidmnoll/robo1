import {TableHost} from './games/TableHost';
/**
 * API Client
 *
 * Handles WebSocket connection to the robot gateway API (/api/internal/ws/lobbies).
 * Registers as a `world_host` role, syncs world mutations via unified capability
 * goals/proofs (lobby:<L>/world/element/create, lobby:<L>/world/elements/<id>,
 * lobby:<L>/players/<ns>), and relays Hop 1 WebRTC signaling.
 */

/// <reference types="vite/client" />
import { WorldState, VirtualElement, VirtualPlayer } from './WorldState';

const DEFAULT_API_BASE = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8080';

export interface WebRTCAnswerPayload {
  robot: string;
  sdp?: string;
  answer_type?: RTCSdpType;
  error?: string;
}

export interface ApiClientCallbacks {
  onStartStream?: (robotNamespace: string) => void;
  onStopStream?: (robotNamespace: string) => void;
  onWebRTCAnswer?: (payload: WebRTCAnswerPayload) => void;
  onElementAck?: (msgType: string, elementId: number) => void;
  onCapGoal?: (path: string, body: unknown, rawWire: string) => void;
  onCameraPose?: (namespace: string, pan: number, tilt: number) => void;
  onDisconnect?: () => void;
}

function normalizeApiOrigin(raw: string): string {
  return raw.trim().replace(/\/+$/, '').replace(/\/api$/, '');
}

async function sha256Hex(str: string): Promise<string> {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(str));
  return Array.from(new Uint8Array(buf))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

export class ApiClient {
  table?: TableHost;
  private apiOrigin: string;
  private lobbyKey: string;
  private worldState: WorldState;
  private callbacks: ApiClientCallbacks;
  private ws: WebSocket | null = null;
  private connected = false;
  public lobbyId: number | null = null;

  // Unified capability goal chain heads & pending FRESH element create reconciliations
  private capHeads: Map<string, string> = new Map();
  private capSendQueue: Promise<void> = Promise.resolve();
  private pendingStreams = new Set<string>();
  private pendingLocalCreates: Map<string, number> = new Map(); // goalHash -> localId

  constructor(
    lobbyKey: string,
    worldState: WorldState,
    apiBase: string = DEFAULT_API_BASE,
    callbacks: ApiClientCallbacks = {},
  ) {
    this.apiOrigin = normalizeApiOrigin(apiBase || DEFAULT_API_BASE);
    this.lobbyKey = lobbyKey;
    this.worldState = worldState;
    this.callbacks = callbacks;
  }

  async fetchIceServers(): Promise<RTCIceServer[]> {
    try {
      const resp = await fetch(`${this.apiOrigin}/api/internal/ice-servers`, {
        headers: { 'x-api-key': this.lobbyKey },
      });
      if (!resp.ok) return [];
      const data = await resp.json();
      return Array.isArray(data.iceServers) ? data.iceServers : [];
    } catch {
      return [];
    }
  }

  async connect(renderVideo = true): Promise<void> {
    return new Promise((resolve, reject) => {
      const wsOrigin = this.apiOrigin.replace(/^http/, 'ws');
      const url = `${wsOrigin}/api/internal/ws/lobbies?api_key=${encodeURIComponent(this.lobbyKey)}`;

      console.log('[ApiClient] Connecting to:', wsOrigin);

      this.ws = new WebSocket(url);
      let settled = false;

      this.ws.onopen = () => {
        console.log('[ApiClient] Connected');
        this.connected = true;
        settled = true;

        // Register as desktop virtual lobby host (attaches `world_host` role)
        this.send({ type: 'register_virtual_host', dom_host: true, render_video: renderVideo });

        // Request full world state (elements + players)
        this.send({ type: 'get_world_state' });

        resolve();
      };

      this.ws.onmessage = (event) => {
        try {
          const msg = JSON.parse(event.data);
          this.handleMessage(msg);
        } catch (e) {
          console.error('[ApiClient] Failed to parse message:', e);
        }
      };

      this.ws.onerror = (event) => {
        console.error('[ApiClient] WebSocket error:', event);
        if (!settled) {
          settled = true;
          reject(new Error('WebSocket connection failed (check API URL and lobby key)'));
        }
      };

      this.ws.onclose = (event) => {
        console.log('[ApiClient] Disconnected:', event.code, event.reason);
        const wasConnected = this.connected;
        this.connected = false;
        this.ws = null;
        this.table=undefined;
        document.body.classList.remove('hosting-table');
        document.getElementById('table-host')!.hidden=true;
        this.capHeads.clear();
        this.pendingLocalCreates.clear();
        this.pendingStreams.clear();
        if (!settled) {
          settled = true;
          reject(new Error(`WebSocket closed (${event.code}${event.reason ? ': ' + event.reason : ''})`));
        } else if (wasConnected) {
          this.callbacks.onDisconnect?.();
        }
      };
    });
  }

  disconnect() {
    if (this.ws) {
      this.ws.close();
      this.ws = null;
    }
    this.connected = false;
  }

  isConnected(): boolean {
    return this.connected;
  }

  private send(msg: Record<string, unknown>) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(msg));
    }
  }

  /** Send a chained capability goal on the unified lobby capability graph. */
  sendCapGoal(path: string, body: unknown, onGoalHash?: (hash: string) => void) {
    this.capSendQueue = this.capSendQueue.then(async () => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
      const prev = this.capHeads.get(`goal:${path}`) || '';
      const wire = JSON.stringify({ path, verb: 'goal', body, prev });
      const hash = await sha256Hex(wire);
      this.capHeads.set(`goal:${path}`, hash);
      onGoalHash?.(hash);
      this.send({ type: 'cap', lobby_id: this.lobbyId, message: wire });
    }).catch((err) => {
      console.warn('[ApiClient] cap goal send failed:', err);
    });
  }

  /** Advertise a capability manifest or emit a proof on the unified lobby capability graph. */
  sendCapProof(path: string, body: Record<string, unknown>) {
    this.capSendQueue = this.capSendQueue.then(async () => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
      const prev = this.capHeads.get(`proof:${path}`) || '';
      const wire = JSON.stringify({ path, verb: 'proof', body, prev });
      const hash = await sha256Hex(wire);
      this.capHeads.set(`proof:${path}`, hash);
      this.send({ type: 'cap', lobby_id: this.lobbyId, message: wire });
    }).catch((err) => {
      console.warn('[ApiClient] cap proof send failed:', err);
    });
  }

  private handleCapEnvelope(wire: string) {
    let msg: any;
    try { msg = JSON.parse(wire); } catch { return; }
    if (typeof msg?.path !== 'string') return;
    if (msg.verb === 'goal') {
      this.callbacks.onCapGoal?.(msg.path, msg.body, wire);
      return;
    }
    if (msg.verb !== 'proof') return;
    const path: string = msg.path;
    const body = msg.body || {};

    // Match lobby:<id>/world/elements/<elId>
    const elMatch = /^lobby:(\d+)\/world\/elements\/(\d+)$/.exec(path);
    if (elMatch) {
      const elId = parseInt(elMatch[2], 10);
      if (body.tombstone) {
        this.worldState.removeElement(elId);
        return;
      }
      const provGoal = body.provenance?.goal;
      if (provGoal && this.pendingLocalCreates.has(provGoal)) {
        const localId = this.pendingLocalCreates.get(provGoal)!;
        this.pendingLocalCreates.delete(provGoal);
        this.worldState.replaceElementId(localId, elId);
      }
      if (body.value && typeof body.value === 'object') {
        const el = body.value as VirtualElement;
        if (this.worldState.elements.some((e) => e.id === el.id)) {
          this.worldState.updateElement(el.id, el);
        } else {
          this.worldState.addElement(el);
        }
      }
      return;
    }

    // Match lobby:<id>/players/<namespace>
    const plMatch = /^lobby:(\d+)\/players\/([^/]+)$/.exec(path);
    if (plMatch) {
      const ns = plMatch[2];
      if (body.tombstone) {
        this.worldState.removePlayer(ns);
      } else if (body.value && typeof body.value === 'object') {
        const p = body.value as VirtualPlayer;
        if (p.namespace && p.name) {
          if (this.worldState.getPlayer(ns)) {
            this.worldState.updatePlayer(ns, p);
          } else {
            this.worldState.addPlayer(p);
          }
        }
      }
    }
  }

  private handleMessage(msg: Record<string, unknown>) {
    const msgType = msg.type as string;
    if (msgType==='table_event') {this.table?.event(msg);return;}
    if (msg.dom_host === true && typeof msg.lobby_id==='number') {
      const panel=document.getElementById('table-host')!;
      panel.hidden=false;
      document.body.classList.add('hosting-table');
      this.table=new TableHost('yahtzee-v1:'+this.apiOrigin+':'+msg.lobby_id, m=>this.send(m),
        (text,tiles)=>{
          document.getElementById('table-status')!.textContent=text;
          const preview=document.getElementById('table-preview')!;
          preview.replaceChildren(...tiles.map(tile=>{const el=document.createElement(tile.kind==='heading'?'h2':'span');el.textContent=tile.text;el.className='tile-'+tile.group;return el;}));
        });
      document.getElementById('table-reset')!.onclick=()=>{if(confirm('Start a new Yahtzee game and clear this scorecard?')) this.table?.reset();};
    }
    if (msgType !== 'player_state' && msgType !== 'cap') {
      console.log('[ApiClient] Received:', msgType, msg);
    }

    switch (msgType) {
      case 'registered':
      case 'registered_virtual_editor':
      case 'registered_virtual_host':
        if (typeof msg.lobby_id === 'number') {
          this.lobbyId = msg.lobby_id;
          if (msgType === 'registered_virtual_host') {
            this.sendCapProof(`lobby:${this.lobbyId}/sim/renderer`, {
              manifest: {
                mode: 'PERSISTENT',
                key: 'CONST',
                schema: { type: 'STRUCT', fields: { provider: 'STRING', active: 'BOOL' } },
                readOnly: true,
                description: 'Simulation frame renderer',
              },
              value: { provider: 'desktop_3d', active: true },
            });
          }
        }
        console.log('[ApiClient] Registered virtual host for lobby', this.lobbyId);
        break;

      case 'cap':
        if (typeof msg.message === 'string') {
          this.handleCapEnvelope(msg.message);
        }
        break;

      case 'world_state': {
        this.lobbyId = msg.lobby_id as number;
        const elements = (msg.elements || []) as VirtualElement[];
        const players = (msg.players || []) as VirtualPlayer[];
        this.worldState.setWorldState(elements, players);
        for (const ns of this.pendingStreams) {
          if (this.worldState.getPlayer(ns)) this.callbacks.onStartStream?.(ns);
        }
        this.pendingStreams.clear();
        break;
      }

      case 'element_added':
        if (msg.element) {
          this.worldState.addElement(msg.element as VirtualElement);
        }
        break;

      case 'element_updated':
        if (msg.element) {
          const el = msg.element as VirtualElement;
          this.worldState.updateElement(el.id, el);
        }
        break;

      case 'element_removed':
        if (typeof msg.element_id === 'number') {
          this.worldState.removeElement(msg.element_id);
        }
        break;

      case 'virtual_player_created':
        if (msg.player) {
          this.worldState.addPlayer(msg.player as VirtualPlayer);
        }
        break;

      case 'virtual_player_deleted':
        if (msg.namespace) {
          this.worldState.removePlayer(msg.namespace as string);
        }
        break;

      case 'player_state': {
        const namespace = msg.namespace as string;
        if (namespace) {
          if (typeof msg.camera_pan === 'number' && typeof msg.camera_tilt === 'number') {
            this.callbacks.onCameraPose?.(namespace, msg.camera_pan, msg.camera_tilt);
          }
          this.worldState.updatePlayer(namespace, {
            x: msg.x as number | undefined,
            y: msg.y as number | undefined,
            z: msg.z as number | undefined,
            yaw: msg.yaw as number | undefined,
          });
        }
        break;
      }

      case 'start_stream':
        if (typeof msg.robot === 'string') {
          if (this.worldState.getPlayer(msg.robot)) this.callbacks.onStartStream?.(msg.robot);
          else this.pendingStreams.add(msg.robot);
        }
        break;

      case 'stop_stream':
        if (typeof msg.robot === 'string') {
          this.pendingStreams.delete(msg.robot);
          this.callbacks.onStopStream?.(msg.robot);
        }
        break;

      case 'webrtc_answer':
        if (typeof msg.robot === 'string') {
          this.callbacks.onWebRTCAnswer?.({
            robot: msg.robot,
            sdp: msg.sdp as string | undefined,
            answer_type: (msg.answer_type as RTCSdpType) || 'answer',
            error: msg.error as string | undefined,
          });
        }
        break;

      case 'ack':
        if (typeof msg.msg_type === 'string' && typeof msg.element_id === 'number') {
          this.callbacks.onElementAck?.(msg.msg_type, msg.element_id);
        }
        break;

      case 'error':
        console.error('[ApiClient] Error:', msg.error);
        break;

      default:
        console.log('[ApiClient] Unhandled message type:', msgType);
    }
  }

  // WebRTC Hop 1 signaling
  sendWebRTCOffer(robot: string, sdp: string, offerType: string = 'offer') {
    this.send({
      type: 'webrtc_offer',
      robot,
      sdp,
      offer_type: offerType,
    });
  }

  // World element operations (mediated via unified capability goals!)
  addElement(element: Omit<VirtualElement, 'id'>, localId?: number) {
    if (this.lobbyId !== null) {
      this.sendCapGoal(
        `lobby:${this.lobbyId}/world/element/create`,
        element,
        (hash) => {
          if (localId !== undefined && localId < 0) {
            this.pendingLocalCreates.set(hash, localId);
          }
        },
      );
      return;
    }
    this.send({ type: 'add_element', ...element });
  }

  updateElement(id: number, updates: Partial<VirtualElement>) {
    if (this.lobbyId !== null) {
      this.sendCapGoal(`lobby:${this.lobbyId}/world/elements/${id}`, updates);
      return;
    }
    this.send({ type: 'update_element', element_id: id, ...updates });
  }

  removeElement(id: number) {
    if (this.lobbyId !== null) {
      this.sendCapGoal(`lobby:${this.lobbyId}/world/elements/${id}`, { tombstone: true });
      return;
    }
    this.send({ type: 'remove_element', element_id: id });
  }

  // Virtual player operations
  registerVirtualPlayers(players: Array<{ namespace: string; name: string; color: string }>) {
    this.send({
      type: 'register_virtual_players',
      players,
    });
  }

  // Player state updates
  updatePlayerState(namespace: string, x: number, y: number, z: number, yaw: number) {
    this.send({
      type: 'player_state',
      namespace,
      x,
      y,
      z,
      yaw,
    });
  }
}
