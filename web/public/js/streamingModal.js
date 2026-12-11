/**
 * Subscription-Gated Streaming Integrations (Twitch OAuth / RTMP / Discord)
 * & Composable Cross-Lobby Media Pipe Composer UI Controller.
 */

export function createStreamingController({
  state,
  authFetch,
  apiBase,
  escapeHtml,
  formatMoneyCents,
  startSubscriptionCheckout,
  loadUserWallet,
}) {
  const streamingState = {
    hasSub: false,
    twitchOauthConfigured: false,
    destinations: [],
    relays: [],
    pipes: [],
    draftPipeInputs: [],
    pollId: null,
  };

  function closeStreamingModal() {
    const modal = document.getElementById('streaming-modal');
    if (modal) {
      modal.hidden = true;
      modal.style.display = 'none';
    }
    if (streamingState.pollId) {
      clearInterval(streamingState.pollId);
      streamingState.pollId = null;
    }
  }

  function populateStreamingBotSelect(preferredNs = '') {
    const sel = document.getElementById('stream-bot-select');
    const lobby = state.currentLobby;
    if (!sel) return;
    sel.innerHTML = '';
    const bots = [];
    if (lobby) {
      (lobby.bots || []).forEach((b) => {
        if (!b.is_deleted) bots.push({ name: b.name, ns: b.ros_namespace });
      });
      (lobby.virtual_players || []).forEach((vp) => {
        bots.push({ name: vp.name, ns: vp.namespace });
      });
    }
    (streamingState.pipes || []).forEach((p) => {
      if (p.status === 'active') {
        bots.push({ name: `🔀 ${p.name}`, ns: p.output_namespace });
      }
    });
    if (!bots.length) {
      sel.innerHTML = '<option value="">Open a station with a bot first</option>';
      return;
    }
    bots.forEach((b) => {
      const opt = document.createElement('option');
      opt.value = b.ns;
      opt.textContent = `${b.name} (${b.ns})`;
      sel.appendChild(opt);
    });
    if (preferredNs && bots.some((b) => b.ns === preferredNs)) {
      sel.value = preferredNs;
    } else if (state.activeRobot && bots.some((b) => b.ns === state.activeRobot.ros_namespace)) {
      sel.value = state.activeRobot.ros_namespace;
    }
  }

  function renderStreamingModal() {
    const gate = document.getElementById('streaming-sub-gate-banner');
    const destSel = document.getElementById('stream-dest-select');
    const discSel = document.getElementById('stream-discord-select');
    const destList = document.getElementById('streaming-dest-list');
    const relaysEl = document.getElementById('streaming-active-relays');
    const startBtn = document.getElementById('stream-start-btn');
    const discBtn = document.getElementById('stream-discord-only-btn');
    const oauthBtn = document.getElementById('stream-twitch-oauth-btn');
    const unlocked = Boolean(streamingState.hasSub);

    if (gate) {
      gate.hidden = unlocked;
      gate.style.display = unlocked ? 'none' : 'flex';
    }
    if (startBtn) startBtn.disabled = !unlocked;
    if (discBtn) discBtn.disabled = !unlocked;
    if (oauthBtn) {
      oauthBtn.disabled = !unlocked;
      oauthBtn.title = streamingState.twitchOauthConfigured
        ? 'Link your Twitch account via OAuth 2.0 to auto-import your stream key'
        : 'Configure TWITCH_CLIENT_ID/SECRET/REDIRECT_URI on the API to enable OAuth';
    }

    const rtmpDests = streamingState.destinations.filter((d) => d.kind === 'rtmp');
    const discDests = streamingState.destinations.filter((d) => d.kind === 'discord');

    if (destSel) {
      const prev = destSel.value;
      destSel.innerHTML = rtmpDests.length
        ? rtmpDests
            .map(
              (d) =>
                `<option value="${d.id}">${escapeHtml(d.label)} (${escapeHtml(d.platform_name)} • ${escapeHtml(d.secret_hint)})</option>`,
            )
            .join('')
        : '<option value="">Add a Twitch / RTMP destination below</option>';
      if (prev && rtmpDests.some((d) => String(d.id) === prev)) destSel.value = prev;
    }
    if (discSel) {
      const prev = discSel.value;
      discSel.innerHTML =
        '<option value="">None</option>' +
        discDests
          .map((d) => `<option value="${d.id}">${escapeHtml(d.label)} (${escapeHtml(d.secret_hint)})</option>`)
          .join('');
      if (prev && discDests.some((d) => String(d.id) === prev)) discSel.value = prev;
    }

    if (destList) {
      destList.innerHTML = '';
      if (!streamingState.destinations.length) {
        destList.innerHTML = '<p class="hint" style="margin:0;font-size:0.78rem;">No saved destinations yet.</p>';
      } else {
        streamingState.destinations.forEach((d) => {
          const row = document.createElement('div');
          row.style.cssText =
            'display:flex;justify-content:space-between;align-items:center;gap:0.5rem;padding:0.4rem 0.6rem;border-radius:6px;background:rgba(15,23,42,0.6);font-size:0.8rem;flex-wrap:wrap;';
          const oauthTag = d.oauth_connected ? ' <span class="badge public" style="font-size:0.66rem;">OAuth</span>' : '';
          const userTag = d.external_username ? ` • @${escapeHtml(d.external_username)}` : '';
          const left = document.createElement('div');
          left.innerHTML = `<strong>${escapeHtml(d.label)}</strong> <span class="hint">(${escapeHtml(d.platform_name)}${userTag})</span>${oauthTag} <code style="font-size:0.74rem;">${escapeHtml(d.secret_hint)}</code>`;
          const delBtn = document.createElement('button');
          delBtn.type = 'button';
          delBtn.className = 'ghost';
          delBtn.style.cssText = 'padding:0.15rem 0.45rem;font-size:0.74rem;color:#fca5a5;';
          delBtn.textContent = 'Remove';
          delBtn.addEventListener('click', async () => {
            await authFetch(`${apiBase()}/streaming/destinations/${d.id}`, { method: 'DELETE' });
            await loadStreamingData();
          });
          row.append(left, delBtn);
          destList.appendChild(row);
        });
      }
    }

    if (relaysEl) {
      relaysEl.innerHTML = '';
      const active = streamingState.relays.filter((r) => r.status === 'live');
      if (active.length) {
        active.forEach((r) => {
          const row = document.createElement('div');
          row.style.cssText =
            'display:flex;justify-content:space-between;align-items:center;gap:0.5rem;padding:0.5rem 0.65rem;border-radius:8px;background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.4);font-size:0.8rem;flex-wrap:wrap;';
          const info = document.createElement('div');
          info.innerHTML = `<strong style="color:#fca5a5;">🔴 LIVE</strong> • <code>${escapeHtml(r.bot_namespace)}</code> → <strong>${escapeHtml(r.platform)}</strong> (${r.relay_mode}) • ${r.frames_pushed} frames (${r.fps} fps)`;
          const stopBtn = document.createElement('button');
          stopBtn.type = 'button';
          stopBtn.className = 'secondary';
          stopBtn.style.cssText = 'padding:0.2rem 0.55rem;font-size:0.76rem;';
          stopBtn.textContent = 'Stop Broadcast';
          stopBtn.addEventListener('click', async () => {
            stopBtn.disabled = true;
            await authFetch(`${apiBase()}/streaming/relays/${r.id}/stop`, { method: 'POST' });
            await loadStreamingData();
          });
          row.append(info, stopBtn);
          relaysEl.appendChild(row);
        });
      }
    }
  }

  function renderPipeDraftInputs() {
    const list = document.getElementById('pipe-inputs-draft-list');
    if (!list) return;
    list.innerHTML = '';
    if (!streamingState.draftPipeInputs.length) {
      list.innerHTML =
        '<p class="hint" style="margin:0;font-size:0.76rem;">No inputs added yet. Add 1–4 bot feeds below (can be from different stations).</p>';
      return;
    }
    streamingState.draftPipeInputs.forEach((inp, idx) => {
      const row = document.createElement('div');
      row.style.cssText =
        'display:flex;justify-content:space-between;align-items:center;gap:0.5rem;padding:0.35rem 0.55rem;border-radius:6px;background:rgba(15,23,42,0.65);font-size:0.78rem;';
      const span = document.createElement('span');
      span.textContent = `Slot #${idx + 1}: Station ${inp.source_lobby_id} • ${inp.source_bot_namespace} • Offer ${formatMoneyCents(inp.offered_rate_cents_per_min)}/min`;
      const rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'ghost';
      rm.style.cssText = 'padding:0.12rem 0.4rem;font-size:0.72rem;color:#fca5a5;';
      rm.textContent = 'Remove';
      rm.addEventListener('click', () => {
        streamingState.draftPipeInputs.splice(idx, 1);
        renderPipeDraftInputs();
      });
      row.append(span, rm);
      list.appendChild(row);
    });
  }

  function renderStreamingPipesList() {
    const el = document.getElementById('streaming-pipes-list');
    if (!el) return;
    el.innerHTML = '';
    const pipes = (streamingState.pipes || []).slice(0, 8);
    if (!pipes.length) return;
    pipes.forEach((p) => {
      const row = document.createElement('div');
      row.style.cssText =
        'display:flex;justify-content:space-between;align-items:center;gap:0.5rem;padding:0.5rem 0.65rem;border-radius:8px;background:rgba(15,23,42,0.7);border:1px solid rgba(148,163,184,0.2);font-size:0.78rem;flex-wrap:wrap;';
      const offerBits = (p.inputs || []).map((o) => `${o.source_bot_namespace} (${o.negotiation_mode}: ${o.status})`).join(' + ');
      const left = document.createElement('div');
      left.innerHTML = `<strong>${escapeHtml(p.name)}</strong> <code>${escapeHtml(p.output_namespace)}</code> • ${escapeHtml(p.layout)} • <strong>${escapeHtml(p.status)}</strong>${p.ready ? ` • ${p.frames_emitted} frames` : ''}<div class="hint" style="font-size:0.72rem;">${escapeHtml(offerBits)}</div>`;
      const btns = document.createElement('div');
      btns.style.cssText = 'display:flex;gap:0.35rem;';
      if (p.status === 'active') {
        const useBtn = document.createElement('button');
        useBtn.type = 'button';
        useBtn.className = 'secondary';
        useBtn.style.cssText = 'padding:0.2rem 0.5rem;font-size:0.74rem;';
        useBtn.textContent = 'Select for Broadcast';
        useBtn.addEventListener('click', () => {
          populateStreamingBotSelect(p.output_namespace);
          const msg = document.getElementById('streaming-modal-msg');
          if (msg) msg.textContent = `Selected ${p.output_namespace} — click Go Live above!`;
        });
        btns.appendChild(useBtn);
      }
      if (p.status === 'active' || p.status === 'pending_offers') {
        const stopBtn = document.createElement('button');
        stopBtn.type = 'button';
        stopBtn.className = 'ghost';
        stopBtn.style.cssText = 'padding:0.2rem 0.5rem;font-size:0.74rem;color:#fca5a5;';
        stopBtn.textContent = 'Stop & Settle';
        stopBtn.addEventListener('click', async () => {
          stopBtn.disabled = true;
          await authFetch(`${apiBase()}/pipes/${p.id}/stop`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: '{}',
          });
          await loadStreamingData();
          loadUserWallet();
        });
        btns.appendChild(stopBtn);
      }
      row.append(left, btns);
      el.appendChild(row);
    });
  }

  async function loadStreamingData() {
    if (!state.authToken) return;
    try {
      const [pResp, dResp, rResp, piResp] = await Promise.all([
        authFetch(`${apiBase()}/streaming/platforms`),
        authFetch(`${apiBase()}/streaming/destinations`),
        authFetch(`${apiBase()}/streaming/relays`),
        authFetch(`${apiBase()}/pipes`),
      ]);
      if (pResp.ok) {
        const p = await pResp.json();
        streamingState.hasSub = Boolean(p.has_active_subscription);
        streamingState.twitchOauthConfigured = Boolean(p.twitch_oauth_configured);
      }
      if (dResp.ok) {
        const d = await dResp.json();
        streamingState.destinations = d.destinations || [];
      }
      if (rResp.ok) {
        const r = await rResp.json();
        streamingState.relays = r.relays || [];
      }
      if (piResp.ok) {
        const pi = await piResp.json();
        streamingState.pipes = pi.pipes || [];
      }
      renderStreamingModal();
      renderStreamingPipesList();
      populateStreamingBotSelect(document.getElementById('stream-bot-select')?.value || '');
    } catch (err) {
      console.warn('Failed to load streaming data:', err);
    }
  }

  function openStreamingModal(preferredBotNs = '', initialMsg = '') {
    const modal = document.getElementById('streaming-modal');
    const msgEl = document.getElementById('streaming-modal-msg');
    if (!modal) return;
    if (msgEl) msgEl.textContent = initialMsg;
    populateStreamingBotSelect(preferredBotNs);
    modal.hidden = false;
    modal.style.display = 'flex';
    loadStreamingData();
    if (streamingState.pollId) clearInterval(streamingState.pollId);
    streamingState.pollId = setInterval(loadStreamingData, 4000);
  }

  function init() {
    const openDetailBtn = document.getElementById('detail-broadcast-btn');
    const openTeleopBtn = document.getElementById('teleop-broadcast-btn');
    const closeBtn = document.getElementById('streaming-modal-close-btn');
    const modal = document.getElementById('streaming-modal');
    const subBtn = document.getElementById('streaming-subscribe-btn');
    const oauthBtn = document.getElementById('stream-twitch-oauth-btn');
    const platSel = document.getElementById('stream-new-platform');
    const urlWrap = document.getElementById('stream-new-url-wrap');
    const secLabel = document.getElementById('stream-new-secret-label');
    const secInput = document.getElementById('stream-new-secret');
    const addForm = document.getElementById('stream-add-dest-form');
    const startBtn = document.getElementById('stream-start-btn');
    const discBtn = document.getElementById('stream-discord-only-btn');
    const msgEl = document.getElementById('streaming-modal-msg');

    if (openDetailBtn) openDetailBtn.addEventListener('click', () => openStreamingModal());
    if (openTeleopBtn) openTeleopBtn.addEventListener('click', () => openStreamingModal(state.activeRobot?.ros_namespace || ''));
    if (closeBtn) closeBtn.addEventListener('click', closeStreamingModal);
    if (modal) modal.addEventListener('click', (e) => { if (e.target === modal) closeStreamingModal(); });
    if (subBtn) {
      subBtn.addEventListener('click', async () => {
        await startSubscriptionCheckout('on_demand');
        await loadStreamingData();
      });
    }
    if (platSel) {
      const syncPlatFields = () => {
        const v = platSel.value;
        if (urlWrap) urlWrap.hidden = v !== 'custom_rtmp';
        if (secLabel) secLabel.textContent = v === 'discord_webhook' ? 'Discord Webhook URL' : 'Stream Key';
        if (secInput) secInput.placeholder = v === 'discord_webhook' ? 'https://discord.com/api/webhooks/...' : 'live_...';
      };
      platSel.addEventListener('change', syncPlatFields);
      syncPlatFields();
    }
    if (oauthBtn) {
      oauthBtn.addEventListener('click', async () => {
        if (msgEl) msgEl.textContent = 'Starting Twitch OAuth...';
        try {
          const r = await authFetch(`${apiBase()}/streaming/oauth/twitch/start`);
          if (!r.ok) {
            const errTxt = await r.text();
            let d = errTxt;
            try { const p = JSON.parse(errTxt); d = typeof p.detail === 'string' ? p.detail : (p.detail?.message || errTxt); } catch {}
            throw new Error(d);
          }
          const data = await r.json();
          if (data.authorize_url) window.location.href = data.authorize_url;
        } catch (err) {
          if (msgEl) msgEl.textContent = err.message;
        }
      });
    }
    if (addForm) {
      addForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        if (msgEl) msgEl.textContent = 'Saving encrypted destination...';
        try {
          const r = await authFetch(`${apiBase()}/streaming/destinations`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              platform: platSel?.value || 'twitch',
              label: document.getElementById('stream-new-label')?.value.trim() || '',
              ingest_url: document.getElementById('stream-new-url')?.value.trim() || '',
              secret: secInput?.value.trim() || '',
            }),
          });
          if (!r.ok) {
            const errTxt = await r.text();
            let d = errTxt;
            try { const p = JSON.parse(errTxt); d = typeof p.detail === 'string' ? p.detail : (p.detail?.message || errTxt); } catch {}
            throw new Error(d);
          }
          addForm.reset();
          if (platSel) platSel.dispatchEvent(new Event('change'));
          await loadStreamingData();
          if (msgEl) msgEl.textContent = 'Destination encrypted and saved!';
        } catch (err) {
          if (msgEl) msgEl.textContent = `Save failed: ${err.message}`;
        }
      });
    }
    if (startBtn) {
      startBtn.addEventListener('click', async () => {
        const lobby = state.currentLobby;
        const botNs = document.getElementById('stream-bot-select')?.value;
        const destId = parseInt(document.getElementById('stream-dest-select')?.value || '0', 10);
        const discId = parseInt(document.getElementById('stream-discord-select')?.value || '0', 10) || null;
        const title = document.getElementById('stream-title-input')?.value.trim() || '';
        const isPipeSource = Boolean(botNs && botNs.startsWith('pipe:'));
        if ((!lobby && !isPipeSource) || !botNs) {
          if (msgEl) msgEl.textContent = 'Select an active bot or composed pipe first.';
          return;
        }
        if (!destId) {
          if (msgEl) msgEl.textContent = 'Save a Twitch / RTMP destination first.';
          return;
        }
        if (msgEl) msgEl.textContent = 'Starting bot viewpoint broadcast...';
        try {
          const r = await authFetch(`${apiBase()}/streaming/relays/start`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              lobby_id: lobby ? lobby.id : 0,
              bot_namespace: botNs,
              destination_id: destId,
              title,
              discord_destination_id: discId,
            }),
          });
          if (!r.ok) {
            const errTxt = await r.text();
            let d = errTxt;
            try { const p = JSON.parse(errTxt); d = typeof p.detail === 'string' ? p.detail : (p.detail?.message || errTxt); } catch {}
            throw new Error(d);
          }
          const data = await r.json();
          await loadStreamingData();
          if (msgEl) {
            const discNote = data.discord_announcement?.delivered ? ' + Discord Go-Live posted!' : '';
            msgEl.textContent = `Broadcast LIVE (${data.relay.relay_mode})${discNote}`;
          }
        } catch (err) {
          if (msgEl) msgEl.textContent = `Broadcast failed: ${err.message}`;
        }
      });
    }
    if (discBtn) {
      discBtn.addEventListener('click', async () => {
        const lobby = state.currentLobby;
        const botNs = document.getElementById('stream-bot-select')?.value;
        const discId = parseInt(document.getElementById('stream-discord-select')?.value || '0', 10);
        const title = document.getElementById('stream-title-input')?.value.trim() || '';
        if (!lobby || !botNs || !discId) {
          if (msgEl) msgEl.textContent = 'Select a bot and a saved Discord webhook first.';
          return;
        }
        if (msgEl) msgEl.textContent = 'Posting Go-Live embed to Discord...';
        try {
          const r = await authFetch(`${apiBase()}/streaming/discord/announce`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ lobby_id: lobby.id, bot_namespace: botNs, destination_id: discId, title }),
          });
          if (!r.ok) {
            const errTxt = await r.text();
            let d = errTxt;
            try { const p = JSON.parse(errTxt); d = typeof p.detail === 'string' ? p.detail : (p.detail?.message || errTxt); } catch {}
            throw new Error(d);
          }
          if (msgEl) msgEl.textContent = 'Posted Go-Live embed with Watch & Reserve links to Discord!';
        } catch (err) {
          if (msgEl) msgEl.textContent = `Discord post failed: ${err.message}`;
        }
      });
    }

    // Composable Pipe Composer controls
    const addBtn = document.getElementById('pipe-add-input-btn');
    const createBtn = document.getElementById('pipe-create-btn');
    const pipeMsgEl = document.getElementById('pipe-composer-msg');
    renderPipeDraftInputs();

    if (addBtn) {
      addBtn.addEventListener('click', () => {
        const lid = parseInt(document.getElementById('pipe-in-lobby-id')?.value || '0', 10);
        const ns = (document.getElementById('pipe-in-bot-ns')?.value || '').trim();
        const offerDollars = parseFloat(document.getElementById('pipe-in-offer-dollars')?.value || '0');
        if (!lid || !ns) {
          if (pipeMsgEl) pipeMsgEl.textContent = 'Enter a source station ID and bot namespace.';
          return;
        }
        if (streamingState.draftPipeInputs.length >= 4) {
          if (pipeMsgEl) pipeMsgEl.textContent = 'Maximum 4 inputs per composed pipe.';
          return;
        }
        streamingState.draftPipeInputs.push({
          source_lobby_id: lid,
          source_bot_namespace: ns,
          offered_rate_cents_per_min: Math.max(0, Math.round((Number.isNaN(offerDollars) ? 0 : offerDollars) * 100)),
        });
        if (pipeMsgEl) pipeMsgEl.textContent = '';
        renderPipeDraftInputs();
      });
    }
    if (createBtn) {
      createBtn.addEventListener('click', async () => {
        if (!streamingState.draftPipeInputs.length) {
          if (pipeMsgEl) pipeMsgEl.textContent = 'Add at least 1 input feed first.';
          return;
        }
        const name = (document.getElementById('pipe-name-input')?.value || '').trim();
        const layout = document.getElementById('pipe-layout-select')?.value || 'side_by_side';
        const mins = Math.max(1, parseFloat(document.getElementById('pipe-duration-input')?.value || '15') || 15);
        if (pipeMsgEl) pipeMsgEl.textContent = 'Submitting pipe offers & initializing Capability Broker...';
        try {
          const r = await authFetch(`${apiBase()}/pipes`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              name,
              layout,
              duration_minutes: mins,
              inputs: streamingState.draftPipeInputs,
            }),
          });
          if (!r.ok) {
            const raw = await r.text();
            let d = raw;
            try { const p = JSON.parse(raw); d = typeof p.detail === 'string' ? p.detail : (p.detail?.message || raw); } catch {}
            throw new Error(d);
          }
          const data = await r.json();
          streamingState.draftPipeInputs = [];
          renderPipeDraftInputs();
          await loadStreamingData();
          loadUserWallet();
          if (pipeMsgEl) {
            pipeMsgEl.textContent =
              data.pipe.status === 'active'
                ? `Pipe ${data.pipe.output_namespace} auto-accepted & LIVE!`
                : `Pipe ${data.pipe.output_namespace} created — awaiting source station inbox approval.`;
          }
        } catch (err) {
          if (pipeMsgEl) pipeMsgEl.textContent = `Pipe failed: ${err.message}`;
        }
      });
    }
  }

  init();

  return {
    openStreamingModal,
    closeStreamingModal,
    loadStreamingData,
  };
}

window.createStreamingController = createStreamingController;
