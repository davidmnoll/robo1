/**
 * Desktop Virtual Lobby Physics & Simulation Loop
 *
 * Integrates joystick commands for virtual players with oriented-wall collision
 * detection, fruit pickup + scoring, and note proximity reading, matching the
 * API server's VirtualWorld convention:
 *   +X right, +Y up, yaw=0 faces +X, +yaw is CCW (turn left).
 *   axes[1] = forward (+1) / backward (-1)
 *   axes[3] = turn left (+1) / right (-1)
 */

import { WorldState, VirtualElement } from './WorldState';
import { parseNoteText } from './editor/Editor2D';

const MOVE_SPEED = 3.0;     // meters / sec at full stick
const TURN_SPEED = 2.4;     // radians / sec at full stick
const PLAYER_RADIUS = 0.3;  // collision radius against walls
const FRUIT_PICKUP_DIST = 0.75;
const NOTE_READ_DIST = 1.3;
const CMD_TIMEOUT_MS = 600; // auto-stop if no joy messages arrive
const PERSIST_INTERVAL_MS = 200;

interface PlayerMotion {
  lin: number;
  ang: number;
  lastCmdTime: number;
  dirty: boolean;
  lastPersistTime: number;
}

export type PersistStateCallback = (
  namespace: string,
  x: number,
  y: number,
  z: number,
  yaw: number,
) => void;

export type FruitCollectedCallback = (
  namespace: string,
  elementId: number,
  newScore: number,
) => void;

export type NearbyNoteChangedCallback = (
  namespace: string,
  text: string | null,
  elementId: number | null,
) => void;

export class Simulation {
  private worldState: WorldState;
  private motions: Map<string, PlayerMotion> = new Map();
  private scores: Map<string, number> = new Map();
  private nearbyNotes: Map<string, string | null> = new Map();
  private onPersist: PersistStateCallback | null = null;
  private onFruitCollected: FruitCollectedCallback | null = null;
  private onNearbyNoteChanged: NearbyNoteChangedCallback | null = null;

  constructor(worldState: WorldState) {
    this.worldState = worldState;
  }

  setPersistCallback(cb: PersistStateCallback | null) {
    this.onPersist = cb;
  }

  setFruitCollectedCallback(cb: FruitCollectedCallback | null) {
    this.onFruitCollected = cb;
  }

  setNearbyNoteChangedCallback(cb: NearbyNoteChangedCallback | null) {
    this.onNearbyNoteChanged = cb;
  }

  setCommandFromJoy(namespace: string, axes: number[]) {
    const lin = clamp(axes[1] ?? 0, -1, 1);
    const ang = clamp(axes[3] ?? 0, -1, 1);
    const now = performance.now();
    let m = this.motions.get(namespace);
    if (!m) {
      m = { lin: 0, ang: 0, lastCmdTime: now, dirty: false, lastPersistTime: 0 };
      this.motions.set(namespace, m);
    }
    m.lin = lin;
    m.ang = ang;
    m.lastCmdTime = now;
  }

  stopPlayer(namespace: string, persistNow = true) {
    const m = this.motions.get(namespace);
    if (m) {
      m.lin = 0;
      m.ang = 0;
    }
    if (persistNow) {
      this.persistPlayer(namespace);
    }
  }

  removePlayer(namespace: string) {
    this.motions.delete(namespace);
    this.scores.delete(namespace);
    this.nearbyNotes.delete(namespace);
  }

  getPlayerVelocity(namespace: string): { linear: number; angular: number } {
    const m = this.motions.get(namespace);
    if (!m) return { linear: 0, angular: 0 };
    return { linear: m.lin * MOVE_SPEED, angular: m.ang * TURN_SPEED };
  }

  getPlayerScore(namespace: string): number {
    return this.scores.get(namespace) ?? 0;
  }

  getNearbyNote(namespace: string): string | null {
    return this.nearbyNotes.get(namespace) ?? null;
  }

  /** Actively collect the nearest fruit within `maxDist` (triggered by game/collect capability). */
  collectNearestFruit(namespace: string, maxDist = 1.8): { elementId: number; newScore: number } | null {
    const player = this.worldState.getPlayer(namespace);
    if (!player) return null;

    let bestEl: VirtualElement | null = null;
    let bestDist = maxDist;
    for (const el of this.worldState.elements) {
      if (el.element_type !== 'fruit') continue;
      const d = Math.hypot(el.x - player.x, el.y - player.y);
      if (d <= bestDist) {
        bestDist = d;
        bestEl = el;
      }
    }
    if (!bestEl) return null;

    const newScore = (this.scores.get(namespace) ?? 0) + 1;
    this.scores.set(namespace, newScore);
    this.worldState.removeElement(bestEl.id);
    this.onFruitCollected?.(namespace, bestEl.id, newScore);
    return { elementId: bestEl.id, newScore };
  }

