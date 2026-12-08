/**
 * 2D Top-Down Editor
 *
 * Canvas-based editor for placing and manipulating world elements.
 * Supports pan, zoom, wall creation, selection, dragging, corner resizing,
 * keyboard rotation (Q/E or [/]), Delete/Backspace removal, and note text editing.
 */

import { WorldState, VirtualElement, VirtualPlayer } from '../WorldState';

const GRID_SIZE = 1; // 1 meter grid
const ROTATE_STEP = Math.PI / 12; // 15 degrees
const HANDLE_HIT_PX = 10;
const COLORS = {
  background: '#0f172a',
  grid: '#1e293b',
  gridMajor: '#334155',
  wall: '#64748b',
  fruit: '#f59e0b',
  note: '#3b82f6',
  player: '#22c55e',
  selection: '#60a5fa',
  handle: '#f8fafc',
};

export type ElementChangeCallback = (
  action: 'add' | 'update' | 'remove',
  element: VirtualElement | Partial<VirtualElement>,
  id?: number
) => void;

type ResizeCorner = 'nw' | 'ne' | 'sw' | 'se';

export function parseNoteText(data?: string): string {
  if (!data) return '';
  try {
    const parsed = JSON.parse(data);
    if (typeof parsed?.text === 'string') return parsed.text;
  } catch {
    // Plain text fallback
  }
  return data;
}

export class Editor2D {
  private canvas: HTMLCanvasElement;
  private ctx: CanvasRenderingContext2D;
  private worldState: WorldState;
  private onElementChange: ElementChangeCallback | null = null;

  // View state
  private panX = 0;
  private panY = 0;
  private zoom = 1;

  // Interaction state
  private tool = 'select';
  private isDragging = false;
  private dragStart = { x: 0, y: 0 };
  private selectedElement: VirtualElement | null = null;
  private resizingCorner: ResizeCorner | null = null;
  private drawingElement: Partial<VirtualElement> | null = null;

  constructor(canvas: HTMLCanvasElement, worldState: WorldState) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d')!;
    this.worldState = worldState;

