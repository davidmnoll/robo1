/**
 * Lobby-Private Visual Stream, Capability Topic & UI Control Patchbay Editor
 *
 * Embedded inside the Lobby Editor UI (`#view-lobby-manage`):
 * - Surfaces available bot media ports AND declared capability manifest topic inputs/outputs
 * - Supports port metadata: required (`*`), optional, single vs enumerable (`[]` multi-wire fan-in)
 * - Supports Audio Mixer/Combiner (enumerable `audio_in[]` combining 2+ audio streams),
 *   Video Compositor (enumerable `video_in[]`), and custom Icon UI Controls (`button`/`toggle`/`slider`/`dpad`)
 *   that wire directly into bot topic input streams and render live in the Teleop HUD
 * - Default template mirrors the current standard teleop stream
 * - Persists privately via GET/PUT /api/lobbies/{id}/media-graph (never published to global Capability Broker)
 */

const PORT_COLORS = {
  video: '#60a5fa',
  audio: '#4ade80',
  data: '#c084fc',
};

const NODE_ACCENTS = {
  bot: '#38bdf8',
  compositor: '#f59e0b',
  audio_mixer: '#22c55e',
  audio_selector: '#22c55e',
  ui_control: '#ec4899',
  user_sink: '#a78bfa',
};

const UI_ICONS = ['⚡', '🔊', '🔇', '🔦', '📸', '🦾', '🛑', '🚪', '🧭', '🎯', '🎵', '📡'];

