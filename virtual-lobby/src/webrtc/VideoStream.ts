/**
 * WebRTC Hop 1 Video Stream (Desktop Virtual Lobby -> API SFU)
 *
 * Captures a player's first-person 3D canvas and streams it to the API server
 * over Hop 1 WebRTC. Matches `handle_forwarder_offer` in `api/app/main.py`:
 *   - Sends video track from `canvas.captureStream(fps)`
 *   - Opens `telemetry` DataChannel (also guarantees SCTP m-line in SDP offer)
 *   - Listens on `pc.ondatachannel` for the server-created `control` channel
 *     carrying joystick commands (`{ type: "joy", axes: [...] }`)
 *   - Listens on `pc.ondatachannel` for the server-created `cap` channel
 *     carrying capability protocol goal/proof envelopes (shared/capability.proto)
 */

export interface VideoStreamCallbacks {
  onControlInput?: (data: any) => void;
  onCapOpen?: () => void;
  onCapGoal?: (wire: string, parsed: any, goalHash: string) => void;
  onStateChange?: (state: RTCPeerConnectionState) => void;
}

async function sha256Hex(str: string): Promise<string> {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(str));
  return Array.from(new Uint8Array(buf))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

export class VideoStream {
  public readonly namespace: string;
  public readonly canvas: HTMLCanvasElement;
  private pc: RTCPeerConnection | null = null;
  private telemetryChannel: RTCDataChannel | null = null;
  private controlChannel: RTCDataChannel | null = null;
  private capChannel: RTCDataChannel | null = null;
  private capHeads: Map<string, string> = new Map();
  private capSendQueue: Promise<void> = Promise.resolve();
  private stream: MediaStream | null = null;
  private callbacks: VideoStreamCallbacks;
  private fps: number;

  constructor(
    namespace: string,
    canvas: HTMLCanvasElement,
    callbacks: VideoStreamCallbacks = {},
    fps = 20,
  ) {
    this.namespace = namespace;
    this.canvas = canvas;
    this.callbacks = callbacks;
    this.fps = fps;
  }

  async createOffer(iceServers: RTCIceServer[] = []): Promise<RTCSessionDescriptionInit> {
    this.pc = new RTCPeerConnection({ iceServers });

    this.pc.onconnectionstatechange = () => {
      if (!this.pc) return;
      const state = this.pc.connectionState;
      console.log(`[VideoStream:${this.namespace}] connectionState=${state}`);
      this.callbacks.onStateChange?.(state);
    };

    // Server creates the 'control' and 'cap' data channels on its side in handle_forwarder_offer
    this.pc.ondatachannel = (event) => {
      const ch = event.channel;
      console.log(`[VideoStream:${this.namespace}] received datachannel '${ch.label}'`);
      if (ch.label === 'control') {
        this.controlChannel = ch;
        ch.onmessage = (msgEvent) => {
          try {
            const data = JSON.parse(msgEvent.data);
            this.callbacks.onControlInput?.(data);
          } catch (e) {
            console.error(`[VideoStream:${this.namespace}] Failed to parse control message:`, e);
          }
        };
        ch.onclose = () => {
          if (this.controlChannel === ch) {
            this.controlChannel = null;
          }
        };
      } else if (ch.label === 'cap') {
        this.capChannel = ch;
        ch.onopen = () => {
          console.log(`[VideoStream:${this.namespace}] cap channel open`);
          this.callbacks.onCapOpen?.();
        };
        ch.onmessage = async (msgEvent) => {
          const wire = String(msgEvent.data);
          try {
            const parsed = JSON.parse(wire);
            if (parsed?.verb === 'goal') {
              const goalHash = await sha256Hex(wire);
              this.callbacks.onCapGoal?.(wire, parsed, goalHash);
            }
          } catch (e) {
            console.error(`[VideoStream:${this.namespace}] Failed to parse cap message:`, e);
          }
        };
        ch.onclose = () => {
          if (this.capChannel === ch) {
            this.capChannel = null;
          }
        };
        if (ch.readyState === 'open') {
          this.callbacks.onCapOpen?.();
        }
      }
    };

    // Capture canvas stream and add video track
    this.stream = this.canvas.captureStream(this.fps);
    for (const track of this.stream.getVideoTracks()) {
      this.pc.addTrack(track, this.stream);
    }

    // Create telemetry data channel (producer -> API -> browser)
    // This also ensures an SCTP application m-line is present in the SDP offer.
    this.telemetryChannel = this.pc.createDataChannel('telemetry', {
      ordered: false,
    });

    const offer = await this.pc.createOffer();
    await this.pc.setLocalDescription(offer);

    // Wait for ICE gathering with a short timeout so unreachable STUN servers never hang
    await new Promise<void>((resolve) => {
      if (!this.pc || this.pc.iceGatheringState === 'complete') {
        resolve();
        return;
      }
      const timer = window.setTimeout(() => resolve(), 1500);
      this.pc.onicegatheringstatechange = () => {
        if (!this.pc || this.pc.iceGatheringState === 'complete') {
          window.clearTimeout(timer);
          resolve();
        }
      };
    });

    if (!this.pc?.localDescription) {
      throw new Error('Failed to create local SDP offer');
    }
    return this.pc.localDescription;
  }

  async setAnswer(answer: RTCSessionDescriptionInit): Promise<void> {
    if (!this.pc) throw new Error('No peer connection');
    await this.pc.setRemoteDescription(answer);
  }

  sendTelemetry(data: Record<string, unknown>) {
    if (this.telemetryChannel && this.telemetryChannel.readyState === 'open') {
      try {
        this.telemetryChannel.send(JSON.stringify(data));
      } catch {
        // Ignore transient send errors while closing
      }
    }
  }

  /** Emit a chained capability proof envelope over the Hop 1 'cap' channel. */
  sendCapProof(suffix: string, body: Record<string, unknown>) {
    const path = `bot:${this.namespace}/${suffix}`;
    this.capSendQueue = this.capSendQueue.then(async () => {
      if (!this.capChannel || this.capChannel.readyState !== 'open') return;
      const prev = this.capHeads.get(path) || '';
      const wire = JSON.stringify({ path, verb: 'proof', body, prev });
      const hash = await sha256Hex(wire);
      this.capHeads.set(path, hash);
      if (this.capChannel && this.capChannel.readyState === 'open') {
        this.capChannel.send(wire);
      }
    }).catch((err) => {
      console.warn(`[VideoStream:${this.namespace}] cap proof send failed:`, err);
    });
  }

  close() {
    if (this.stream) {
      for (const track of this.stream.getTracks()) {
        track.stop();
      }
      this.stream = null;
    }

    if (this.telemetryChannel) {
      try { this.telemetryChannel.close(); } catch {}
      this.telemetryChannel = null;
    }

    if (this.controlChannel) {
      try { this.controlChannel.close(); } catch {}
      this.controlChannel = null;
    }

    if (this.capChannel) {
      try { this.capChannel.close(); } catch {}
      this.capChannel = null;
    }

    if (this.pc) {
      try { this.pc.close(); } catch {}
      this.pc = null;
    }
  }
}