    this.setupEventListeners();
  }

  setOnElementChange(callback: ElementChangeCallback | null) {
    this.onElementChange = callback;
  }

  private setupEventListeners() {
    this.canvas.addEventListener('mousedown', this.onMouseDown.bind(this));
    this.canvas.addEventListener('mousemove', this.onMouseMove.bind(this));
    this.canvas.addEventListener('mouseup', this.onMouseUp.bind(this));
    this.canvas.addEventListener('dblclick', this.onDoubleClick.bind(this));
    this.canvas.addEventListener('wheel', this.onWheel.bind(this));
    this.canvas.addEventListener('contextmenu', (e) => e.preventDefault());
    window.addEventListener('keydown', this.onKeyDown.bind(this));
  }

  private onKeyDown(e: KeyboardEvent) {
    const tag = (document.activeElement?.tagName || '').toUpperCase();
    if (tag === 'INPUT' || tag === 'TEXTAREA') return;
    if (!this.selectedElement) return;

    if (e.key === 'Delete' || e.key === 'Backspace') {
      const id = this.selectedElement.id;
      const el = this.selectedElement;
      this.worldState.removeElement(id);
      if (this.onElementChange) {
        this.onElementChange('remove', el, id);
      }
      this.selectedElement = null;
      this.render();
      return;
    }

    // Rotate selected element with Q/E or [/]
    const key = e.key.toLowerCase();
    if (key === 'q' || key === '[' || key === 'e' || key === ']') {
      e.preventDefault();
      const delta = (key === 'q' || key === '[') ? ROTATE_STEP : -ROTATE_STEP;
      const newRot = (this.selectedElement.rotation || 0) + delta;
      this.selectedElement.rotation = newRot;
      this.worldState.updateElement(this.selectedElement.id, { rotation: newRot });
      if (this.onElementChange) {
        this.onElementChange('update', { rotation: newRot }, this.selectedElement.id);
      }
      this.render();
    }
  }

  private onDoubleClick(e: MouseEvent) {
    const worldPos = this.screenToWorld(e.offsetX, e.offsetY);
    const el = this.worldState.getElementAt(worldPos.x, worldPos.y);
    if (!el || el.element_type !== 'note') return;

    const currentText = parseNoteText(el.data);
    const nextText = prompt('Edit note text:', currentText);
    if (nextText === null) return;
    const data = JSON.stringify({ text: nextText.trim() });
    el.data = data;
    this.worldState.updateElement(el.id, { data });
    if (this.onElementChange) {
      this.onElementChange('update', { data }, el.id);
    }
    this.render();
  }

  setTool(tool: string) {
    this.tool = tool;
    this.selectedElement = null;
    this.resizingCorner = null;
    this.canvas.style.cursor = tool === 'select' ? 'default' : 'crosshair';
  }

  setZoom(zoom: number) {
    this.zoom = Math.max(0.1, Math.min(5, zoom));
    this.render();
  }

  resetView() {
    this.panX = 0;
    this.panY = 0;
    this.zoom = 1;
    this.render();
  }

  resize() {
    const rect = this.canvas.parentElement?.getBoundingClientRect();
    if (rect) {
      this.canvas.width = rect.width;
      this.canvas.height = rect.height;
      this.render();
    }
  }

  private screenToWorld(screenX: number, screenY: number): { x: number; y: number } {
    const centerX = this.canvas.width / 2;
    const centerY = this.canvas.height / 2;
    const scale = 50 * this.zoom;

    return {
      x: (screenX - centerX - this.panX) / scale,
      y: -(screenY - centerY - this.panY) / scale,
    };
  }

  private worldToScreen(worldX: number, worldY: number): { x: number; y: number } {
    const centerX = this.canvas.width / 2;
    const centerY = this.canvas.height / 2;
    const scale = 50 * this.zoom;

    return {
      x: centerX + this.panX + worldX * scale,
      y: centerY + this.panY - worldY * scale,
    };
  }

  private getWallHandlesScreen(el: VirtualElement): Record<ResizeCorner, { x: number; y: number }> {
    const hw = (el.width || 1) / 2;
    const hh = (el.height || 1) / 2;
    const cos = Math.cos(el.rotation || 0);
    const sin = Math.sin(el.rotation || 0);
    const toWorld = (lx: number, ly: number) => ({
      x: el.x + lx * cos - ly * sin,
      y: el.y + lx * sin + ly * cos,
    });
    const nw = toWorld(-hw, hh);
    const ne = toWorld(hw, hh);
    const sw = toWorld(-hw, -hh);
    const se = toWorld(hw, -hh);
    return {
      nw: this.worldToScreen(nw.x, nw.y),
      ne: this.worldToScreen(ne.x, ne.y),
      sw: this.worldToScreen(sw.x, sw.y),
      se: this.worldToScreen(se.x, se.y),
    };
  }

  private hitTestResizeHandle(screenX: number, screenY: number): ResizeCorner | null {
    if (!this.selectedElement || this.selectedElement.element_type !== 'wall') return null;
    const handles = this.getWallHandlesScreen(this.selectedElement);
    for (const corner of ['nw', 'ne', 'sw', 'se'] as ResizeCorner[]) {
      const h = handles[corner];
      if (Math.hypot(screenX - h.x, screenY - h.y) <= HANDLE_HIT_PX) {
        return corner;
      }
    }
    return null;
  }

  private onMouseDown(e: MouseEvent) {
    const worldPos = this.screenToWorld(e.offsetX, e.offsetY);

    // Right-click: start panning
    if (e.button === 2) {
      this.isDragging = true;
      this.dragStart = { x: e.offsetX - this.panX, y: e.offsetY - this.panY };
      return;
    }

    if (this.tool === 'select') {
      // Check resize handle on currently selected wall first
      const handle = this.hitTestResizeHandle(e.offsetX, e.offsetY);
      if (handle && this.selectedElement) {
        this.resizingCorner = handle;
        this.isDragging = true;
        this.dragStart = { x: worldPos.x, y: worldPos.y };
        return;
      }

      this.resizingCorner = null;
      this.selectedElement = this.worldState.getElementAt(worldPos.x, worldPos.y) || null;
      if (this.selectedElement) {
        this.isDragging = true;
        this.dragStart = { x: worldPos.x, y: worldPos.y };
      }
    } else if (this.tool === 'wall') {
      this.drawingElement = {
        element_type: 'wall',
        x: worldPos.x,
        y: worldPos.y,
        z: 0,
        width: 0,
        height: 0,
        depth: 2,
        rotation: 0,
      };
      this.isDragging = true;
      this.dragStart = { x: worldPos.x, y: worldPos.y };
    } else if (this.tool === 'fruit' || this.tool === 'note') {
      let data: string | undefined;
      if (this.tool === 'note') {
        const noteText = prompt('Enter note text:', 'Hello from the virtual world!');
        if (noteText === null) return;
        data = JSON.stringify({ text: noteText.trim() || 'Note' });
      }
      const element: VirtualElement = {
        id: this.worldState.generateLocalId(),
        element_type: this.tool,
        x: worldPos.x,
        y: worldPos.y,
        z: 0.5,
        width: 0.5,
        height: 0.5,
        rotation: 0,
        data,
      };
      this.worldState.addElement(element);
      if (this.onElementChange) {
        this.onElementChange('add', element);
      }
    }

    this.render();
  }

  private onMouseMove(e: MouseEvent) {
    if (!this.isDragging) {
      if (this.tool === 'select') {
        const handle = this.hitTestResizeHandle(e.offsetX, e.offsetY);
        this.canvas.style.cursor = handle ? 'nwse-resize' : 'default';
      }
      return;
    }

    // Panning
    if (e.buttons === 2) {
      this.panX = e.offsetX - this.dragStart.x;
      this.panY = e.offsetY - this.dragStart.y;
      this.render();
      return;
    }

    const worldPos = this.screenToWorld(e.offsetX, e.offsetY);

    // Resizing selected wall via corner handle
    if (this.tool === 'select' && this.selectedElement && this.resizingCorner) {
      const el = this.selectedElement;
      const cos = Math.cos(el.rotation || 0);
      const sin = Math.sin(el.rotation || 0);
      const dx = worldPos.x - el.x;
      const dy = worldPos.y - el.y;
      // Local coordinates of cursor relative to wall center
      const lx = dx * cos + dy * sin;
      const ly = -dx * sin + dy * cos;
      const newW = Math.max(0.25, Math.abs(lx) * 2);
      const newH = Math.max(0.25, Math.abs(ly) * 2);
      el.width = newW;
      el.height = newH;
      this.worldState.updateElement(el.id, { width: newW, height: newH });
      return;
    }

    // Dragging selected element
    if (this.tool === 'select' && this.selectedElement) {
      this.selectedElement.x = worldPos.x;
      this.selectedElement.y = worldPos.y;
      this.worldState.updateElement(this.selectedElement.id, {
        x: worldPos.x,
        y: worldPos.y,
      });
      return;
    }

    // Drawing wall
    if (this.tool === 'wall' && this.drawingElement) {
      const dx = worldPos.x - this.dragStart.x;
      const dy = worldPos.y - this.dragStart.y;
      this.drawingElement.width = Math.abs(dx);
      this.drawingElement.height = Math.abs(dy);
      this.drawingElement.x = this.dragStart.x + dx / 2;
      this.drawingElement.y = this.dragStart.y + dy / 2;
      this.render();
    }
  }

  private onMouseUp(_e: MouseEvent) {
    if (this.tool === 'select' && this.selectedElement && this.isDragging) {
      if (this.onElementChange) {
        if (this.resizingCorner) {
          this.onElementChange('update', {
            width: this.selectedElement.width,
            height: this.selectedElement.height,
          }, this.selectedElement.id);
        } else {
          this.onElementChange('update', {
            x: this.selectedElement.x,
            y: this.selectedElement.y,
          }, this.selectedElement.id);
        }
      }
    }

    if (this.tool === 'wall' && this.drawingElement && Math.max(this.drawingElement.width || 0, this.drawingElement.height || 0) > 0.1) {
      const element: VirtualElement = {
        id: this.worldState.generateLocalId(),
        element_type: 'wall',
        x: this.drawingElement.x!,
        y: this.drawingElement.y!,
        z: this.drawingElement.z || 0,
        width: Math.max(this.drawingElement.width || 0.25, 0.2),
        height: Math.max(this.drawingElement.height || 0.25, 0.2),
        depth: this.drawingElement.depth || 2,
        rotation: this.drawingElement.rotation || 0,
      };
      this.worldState.addElement(element);
      if (this.onElementChange) {
        this.onElementChange('add', element);
      }
    }

    this.isDragging = false;
    this.resizingCorner = null;
    this.drawingElement = null;
    this.render();
  }

  private onWheel(e: WheelEvent) {
    e.preventDefault();
    const delta = e.deltaY > 0 ? 0.9 : 1.1;
    this.zoom = Math.max(0.1, Math.min(5, this.zoom * delta));
    this.render();
  }

  render() {
    const { ctx, canvas } = this;
    const width = canvas.width;
    const height = canvas.height;

    ctx.fillStyle = COLORS.background;
    ctx.fillRect(0, 0, width, height);

    this.drawGrid();

    for (const element of this.worldState.elements) {
      this.drawElement(element, element === this.selectedElement);
    }

    if (this.drawingElement) {
      this.drawElement(this.drawingElement as VirtualElement, false, 0.5);
    }

    for (const player of this.worldState.players) {
      this.drawPlayer(player);
    }

    // Origin marker
    const origin = this.worldToScreen(0, 0);
    ctx.strokeStyle = '#ef4444';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(origin.x - 10, origin.y);
    ctx.lineTo(origin.x + 10, origin.y);
    ctx.moveTo(origin.x, origin.y - 10);
    ctx.lineTo(origin.x, origin.y + 10);
    ctx.stroke();
  }

  private drawGrid() {
    const { ctx, canvas } = this;
    const scale = 50 * this.zoom;
    const gridSpacing = GRID_SIZE * scale;

    const offsetX = (canvas.width / 2 + this.panX) % gridSpacing;
    const offsetY = (canvas.height / 2 + this.panY) % gridSpacing;

    ctx.strokeStyle = COLORS.grid;
    ctx.lineWidth = 1;

    for (let x = offsetX; x < canvas.width; x += gridSpacing) {
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, canvas.height);
      ctx.stroke();
    }

    for (let y = offsetY; y < canvas.height; y += gridSpacing) {
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(canvas.width, y);
      ctx.stroke();
    }
  }

  private drawElement(element: VirtualElement, selected: boolean, alpha = 1) {
    const { ctx } = this;
    const pos = this.worldToScreen(element.x, element.y);
    const scale = 50 * this.zoom;

    const w = (element.width || 1) * scale;
    const h = (element.height || 1) * scale;

    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.translate(pos.x, pos.y);
    ctx.rotate(-(element.rotation || 0));

    switch (element.element_type) {
      case 'wall':
        ctx.fillStyle = COLORS.wall;
        break;
      case 'fruit':
        ctx.fillStyle = COLORS.fruit;
        break;
      case 'note':
        ctx.fillStyle = COLORS.note;
        break;
      default:
        ctx.fillStyle = '#888888';
    }

    if (element.element_type === 'wall') {
      ctx.fillRect(-w / 2, -h / 2, w, h);
    } else {
      ctx.beginPath();
      ctx.arc(0, 0, scale * 0.3, 0, Math.PI * 2);
      ctx.fill();
    }

    if (selected) {
      ctx.strokeStyle = COLORS.selection;
      ctx.lineWidth = 3;
      if (element.element_type === 'wall') {
        ctx.strokeRect(-w / 2 - 2, -h / 2 - 2, w + 4, h + 4);
        // Corner resize handles
        ctx.fillStyle = COLORS.handle;
        const hs = 6;
        for (const [cx, cy] of [[-w / 2, -h / 2], [w / 2, -h / 2], [-w / 2, h / 2], [w / 2, h / 2]]) {
          ctx.fillRect(cx - hs / 2, cy - hs / 2, hs, hs);
          ctx.strokeRect(cx - hs / 2, cy - hs / 2, hs, hs);
        }
      } else {
        ctx.beginPath();
        ctx.arc(0, 0, scale * 0.35, 0, Math.PI * 2);
        ctx.stroke();
      }
    }

    ctx.restore();

    // Draw note label upright above note elements
    if (element.element_type === 'note') {
      const noteText = parseNoteText(element.data);
      if (noteText) {
        const preview = noteText.length > 22 ? `${noteText.slice(0, 20)}…` : noteText;
        ctx.save();
        ctx.fillStyle = '#bfdbfe';
        ctx.font = '11px sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText(preview, pos.x, pos.y - scale * 0.38 - 4);
        ctx.restore();
      }
    }
  }

  private drawPlayer(player: VirtualPlayer) {
    const { ctx } = this;
    const pos = this.worldToScreen(player.x, player.y);
    const scale = 50 * this.zoom;
    const size = scale * 0.5;

    ctx.save();
    ctx.translate(pos.x, pos.y);
    ctx.rotate(-player.yaw);

    ctx.fillStyle = player.color;
    ctx.fillRect(-size / 2, -size / 2, size, size);

    ctx.fillStyle = '#ffffff';
    ctx.beginPath();
    ctx.moveTo(size / 2, 0);
    ctx.lineTo(0, -size / 4);
    ctx.lineTo(0, size / 4);
    ctx.closePath();
    ctx.fill();

    ctx.fillStyle = '#ffffff';
    ctx.font = '12px sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText(player.name, 0, -size / 2 - 8);

    ctx.restore();
  }
}