function esc(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

export class LobbyMediaGraphEditor {
  constructor(rootEl, { authFetch, apiBase, onSaved }) {
    this.rootEl = rootEl;
    this.authFetch = authFetch;
    this.apiBase = apiBase;
    this.onSaved = typeof onSaved === 'function' ? onSaved : null;
    this.lobbyId = null;
    this.bots = [];
    this.graph = { nodes: [], edges: [] };
    this.resolvedRoutes = {};
    this.pendingWire = null; // { from_node, from_port, kind, startX, startY, curX, curY }
    this.dragState = null;
    this._nodeCounter = 1;
    this._selectedIcon = UI_ICONS[0];
    this._buildShell();
  }

  _buildShell() {
    this.rootEl.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;flex-wrap:wrap;margin-bottom:0.55rem;">
        <div style="display:flex;align-items:center;gap:0.4rem;flex-wrap:wrap;">
          <button type="button" data-act="toggle-ui-builder" class="secondary" style="padding:0.32rem 0.65rem;font-size:0.78rem;">+ UI Control</button>
          <button type="button" data-act="add-amix" class="secondary" style="padding:0.32rem 0.65rem;font-size:0.78rem;">+ Audio Mixer</button>
          <button type="button" data-act="add-comp" class="secondary" style="padding:0.32rem 0.65rem;font-size:0.78rem;">+ Video Compositor</button>
          <button type="button" data-act="auto-layout" class="ghost" style="padding:0.32rem 0.55rem;font-size:0.76rem;">Auto-Layout</button>
          <button type="button" data-act="reset-template" class="ghost" style="padding:0.32rem 0.55rem;font-size:0.76rem;" title="Restore current default teleop stream template">Reset Template</button>
        </div>
        <div style="display:flex;align-items:center;gap:0.45rem;flex-wrap:wrap;">
          <span style="font-size:0.72rem;padding:0.15rem 0.5rem;border-radius:999px;background:rgba(148,163,184,0.14);border:1px solid rgba(148,163,184,0.3);color:#cbd5e1;">🔒 Station-Private (unpublished)</span>
          <button type="button" data-act="save" style="padding:0.35rem 0.85rem;font-size:0.8rem;">Save &amp; Apply Graph</button>
        </div>
      </div>

      <!-- Collapsible Icon UI Control Builder -->
      <div data-el="ui-builder" hidden style="display:none;margin-bottom:0.55rem;padding:0.65rem 0.75rem;border-radius:10px;background:rgba(236,72,153,0.08);border:1px solid rgba(236,72,153,0.35);gap:0.5rem;">
        <div style="display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap;">
          <strong style="font-size:0.78rem;color:#f9a8d4;">New Teleop UI Control</strong>
          <select data-el="ui-widget" style="margin:0;padding:0.25rem 0.45rem;font-size:0.76rem;width:auto;">
            <option value="button">Button (Trigger)</option>
            <option value="toggle">Toggle (On/Off)</option>
            <option value="slider">Slider (0..1)</option>
            <option value="dpad">D-Pad</option>
          </select>
          <input data-el="ui-label" type="text" placeholder="Label (e.g. Flashlight, Mute, Collect)" style="margin:0;padding:0.25rem 0.5rem;font-size:0.76rem;min-width:190px;flex:1;" />
          <button type="button" data-act="create-ui-node" style="padding:0.28rem 0.7rem;font-size:0.76rem;">Add to Canvas</button>
        </div>
        <div data-el="ui-icon-palette" style="display:flex;align-items:center;gap:0.3rem;flex-wrap:wrap;margin-top:0.35rem;">
          <span class="hint" style="font-size:0.72rem;margin-right:0.2rem;">Icon:</span>
          ${UI_ICONS.map(
            (ic, i) =>
              `<button type="button" data-icon="${ic}" class="ghost" style="padding:0.18rem 0.42rem;font-size:0.9rem;border-radius:6px;border:1px solid ${
                i === 0 ? '#ec4899' : 'rgba(148,163,184,0.25)'
              };background:${i === 0 ? 'rgba(236,72,153,0.22)' : 'transparent'};">${ic}</button>`,
          ).join('')}
        </div>
      </div>

      <div style="display:flex;align-items:center;gap:0.7rem;flex-wrap:wrap;font-size:0.73rem;margin-bottom:0.45rem;color:#94a3b8;">
        <span><span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${PORT_COLORS.video};margin-right:4px;"></span>Video</span>
        <span><span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${PORT_COLORS.audio};margin-right:4px;"></span>Audio</span>
        <span><span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:${PORT_COLORS.data};margin-right:4px;"></span>Topic / UI Control</span>
        <span><strong style="color:#fbbf24;">*</strong> Required</span>
        <span><code style="font-size:0.7rem;color:#93c5fd;">[]</code> Multi-wire (enumerable)</span>
        <span>• Click output dot → input dot to connect • Click wire to remove</span>
      </div>

      <div data-el="stage" style="position:relative;width:100%;height:460px;overflow:auto;border-radius:10px;background:radial-gradient(circle, rgba(148,163,184,0.14) 1px, transparent 1px) 0 0 / 20px 20px, #020617;border:1px solid rgba(148,163,184,0.28);user-select:none;">
        <div data-el="canvas" style="position:relative;width:1040px;height:660px;">
          <svg data-el="svg" width="1040" height="660" style="position:absolute;inset:0;pointer-events:auto;overflow:visible;"></svg>
          <div data-el="nodes" style="position:absolute;inset:0;pointer-events:none;"></div>
        </div>
      </div>

      <div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;flex-wrap:wrap;margin-top:0.5rem;">
        <span data-el="status" class="hint" style="font-size:0.78rem;"></span>
        <span data-el="routes" class="hint" style="font-size:0.76rem;color:#86efac;"></span>
      </div>
    `;

    this.stageEl = this.rootEl.querySelector('[data-el="stage"]');
    this.canvasEl = this.rootEl.querySelector('[data-el="canvas"]');
    this.svgEl = this.rootEl.querySelector('[data-el="svg"]');
    this.nodesEl = this.rootEl.querySelector('[data-el="nodes"]');
    this.statusEl = this.rootEl.querySelector('[data-el="status"]');
    this.routesEl = this.rootEl.querySelector('[data-el="routes"]');
    this.uiBuilderEl = this.rootEl.querySelector('[data-el="ui-builder"]');
    this.uiWidgetEl = this.rootEl.querySelector('[data-el="ui-widget"]');
    this.uiLabelEl = this.rootEl.querySelector('[data-el="ui-label"]');

    this.rootEl.querySelector('[data-act="toggle-ui-builder"]').addEventListener('click', () => {
      const open = this.uiBuilderEl.hidden;
      this.uiBuilderEl.hidden = !open;
      this.uiBuilderEl.style.display = open ? 'grid' : 'none';
      if (open && this.uiLabelEl) this.uiLabelEl.focus();
    });

    this.rootEl.querySelectorAll('[data-icon]').forEach((btn) => {
      btn.addEventListener('click', () => {
        this._selectedIcon = btn.dataset.icon;
        this.rootEl.querySelectorAll('[data-icon]').forEach((b) => {
          const active = b.dataset.icon === this._selectedIcon;
          b.style.borderColor = active ? '#ec4899' : 'rgba(148,163,184,0.25)';
          b.style.background = active ? 'rgba(236,72,153,0.22)' : 'transparent';
        });
      });
    });

    this.rootEl.querySelector('[data-act="create-ui-node"]').addEventListener('click', () => {
      const widget = this.uiWidgetEl ? this.uiWidgetEl.value : 'button';
      const label = (this.uiLabelEl && this.uiLabelEl.value.trim()) || `${this._selectedIcon} ${widget}`;
      this.addUiControlNode({ widget, icon: this._selectedIcon, label });
      if (this.uiLabelEl) this.uiLabelEl.value = '';
    });

    this.rootEl.querySelector('[data-act="add-amix"]').addEventListener('click', () => this.addAudioMixerNode());
    this.rootEl.querySelector('[data-act="add-comp"]').addEventListener('click', () => this.addCompositorNode());
    this.rootEl.querySelector('[data-act="auto-layout"]').addEventListener('click', () => this.autoLayout());
    this.rootEl.querySelector('[data-act="reset-template"]').addEventListener('click', () => this.resetToDefaultTemplate());
    this.rootEl.querySelector('[data-act="save"]').addEventListener('click', () => this.save());

    this.canvasEl.addEventListener('pointermove', (e) => this._onCanvasPointerMove(e));
    window.addEventListener('pointerup', () => this._onPointerUp());
    this.canvasEl.addEventListener('click', (e) => {
      if (e.target === this.canvasEl || e.target === this.svgEl) {
        if (this.pendingWire) {
          this.pendingWire = null;
          this.setStatus('Connection cancelled.');
          this._renderWires();
        }
      }
    });
  }

  setStatus(msg, isErr = false) {
    if (!this.statusEl) return;
    this.statusEl.textContent = msg;
    this.statusEl.style.color = isErr ? '#fca5a5' : '';
  }

  _renderRoutesSummary() {
    if (!this.routesEl) return;
    const r = this.resolvedRoutes || {};
    const bits = [];
    if (r.user_video_route) {
      const v = r.user_video_route;
      bits.push(
        v.type === 'compositor'
          ? `Video ← Compositor (${v.node_id})`
          : `Video ← ${v.bot_namespace}.${v.port}`,
      );
    }
    if (r.user_audio_route) {
      const a = r.user_audio_route;
      bits.push(
        a.type === 'audio_mixer'
          ? `Audio ← Mixer (${a.mode || 'mix'})`
          : `Audio ← ${a.bot_namespace}.${a.port}`,
      );
    }
    const uiCnt = (r.ui_controls || []).length;
    if (uiCnt) {
      bits.push(`${uiCnt} UI Control${uiCnt === 1 ? '' : 's'}`);
    }
    if ((r.warnings || []).length) {
      bits.push(`⚠ ${r.warnings[0]}`);
    }
    this.routesEl.textContent = bits.join('  •  ');
  }

  async load(lobbyId, { defaultTemplate = false } = {}) {
    this.lobbyId = lobbyId;
    this.pendingWire = null;
    this.setStatus(defaultTemplate ? 'Restoring default teleop stream template...' : 'Loading station stream & UI graph...');
    try {
      const q = defaultTemplate ? '?default_template=true' : '';
      const resp = await this.authFetch(`${this.apiBase()}/lobbies/${lobbyId}/media-graph${q}`);
      if (!resp.ok) throw new Error(await resp.text());
      const data = await resp.json();
      this.bots = data.bots || [];
      this.graph = data.graph || { nodes: [], edges: [] };
      this.resolvedRoutes = data.resolved_routes || {};
      this._renderAll();
      this._renderRoutesSummary();
      this.setStatus(
        defaultTemplate
          ? 'Loaded default stream template — click "Save & Apply Graph" to persist.'
          : `Loaded ${this.graph.nodes.length} node(s), ${this.graph.edges.length} wire(s).`,
      );
    } catch (err) {
      this.setStatus(`Load failed: ${err.message}`, true);
    }
  }

  resetToDefaultTemplate() {
    if (!this.lobbyId) return;
    this.load(this.lobbyId, { defaultTemplate: true });
  }

  addUiControlNode({ widget = 'button', icon = '⚡', label = 'Action' } = {}) {
    const id = `ui_${Date.now().toString(36).slice(-4)}_${this._nodeCounter++}`;
    this.graph.nodes.push({
      id,
      type: 'ui_control',
      label,
      bot_namespace: '',
      x: 24,
      y: 36 + ((this.graph.nodes.filter((n) => n.type === 'ui_control').length * 135) % 420),
      inputs: [],
      outputs: [{ id: 'ui/out', label: 'UI Input Stream', kind: 'data', required: false, cardinality: 'single' }],
      config: { widget, icon, min: 0.0, max: 1.0, step: 0.1 },
    });
    this._renderAll();
    this.setStatus(`Added UI Control "${icon} ${label}" — wire its output to any bot topic input stream.`);
  }

  addAudioMixerNode() {
    const id = `amix_${Date.now().toString(36).slice(-4)}_${this._nodeCounter++}`;
    this.graph.nodes.push({
      id,
      type: 'audio_mixer',
      label: 'Audio Mixer',
      bot_namespace: '',
      x: 490,
      y: 250 + ((this.graph.nodes.length * 30) % 180),
      inputs: [
        {
          id: 'audio_in',
          label: 'Audio Streams',
          kind: 'audio',
          required: false,
          cardinality: 'enumerable',
          min_inputs: 1,
          max_inputs: 8,
        },
      ],
      outputs: [{ id: 'audio/out', label: 'Mixed Audio', kind: 'audio', required: false, cardinality: 'single' }],
      config: { mode: 'mix', selected_input: '' },
    });
    this._renderAll();
    this.setStatus('Added Audio Mixer — wire multiple audio streams into its enumerable Audio Streams [] port.');
  }

  addCompositorNode() {
    const id = `comp_${Date.now().toString(36).slice(-4)}_${this._nodeCounter++}`;
    this.graph.nodes.push({
      id,
      type: 'compositor',
      label: 'Video Compositor',
      bot_namespace: '',
      x: 490,
      y: 45 + ((this.graph.nodes.length * 30) % 180),
      inputs: [
        {
          id: 'video_in',
          label: 'Video Inputs',
          kind: 'video',
          required: true,
          cardinality: 'enumerable',
          min_inputs: 1,
          max_inputs: 4,
        },
      ],
      outputs: [{ id: 'video/out', label: 'Composed Video', kind: 'video', required: false, cardinality: 'single' }],
      config: { layout: 'side_by_side' },
    });
    this._renderAll();
    this.setStatus('Added Video Compositor — wire 1..4 camera outputs into Video Inputs [], then to Main Video.');
  }

  autoLayout() {
    const cols = { ui_control: [], bot: [], mid: [], user_sink: [] };
    this.graph.nodes.forEach((n) => {
      if (n.type === 'ui_control') cols.ui_control.push(n);
      else if (n.type === 'bot') cols.bot.push(n);
      else if (n.type === 'user_sink') cols.user_sink.push(n);
      else cols.mid.push(n);
    });
    cols.ui_control.forEach((n, i) => { n.x = 24; n.y = 32 + i * 135; });
    const botX = cols.ui_control.length ? 265 : 35;
    cols.bot.forEach((n, i) => { n.x = botX; n.y = 32 + i * 215; });
    const midX = botX + 255;
    cols.mid.forEach((n, i) => { n.x = midX; n.y = 40 + i * 175; });
    const sinkX = cols.mid.length ? midX + 250 : botX + 310;
    cols.user_sink.forEach((n, i) => { n.x = sinkX; n.y = 60 + i * 210; });
    this._renderAll();
  }

  _canvasPoint(clientX, clientY) {
    const rect = this.canvasEl.getBoundingClientRect();
    return { x: clientX - rect.left, y: clientY - rect.top };
  }

  _getPortCenter(nodeId, portId, dir) {
    const dot = this.nodesEl.querySelector(
      `[data-port-dot="${CSS.escape(nodeId)}::${CSS.escape(portId)}::${dir}"]`,
    );
    if (!dot) return null;
    const cRect = this.canvasEl.getBoundingClientRect();
    const dRect = dot.getBoundingClientRect();
    return {
      x: dRect.left - cRect.left + dRect.width / 2,
      y: dRect.top - cRect.top + dRect.height / 2,
    };
  }

  _incomingCount(nodeId, portId) {
    return this.graph.edges.filter((e) => e.to_node === nodeId && e.to_port === portId).length;
  }

  _renderAll() {
    this.nodesEl.innerHTML = '';
    for (const node of this.graph.nodes) {
      const card = document.createElement('div');
      card.dataset.nodeId = node.id;
      const accent = NODE_ACCENTS[node.type] || '#64748b';
      const width = node.type === 'ui_control' ? 215 : 238;
      card.style.cssText = `
        position:absolute;left:${node.x}px;top:${node.y}px;width:${width}px;
        border-radius:10px;background:rgba(15,23,42,0.95);
        border:1px solid ${accent}66;box-shadow:0 6px 18px rgba(0,0,0,0.45);
        pointer-events:auto;font-size:0.78rem;color:#e2e8f0;
      `;

      // Draggable header
      const hdr = document.createElement('div');
      hdr.style.cssText = `
        display:flex;justify-content:space-between;align-items:center;gap:0.35rem;
        padding:0.4rem 0.55rem;border-bottom:1px solid rgba(148,163,184,0.18);
        background:${accent}1f;border-radius:10px 10px 0 0;cursor:grab;
      `;
      const iconPrefix = node.type === 'ui_control' ? `${esc((node.config && node.config.icon) || '⚡')} ` : '';
      hdr.innerHTML = `<strong style="font-size:0.8rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${iconPrefix}${esc(node.label)}</strong>`;

      if (['compositor', 'audio_mixer', 'audio_selector', 'ui_control'].includes(node.type)) {
        const rm = document.createElement('button');
        rm.type = 'button';
        rm.className = 'ghost';
        rm.textContent = '✕';
        rm.style.cssText = 'padding:0 0.3rem;font-size:0.72rem;color:#fca5a5;';
        rm.addEventListener('click', (e) => {
          e.stopPropagation();
          this.graph.nodes = this.graph.nodes.filter((n) => n.id !== node.id);
          this.graph.edges = this.graph.edges.filter((ed) => ed.from_node !== node.id && ed.to_node !== node.id);
          this._renderAll();
        });
        hdr.appendChild(rm);
      }
      hdr.addEventListener('pointerdown', (e) => {
        if (e.target.tagName === 'BUTTON') return;
        const pt = this._canvasPoint(e.clientX, e.clientY);
        this.dragState = { node, offsetX: pt.x - node.x, offsetY: pt.y - node.y, card };
        hdr.style.cursor = 'grabbing';
      });
      card.appendChild(hdr);

      const body = document.createElement('div');
      body.style.cssText = 'padding:0.45rem 0.55rem;display:grid;gap:0.4rem;';

      if (node.type === 'compositor') {
        const sel = document.createElement('select');
        sel.style.cssText = 'margin:0;padding:0.2rem 0.35rem;font-size:0.74rem;';
        sel.innerHTML = `
          <option value="side_by_side">Side-by-Side</option>
          <option value="pip">Picture-in-Picture</option>
          <option value="grid_2x2">2×2 Grid</option>
          <option value="passthrough">Passthrough</option>
        `;
        sel.value = (node.config && node.config.layout) || 'side_by_side';
        sel.addEventListener('change', () => {
          node.config = { ...(node.config || {}), layout: sel.value };
        });
        body.appendChild(sel);
      } else if (node.type === 'audio_mixer') {
        const sel = document.createElement('select');
        sel.style.cssText = 'margin:0;padding:0.2rem 0.35rem;font-size:0.74rem;';
        sel.innerHTML = `
          <option value="mix">Mode: Mix All (Combine)</option>
          <option value="select">Mode: Select One</option>
        `;
        sel.value = (node.config && node.config.mode) || 'mix';
        sel.addEventListener('change', () => {
          node.config = { ...(node.config || {}), mode: sel.value };
        });
        body.appendChild(sel);
      } else if (node.type === 'audio_selector') {
        const sel = document.createElement('select');
        sel.style.cssText = 'margin:0;padding:0.2rem 0.35rem;font-size:0.74rem;';
        sel.innerHTML = (node.inputs || [])
          .map((p) => `<option value="${esc(p.id)}">Active: ${esc(p.label)}</option>`)
          .join('');
        sel.value = (node.config && node.config.selected_input) || 'in_1';
        sel.addEventListener('change', () => {
          node.config = { ...(node.config || {}), selected_input: sel.value };
        });
        body.appendChild(sel);
      } else if (node.type === 'ui_control') {
        const cfgRow = document.createElement('div');
        cfgRow.style.cssText = 'display:flex;gap:0.3rem;align-items:center;';
        const icSel = document.createElement('select');
        icSel.style.cssText = 'margin:0;padding:0.18rem 0.25rem;font-size:0.78rem;width:50px;';
        icSel.innerHTML = UI_ICONS.map((ic) => `<option value="${ic}">${ic}</option>`).join('');
        icSel.value = (node.config && node.config.icon) || '⚡';
        icSel.addEventListener('change', () => {
          node.config = { ...(node.config || {}), icon: icSel.value };
          this._renderAll();
        });
        const wSel = document.createElement('select');
        wSel.style.cssText = 'margin:0;padding:0.18rem 0.3rem;font-size:0.72rem;flex:1;';
        wSel.innerHTML = `
          <option value="button">Button</option>
          <option value="toggle">Toggle</option>
          <option value="slider">Slider</option>
          <option value="dpad">D-Pad</option>
        `;
        wSel.value = (node.config && node.config.widget) || 'button';
        wSel.addEventListener('change', () => {
          node.config = { ...(node.config || {}), widget: wSel.value };
        });
        cfgRow.append(icSel, wSel);
        body.appendChild(cfgRow);
      } else if (node.type === 'bot') {
        const rowBtns = document.createElement('div');
        rowBtns.style.cssText = 'display:flex;gap:0.25rem;flex-wrap:wrap;';
        const addA = document.createElement('button');
        addA.type = 'button';
        addA.className = 'ghost';
        addA.style.cssText = 'padding:0.12rem 0.32rem;font-size:0.66rem;flex:1;';
        addA.textContent = '+ Audio';
        addA.addEventListener('click', () => {
          const existing = (node.outputs || []).filter((p) => p.kind === 'audio').length;
          const pid = `audio/mic_${existing + 1}`;
          node.outputs.push({ id: pid, label: `mic_${existing + 1}`, kind: 'audio', required: false, cardinality: 'single' });
          this._renderAll();
        });
        const addV = document.createElement('button');
        addV.type = 'button';
        addV.className = 'ghost';
        addV.style.cssText = 'padding:0.12rem 0.32rem;font-size:0.66rem;flex:1;';
        addV.textContent = '+ Video';
        addV.addEventListener('click', () => {
          const existing = (node.outputs || []).filter((p) => p.kind === 'video').length;
          const pid = `video/cam_${existing + 1}`;
          node.outputs.push({ id: pid, label: `cam_${existing + 1}`, kind: 'video', required: false, cardinality: 'single' });
          this._renderAll();
        });
        const addTopic = document.createElement('button');
        addTopic.type = 'button';
        addTopic.className = 'ghost';
        addTopic.style.cssText = 'padding:0.12rem 0.32rem;font-size:0.66rem;flex:1;';
        addTopic.textContent = '+ Topic In';
        addTopic.addEventListener('click', () => {
          const topic = window.prompt('Bot capability topic path (e.g. lights/on or game/collect):');
          if (!topic || !topic.trim()) return;
          const clean = topic.trim().replace(/^cap:/, '');
          const pid = `cap:${clean}`;
          if (!(node.inputs || []).some((p) => p.id === pid)) {
            node.inputs.push({
              id: pid,
              label: clean.split('/').pop(),
              kind: 'data',
              required: false,
              cardinality: 'enumerable',
              min_inputs: 0,
              max_inputs: 4,
              cap_path: clean,
              value_type: 'BOOL',
            });
            this._renderAll();
          }
        });
        rowBtns.append(addA, addV, addTopic);
        body.appendChild(rowBtns);
      }

      // Two-column ports layout (Inputs on left, Outputs on right)
      const portsWrap = document.createElement('div');
      portsWrap.style.cssText = 'display:flex;justify-content:space-between;gap:0.5rem;align-items:flex-start;';

      const inCol = document.createElement('div');
      inCol.style.cssText = 'display:grid;gap:0.32rem;';
      (node.inputs || []).forEach((p) => {
        const pRow = document.createElement('div');
        pRow.style.cssText = 'display:flex;align-items:center;gap:0.3rem;cursor:pointer;';
        const isEnum = p.cardinality === 'enumerable';
        const incCount = this._incomingCount(node.id, p.id);
        const dot = document.createElement('span');
        dot.dataset.portDot = `${node.id}::${p.id}::in`;
        dot.style.cssText = `width:11px;height:11px;border-radius:${isEnum ? '3px' : '50%'};background:${
          PORT_COLORS[p.kind] || '#94a3b8'
        };border:2px solid #0f172a;box-shadow:0 0 0 1px ${PORT_COLORS[p.kind] || '#94a3b8'};flex-shrink:0;`;

        const lbl = document.createElement('span');
        lbl.style.cssText = 'font-size:0.72rem;color:#cbd5e1;white-space:nowrap;';
        const reqBadge = p.required ? ' <strong style="color:#fbbf24;" title="Required input">*</strong>' : '';
        const enumBadge = isEnum
          ? ` <code style="font-size:0.65rem;color:#93c5fd;" title="Enumerable (supports multiple combined inputs)">[${incCount}/${p.max_inputs || 8}]</code>`
          : '';
        lbl.innerHTML = `${esc(p.label || p.id)}${reqBadge}${enumBadge}`;

        pRow.append(dot, lbl);
        pRow.addEventListener('click', (e) => {
          e.stopPropagation();
          this._onInputPortClick(node, p);
        });
        inCol.appendChild(pRow);
      });

      const outCol = document.createElement('div');
      outCol.style.cssText = 'display:grid;gap:0.32rem;text-align:right;margin-left:auto;';
      (node.outputs || []).forEach((p) => {
        const pRow = document.createElement('div');
        pRow.style.cssText = 'display:flex;align-items:center;justify-content:flex-end;gap:0.3rem;cursor:pointer;';
        const lbl = document.createElement('span');
        lbl.style.cssText = 'font-size:0.72rem;color:#cbd5e1;white-space:nowrap;';
        lbl.textContent = p.label || p.id;
        const dot = document.createElement('span');
        dot.dataset.portDot = `${node.id}::${p.id}::out`;
        dot.style.cssText = `width:11px;height:11px;border-radius:50%;background:${
          PORT_COLORS[p.kind] || '#94a3b8'
        };border:2px solid #0f172a;box-shadow:0 0 0 1px ${PORT_COLORS[p.kind] || '#94a3b8'};flex-shrink:0;`;
        pRow.append(lbl, dot);
        pRow.addEventListener('click', (e) => {
          e.stopPropagation();
          this._onOutputPortClick(node, p);
        });
        outCol.appendChild(pRow);
      });

      portsWrap.append(inCol, outCol);
      body.appendChild(portsWrap);
      card.appendChild(body);
      this.nodesEl.appendChild(card);
    }

    requestAnimationFrame(() => this._renderWires());
  }

  _onOutputPortClick(node, port) {
    const pt = this._getPortCenter(node.id, port.id, 'out');
    if (!pt) return;
    this.pendingWire = {
      from_node: node.id,
      from_port: port.id,
      kind: port.kind,
      startX: pt.x,
      startY: pt.y,
      curX: pt.x + 25,
      curY: pt.y,
    };
    this.setStatus(`Wiring ${port.kind}: ${node.label}.${port.label} → click a matching ${port.kind} input port.`);
    this._renderWires();
  }

  _onInputPortClick(node, port) {
    if (!this.pendingWire) {
      this.setStatus('Click an output port (right side of a node) first to start a wire.');
      return;
    }
    if (this.pendingWire.from_node === node.id) {
      this.setStatus('Cannot connect a node to itself.', true);
      this.pendingWire = null;
      this._renderWires();
      return;
    }
    if (this.pendingWire.kind !== port.kind) {
      this.setStatus(`Type mismatch: cannot connect ${this.pendingWire.kind} to ${port.kind}.`, true);
      this.pendingWire = null;
      this._renderWires();
      return;
    }

    const isEnum = port.cardinality === 'enumerable';
    if (isEnum) {
      const existing = this.graph.edges.filter((e) => e.to_node === node.id && e.to_port === port.id);
      const dup = existing.some(
        (e) => e.from_node === this.pendingWire.from_node && e.from_port === this.pendingWire.from_port,
      );
      if (dup) {
        this.setStatus('That stream is already wired into this enumerable port.');
        this.pendingWire = null;
        this._renderWires();
        return;
      }
      const maxIn = Number(port.max_inputs || 8);
      if (existing.length >= maxIn) {
        this.setStatus(`Port ${node.label}.${port.label} reached its max of ${maxIn} combined inputs.`, true);
        this.pendingWire = null;
        this._renderWires();
        return;
      }
    } else {
      // Single cardinality replaces prior wire
      this.graph.edges = this.graph.edges.filter((e) => !(e.to_node === node.id && e.to_port === port.id));
    }

    this.graph.edges.push({
      id: `e_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`,
      from_node: this.pendingWire.from_node,
      from_port: this.pendingWire.from_port,
      to_node: node.id,
      to_port: port.id,
      kind: port.kind,
    });
    this.pendingWire = null;
    this.setStatus(`Connected to ${node.label}.${port.label} — click "Save & Apply Graph" to activate.`);
    this._renderAll();
  }

  _onCanvasPointerMove(e) {
    if (this.dragState) {
      const pt = this._canvasPoint(e.clientX, e.clientY);
      const nx = Math.max(8, Math.min(790, Math.round(pt.x - this.dragState.offsetX)));
      const ny = Math.max(8, Math.min(580, Math.round(pt.y - this.dragState.offsetY)));
      this.dragState.node.x = nx;
      this.dragState.node.y = ny;
      this.dragState.card.style.left = `${nx}px`;
      this.dragState.card.style.top = `${ny}px`;
      this._renderWires();
    } else if (this.pendingWire) {
      const pt = this._canvasPoint(e.clientX, e.clientY);
      this.pendingWire.curX = pt.x;
      this.pendingWire.curY = pt.y;
      this._renderWires();
    }
  }

  _onPointerUp() {
    if (this.dragState) {
      const hdr = this.dragState.card.firstElementChild;
      if (hdr) hdr.style.cursor = 'grab';
      this.dragState = null;
    }
  }

  _bezierPath(x1, y1, x2, y2) {
    const dx = Math.max(55, Math.abs(x2 - x1) * 0.5);
    return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
  }

  _renderWires() {
    const ns = 'http://www.w3.org/2000/svg';
    this.svgEl.innerHTML = '';

    for (const edge of this.graph.edges) {
      const p1 = this._getPortCenter(edge.from_node, edge.from_port, 'out');
      const p2 = this._getPortCenter(edge.to_node, edge.to_port, 'in');
      if (!p1 || !p2) continue;
      const d = this._bezierPath(p1.x, p1.y, p2.x, p2.y);
      const col = PORT_COLORS[edge.kind] || '#94a3b8';

      const hit = document.createElementNS(ns, 'path');
      hit.setAttribute('d', d);
      hit.setAttribute('fill', 'none');
      hit.setAttribute('stroke', 'transparent');
      hit.setAttribute('stroke-width', '14');
      hit.style.cursor = 'pointer';
      hit.addEventListener('click', (e) => {
        e.stopPropagation();
        this.graph.edges = this.graph.edges.filter((x) => x.id !== edge.id);
        this.setStatus('Removed wire.');
        this._renderAll();
      });

      const vis = document.createElementNS(ns, 'path');
      vis.setAttribute('d', d);
      vis.setAttribute('fill', 'none');
      vis.setAttribute('stroke', col);
      vis.setAttribute('stroke-width', '2.5');
      vis.setAttribute('stroke-opacity', '0.9');
      vis.style.pointerEvents = 'none';

      this.svgEl.append(vis, hit);
    }

    if (this.pendingWire) {
      const d = this._bezierPath(
        this.pendingWire.startX,
        this.pendingWire.startY,
        this.pendingWire.curX,
        this.pendingWire.curY,
      );
      const tmp = document.createElementNS(ns, 'path');
      tmp.setAttribute('d', d);
      tmp.setAttribute('fill', 'none');
      tmp.setAttribute('stroke', PORT_COLORS[this.pendingWire.kind] || '#fff');
      tmp.setAttribute('stroke-width', '2');
      tmp.setAttribute('stroke-dasharray', '6 4');
      tmp.style.pointerEvents = 'none';
      this.svgEl.appendChild(tmp);
    }
  }

  async save() {
    if (!this.lobbyId) return;
    this.setStatus('Saving & applying lobby-private stream & UI graph...');
    try {
      const resp = await this.authFetch(`${this.apiBase()}/lobbies/${this.lobbyId}/media-graph`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ graph: this.graph }),
      });
      if (!resp.ok) {
        const raw = await resp.text();
        let detail = raw;
        try {
          const p = JSON.parse(raw);
          detail = typeof p.detail === 'string' ? p.detail : JSON.stringify(p.detail);
        } catch {}
        throw new Error(detail);
      }
      const data = await resp.json();
      this.graph = data.graph || this.graph;
      this.resolvedRoutes = data.resolved_routes || {};
      this._renderAll();
      this._renderRoutesSummary();
      const compCnt = (data.active_compositors || []).length;
      const mixCnt = (data.active_audio_mixers || []).length;
      const uiCnt = ((data.resolved_routes || {}).ui_controls || []).length;
      const parts = [];
      if (compCnt) parts.push(`${compCnt} compositor(s)`);
      if (mixCnt) parts.push(`${mixCnt} audio mixer(s)`);
      if (uiCnt) parts.push(`${uiCnt} UI control(s)`);
      this.setStatus(`Saved & applied! ${parts.length ? parts.join(', ') + ' active.' : 'Routes updated.'}`);
      if (this.onSaved) this.onSaved(data);
    } catch (err) {
      this.setStatus(`Save failed: ${err.message}`, true);
    }
  }
}

window.LobbyMediaGraphEditor = LobbyMediaGraphEditor;