  /** Step simulation by dt seconds. Returns true if any player pose changed. */
  step(dt: number): boolean {
    if (dt <= 0 || dt > 0.25) return false;
    const now = performance.now();
    let anyMoved = false;

    for (const player of this.worldState.players) {
      const m = this.motions.get(player.namespace);
      let moved = false;

      if (m) {
        if ((m.lin !== 0 || m.ang !== 0) && now - m.lastCmdTime > CMD_TIMEOUT_MS) {
          m.lin = 0;
          m.ang = 0;
        }

        if (Math.abs(m.ang) > 1e-4) {
          let yaw = player.yaw + m.ang * TURN_SPEED * dt;
          yaw = ((yaw + Math.PI) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI) - Math.PI;
          player.yaw = yaw;
          moved = true;
        }

        if (Math.abs(m.lin) > 1e-4) {
          const stepDist = m.lin * MOVE_SPEED * dt;
          const nx = player.x + Math.cos(player.yaw) * stepDist;
          const ny = player.y + Math.sin(player.yaw) * stepDist;

          if (!this.isBlocked(nx, ny)) {
            player.x = nx;
            player.y = ny;
            moved = true;
          } else if (!this.isBlocked(nx, player.y)) {
            player.x = nx;
            moved = true;
          } else if (!this.isBlocked(player.x, ny)) {
            player.y = ny;
            moved = true;
          }
        }

        if (moved) {
          anyMoved = true;
          m.dirty = true;
        }

        if (m.dirty && (now - m.lastPersistTime >= PERSIST_INTERVAL_MS || !moved)) {
          m.dirty = false;
          m.lastPersistTime = now;
          this.persistPlayer(player.namespace);
        }
      }

      // Check fruit pickups and nearby notes
      this.checkInteractions(player.namespace, player.x, player.y);
    }

    return anyMoved;
  }

  private checkInteractions(namespace: string, px: number, py: number) {
    let closestNoteText: string | null = null;
    let closestNoteId: number | null = null;
    let closestNoteDist = NOTE_READ_DIST;
    const collectedFruitIds: number[] = [];

    for (const el of this.worldState.elements) {
      if (el.element_type === 'wall') continue;
      const d = Math.hypot(el.x - px, el.y - py);
      if (el.element_type === 'fruit' && d <= FRUIT_PICKUP_DIST) {
        collectedFruitIds.push(el.id);
      } else if (el.element_type === 'note' && d <= closestNoteDist) {
        const txt = parseNoteText(el.data);
        if (txt) {
          closestNoteDist = d;
          closestNoteText = txt;
          closestNoteId = el.id;
        }
      }
    }

    const prevNote = this.nearbyNotes.get(namespace) ?? null;
    if (closestNoteText !== prevNote) {
      this.nearbyNotes.set(namespace, closestNoteText);
      this.onNearbyNoteChanged?.(namespace, closestNoteText, closestNoteId);
    }

    for (const fid of collectedFruitIds) {
      const nextScore = (this.scores.get(namespace) ?? 0) + 1;
      this.scores.set(namespace, nextScore);
      this.worldState.removeElement(fid);
      this.onFruitCollected?.(namespace, fid, nextScore);
    }
  }

  private persistPlayer(namespace: string) {
    if (!this.onPersist) return;
    const p = this.worldState.getPlayer(namespace);
    if (!p) return;
    this.onPersist(p.namespace, p.x, p.y, p.z, p.yaw);
  }

  private isBlocked(x: number, y: number): boolean {
    for (const el of this.worldState.elements) {
      if (el.element_type !== 'wall') continue;
      if (wallContains(el, x, y, PLAYER_RADIUS)) {
        return true;
      }
    }
    return false;
  }
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

function wallContains(wall: VirtualElement, px: number, py: number, pad: number): boolean {
  const hw = Math.max(wall.width || 1, 0.05) / 2;
  const hh = Math.max(wall.height || 1, 0.05) / 2;
  const dx = px - wall.x;
  const dy = py - wall.y;
  const cos = Math.cos(wall.rotation || 0);
  const sin = Math.sin(wall.rotation || 0);
  const lx = dx * cos + dy * sin;
  const ly = -dx * sin + dy * cos;
  return Math.abs(lx) <= hw + pad && Math.abs(ly) <= hh + pad;
}
