const $ = id => document.getElementById(id);
const base = (import.meta.env.VITE_API_BASE_URL || (['localhost','127.0.0.1'].includes(location.hostname) ? 'http://localhost:8080/api' : '/api')).replace(/\/$/, '');
const [route, id, token] = location.hash.slice(1).split('/');
const station = '/public/stations/' + encodeURIComponent(id);
const session = '/public/sessions/' + encodeURIComponent(id);
let peer, drive, repeat, retry, expiry, quoted, quoteVersion = 0;
const date = iso => new Date(iso).toLocaleString();
function message(value) { $('message').textContent = value; }
async function request(path, body) {
  const headers = {};
  if (route === 'session') headers.Authorization = 'Bearer ' + token;
  if (body) headers['Content-Type'] = 'application/json';
  const response = await fetch(base + path, { method: body ? 'POST' : 'GET', headers,
    body: body ? JSON.stringify(body) : undefined, cache: 'no-store', referrerPolicy:'no-referrer' });
  const data = await response.json();
  if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : data.detail?.message || 'Request could not be completed.');
  return data;
}
function slot() {
  return {start:new Date($('start').value).toISOString(), minutes:Number($('minutes').value)};
}
async function updatePrice() {
  const version = ++quoteVersion;
  quoted = null;
  $('book').disabled = true;
  if (!$('reserve').checkValidity()) { $('price').textContent = ''; return; }
  try {
    const data = await request(station + '/quote', slot());
    if (version !== quoteVersion) return;
    $('price').textContent = data.total_cents > 0 ? new Intl.NumberFormat(undefined, {style:'currency', currency:data.currency}).format(data.total_cents/100) : 'No paid rate is available for this time.';
    quoted = data;
    $('book').disabled = data.total_cents <= 0;
  } catch (error) { if (version === quoteVersion) $('price').textContent = error.message; }
}
async function showStation() {
  const info = await request(station);
  $('title').textContent = info.name;
  $('place').textContent = info.location + ' · Daily ' + [info.opens, info.closes].map(h => String(h).padStart(2,'0') + ':00').join('–') + ' (' + info.timezone + ')';
  $('description').textContent = info.description;
  $('description').hidden = !info.description;
  if (info.preview) { $('preview').src = info.preview; $('preview').hidden = false; }
  for (const block of info.busy) {
    const li = document.createElement('li'); li.textContent = date(block.start) + ' – ' + date(block.end); $('busy').append(li);
  }
  $('calendar').hidden = !info.busy.length;
  $('approval').hidden = !info.approval;
  const initial = new Date(Date.now() + 5*60000);
  $('start').value = new Date(initial - initial.getTimezoneOffset()*60000).toISOString().slice(0,16);
  $('reserve').oninput = updatePrice;
  $('reserve').onsubmit = async event => {
    event.preventDefault(); if (!quoted || $('book').disabled) return;
    $('book').disabled = true;
    try {
      const result = await request(station + '/reserve', {...slot(), ...quoted});
      location.hash = result.fragment;
    } catch (error) { message(error.message); await updatePrice(); }
  };
  $('station').hidden = false; message(''); await updatePrice();
}
function send(direction) { if (drive?.readyState === 'open') drive.send(direction); }
function stop() { clearInterval(repeat); send('stop'); }
function disconnect() {
  stop(); const old = peer; peer = null; drive = null; old?.close();
  $('camera').srcObject = null; $('camera').hidden = true; $('drive').hidden = true;
}
async function connect(ice) {
  disconnect(); $('connect').disabled = true;
  const pc = new RTCPeerConnection(ice); peer = pc;
  try {
    pc.addTransceiver('video', {direction:'recvonly'});
    drive = pc.createDataChannel('drive');
    drive.onopen = () => { $('drive').hidden = false; };
    drive.onclose = () => { if (peer === pc) { disconnect(); refresh(); } };
    pc.ontrack = e => { $('camera').srcObject = new MediaStream([e.track]); $('camera').hidden = false; };
    pc.onconnectionstatechange = () => {
      if (peer === pc && ['failed','disconnected','closed'].includes(pc.connectionState)) {
        disconnect(); message('Disconnected. You can reconnect during your reservation.');
      }
    };
    await pc.setLocalDescription(await pc.createOffer());
    if (pc.iceGatheringState !== 'complete') await new Promise(resolve => {
      const timer = setTimeout(resolve, 4000);
      pc.onicegatheringstatechange = () => { if (pc.iceGatheringState === 'complete') { clearTimeout(timer); resolve(); } };
    });
    const answer = await request(session+'/offer', pc.localDescription.toJSON());
    await pc.setRemoteDescription(answer);
  } catch (error) { disconnect(); message(error.message); }
  finally { $('connect').disabled = false; }
}
async function showSession() {
  const info = await request(session);
  clearTimeout(expiry);
  if (info.operate) {
    expiry = setTimeout(() => {
      disconnect(); $('connect').hidden = true; message('Reservation ended'); refresh();
    }, Math.max(0, info.remaining_seconds * 1000));
  }
  $('session').hidden = false; $('title').textContent = info.name;
  $('when').textContent = date(info.start) + ' – ' + date(info.end);
  const labels = {pending_payment:'Awaiting payment', pending_approval:'Awaiting owner approval', scheduled:'Reserved', active:'Reservation in progress', completed:'Reservation ended', rejected:'Reservation declined', payment_reversed:'Payment reversed', expired:'Reservation expired'};
  message(labels[info.status] || info.status.replaceAll('_',' '));
  const checkout = info.checkout;
  $('pay').hidden = info.status !== 'pending_payment' || !checkout;
  $('pay').onclick = async () => {
    if (checkout === 'simulated') {
      try { await request(session+'/simulate', {}); await refresh(); } catch(error) { message(error.message); }
    } else if (checkout) location.assign(checkout);
  };
  $('connect').hidden = !info.operate || !!peer;
  $('connect').onclick = () => connect(info.ice);
  if (!info.operate && peer) disconnect();
  if (['pending_payment','pending_approval','scheduled','active'].includes(info.status)) retry = setTimeout(refresh, 5000);
}
async function refresh() {
  clearTimeout(retry);
  try { await showSession(); } catch(error) { disconnect(); message(error.message); retry = setTimeout(refresh, 10000); }
}
$('copy').onclick = async () => {
  try { await navigator.clipboard.writeText(location.href); $('copy').textContent = 'Link copied'; }
  catch { message('Copy the private link from your address bar.'); }
};
for (const btn of $('drive').querySelectorAll('button')) {
  const start = () => { stop(); send(btn.dataset.drive); repeat=setInterval(() => send(btn.dataset.drive),120); };
  btn.onpointerdown = e => { btn.setPointerCapture(e.pointerId); start(); };
  btn.onlostpointercapture = btn.onpointerup = btn.onpointercancel = stop;
  btn.onkeydown = e => { if ([' ', 'Enter'].includes(e.key) && !e.repeat) { e.preventDefault(); start(); } };
  btn.onkeyup = stop;
}
window.addEventListener('blur', stop);
document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
window.addEventListener('pagehide', disconnect);
window.addEventListener('hashchange', () => location.reload());
if (route === 'station' && /^\d+$/.test(id)) showStation().catch(e => message(e.message));
else if (route === 'session' && /^\d+$/.test(id) && token) refresh();
else message('Open a station booking link or your private reservation link.');
