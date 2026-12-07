import {$, $$, api, esc, state, go, ICON, labelName, timeOf, timeSec, toast, camName} from './app.js';
import {MultiView} from './multiview.js';

const ALL = 'all';   // every camera on one timeline
let multi = null;
const remember = v => { try { localStorage.setItem('bb.rec.cam', v); } catch { /* private mode */ } };
const remembered = () => { try { return localStorage.getItem('bb.rec.cam'); } catch { return null; } };

// Timeline zoom: the whole day down to one minute. The window (view) is independent of the
// playhead and follows it when playback runs off the edge.
const ZOOMS = [[86400, '24 h'], [21600, '6 h'], [3600, '1 h'], [900, '15 m'], [300, '5 m'], [60, '1 m']];
const MIN_SPAN = 30, DAY = 86400;
const RATES = [0.25, 0.5, 1, 2, 4, 8];
let root, shell, timer, keyHandler, fineTimer;
let cam, dayStart, view = {a: 0, span: DAY}, playhead = null, tl = null;
let segs = [], si = -1, pendingOffset = 0, dragging = false;
let rate = 1, frameDur = 0.05;
// Motion activity (0-10000 = share of the picture that moved): the whole day in 5 s steps,
// plus 1 s detail around what's on screen when zoomed in to an hour or less.
let mDay = null, mFine = null;

const now = () => Date.now() / 1000;
const startOfDay = ts => { const d = new Date(ts * 1000); return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000; };
const isoDay = ts => { const d = new Date(ts * 1000); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };

export async function mount(view, route, sh) {
  if (multi) { multi.destroy(); multi = null; }   // left over from a mount that was cut short
  root = view; shell = sh;
  root.innerHTML = `
    <div class="rec-bar">
      <select id="cam" aria-label="Camera">${state.cameras.length > 1 ? `<option value="${ALL}">All cameras</option>` : ''}${state.cameras.map(c => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('')}</select>
      <span class="daynav"><button class="btn quiet" id="prev" aria-label="Previous day">${ICON.back}</button>
      <input type="date" id="day" aria-label="Day">
      <button class="btn quiet" id="next" aria-label="Next day" style="transform:scaleX(-1)">${ICON.back}</button></span>
      <div class="seg" id="zoom" role="group" aria-label="Timeline zoom">${ZOOMS.map(([z, t]) => `<button data-z="${z}" aria-pressed="${z === DAY}">${t}</button>`).join('')}</div>
      <button class="btn" id="latest">Latest</button>
      <div class="spacer"></div>
      <button class="btn" id="miss" title="Something was in view here but wasn't detected">Report a missed detection</button>
      <button class="btn" id="save" title="Download 5 minutes starting at the playhead">${ICON.download}Save 5 minutes</button>
    </div>
    <dialog class="sheet" id="missdlg" style="width:min(460px,94vw)" aria-labelledby="miss-title"><form class="form" style="padding:18px" method="dialog">
      <h2 id="miss-title" style="font-size:var(--step-1);margin:0">Report a missed detection</h2>
      <p id="miss-when"></p>
      <label class="field">What was missed<select name="label">${['person', 'car', 'truck', 'motorcycle', 'bicycle', 'dog', 'cat', 'raccoon', 'opossum', 'skunk', 'other']
        .map(l => `<option value="${l}">${l === 'other' ? 'Something else' : esc(labelName(l))}</option>`).join('')}</select></label>
      <label class="field">Note (optional)<input type="text" name="note" maxlength="300" placeholder="e.g. walked along the fence in the dark"></label>
      <div style="display:flex;gap:10px"><button class="btn primary" value="send">Report it</button><button class="btn quiet" value="cancel">Cancel</button></div>
    </form></dialog>
    <div class="player"><video id="v" playsinline controls></video><div class="multi" id="multi" hidden></div><div class="msg" id="pmsg" hidden></div></div>
    <div class="mctl"><button class="btn" id="mplay" aria-pressed="false" hidden>${ICON.play}<span>Play</span></button>
      <div class="seg" id="mrate" role="group" aria-label="Speed">${RATES.map(r => `<button data-r="${r}" aria-pressed="${r === 1}">${r === 0.25 ? '¼' : r === 0.5 ? '½' : r}×</button>`).join('')}</div>
      <span class="muted" id="mhint" hidden>Select a camera to watch it on its own.</span>
      <span class="spacer"></span><button class="btn quiet wide-only" id="keys" title="Keyboard shortcuts (?)">Keyboard shortcuts</button></div>
    <div class="clock"><b id="clock">–</b><span class="muted" id="clockday"></span></div>
    <div class="scrub" id="scrub" role="slider" tabindex="0" aria-label="Recording timeline. Scroll or pinch to zoom."></div>
    <dialog class="sheet" id="keydlg" style="width:min(520px,94vw)" aria-labelledby="keys-title"><div class="form" style="padding:18px 20px">
      <h2 id="keys-title" style="font-size:var(--step-1);margin:0">Keyboard shortcuts</h2>
      <dl class="keys">${[['Space or K', 'Play or pause'], ['← →', 'Back or forward 5 seconds'], ['Shift + ← →', 'Back or forward 1 minute'],
        [', .', 'One frame back or forward (pauses)'], ['[ ]', 'Slower or faster'], ['N, Shift + N', 'Next or previous event'],
        ['M, Shift + M', 'Next or previous movement, detected or not'], ['+ −', 'Zoom the timeline in or out'], ['0', 'Show the whole day'],
        ['Home, End', 'Start of the day, latest recording'], ['F', 'Full screen'], ['?', 'This list']]
        .map(([k, d]) => `<dt>${k.split(', ').map(x => `<kbd>${esc(x)}</kbd>`).join(' ')}</dt><dd>${esc(d)}</dd>`).join('')}</dl>
      <div><button class="btn" id="keys-x" type="button">Close</button></div></div></dialog>
    <div class="axis" id="axis"></div>
    <p class="scrub-legend muted"><span class="lg ev"></span>Events (coloured by object) <span class="lg mo"></span>Movement <span class="lg rc"></span>Recorded
      <span class="wide-only">· Scroll to zoom, Shift+scroll to move along</span></p>

    <section class="rec-events"><h2>Events in view</h2><div class="chips" id="evlist"></div></section>
    <div class="tip" id="tip" hidden></div>`;

  const q = route.query;
  const okCam = c => c && (state.camById[c] || (c === ALL && state.cameras.length > 1));
  cam = okCam(q.get('cam')) ? q.get('cam') : okCam(remembered()) ? remembered() : (state.cameras[0] || {}).id;
  if (!cam) { root.innerHTML = '<div class="empty"><h2>No cameras yet</h2>Add cameras under Settings.</div>'; return; }
  const t = Number(q.get('t')) || null;
  dayStart = startOfDay(t || now());
  $('#cam', root).value = cam;
  $('#day', root).value = isoDay(dayStart);
  $('#day', root).max = isoDay(now());

  $('#cam', root).onchange = e => { cam = e.target.value; remember(cam); syncUrl(); setMode(); reload(playhead); };
  $('#mplay', root).onclick = () => { if (multi) { multi.setPlaying(!multi.playing); showMultiPlaying(); } };
  for (const b of $$('#mrate button', root)) b.onclick = () => setRate(+b.dataset.r);
  $('#keys', root).onclick = () => $('#keydlg', root).showModal();
  $('#keys-x', root).onclick = () => $('#keydlg', root).close();
  keyHandler = onKey;
  document.addEventListener('keydown', keyHandler);
  $('#day', root).onchange = e => { const [y, m, d] = e.target.value.split('-').map(Number);
    if (!y) return; dayStart = new Date(y, m - 1, d).getTime() / 1000; syncUrl(); reload(null); };
  $('#prev', root).onclick = () => shiftDay(-1);
  $('#next', root).onclick = () => shiftDay(1);
  $('#latest', root).onclick = () => { dayStart = startOfDay(now()); $('#day', root).value = isoDay(dayStart); reload(null, true); };
  for (const b of $$('#zoom button', root)) b.onclick = () => setSpan(+b.dataset.z, playhead ?? view.a + view.span / 2, 0.5);
  $('#save', root).onclick = save;
  $('#miss', root).onclick = () => {
    if (cam === ALL) { toast('Pick the camera first: select it in the grid.'); return; }
    if (playhead == null) { toast('Pick the moment on the timeline first.'); return; }
    const v = $('#v', root); v.pause();
    $('#miss-when', root).textContent = `${state.camById[cam].name}, ${new Date(playhead * 1000).toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', second: '2-digit'})}. 10 seconds either side are kept for testing.`;
    $('#missdlg', root).showModal();
  };
  $('#missdlg', root).addEventListener('close', async () => {
    const d = $('#missdlg', root);
    if (d.returnValue !== 'send') return;
    const f = $('form', d);
    try {
      await api('/api/misses', {method: 'POST', body: {camera: cam, ts: playhead, label: f.label.value, note: f.note.value}});
      f.reset(); toast('Reported. It will be part of the next test-set export.');
    } catch (e) { toast(e.message); }
  });

  const v = $('#v', root);
  v.addEventListener('loadedmetadata', () => {
    v.playbackRate = v.defaultPlaybackRate = rate;
    if (pendingOffset) { v.currentTime = Math.min(pendingOffset, Math.max(0, v.duration - 0.3)); pendingOffset = 0; }
  });
  v.addEventListener('ended', nextSegment);
  measureFrames(v);
  v.addEventListener('timeupdate', () => {
    if (!root || si < 0 || dragging) return;
    playhead = segs[si].start + v.currentTime;
    if (playhead >= dayStart + 86400) { dayStart = startOfDay(playhead); $('#day', root).value = isoDay(dayStart); loadTimeline(); }
    drawHead();
  });
  v.addEventListener('error', () => {
    if (si < 0) return;
    if (v.error && v.error.code === 4) {   // format, not a damaged file: every minute will fail the same way
      showMsg("This browser can't play this camera's recordings (H.265 video). Safari, or Chrome and Edge on a computer with " +
              "H.265 hardware decoding, can. Saving 5 minutes still works.");
      return;
    }
    nextSegment();
  });

  wireScrub();
  setMode();
  await reload(t, !t);
  timer = setInterval(() => { if (!document.hidden && dayStart === startOfDay(now())) { loadTimeline(); loadMotion(); } }, 30000);
  addEventListener('resize', draw);
}

export function update(route) {
  const q = route.query, t = Number(q.get('t')) || null, c = q.get('cam');
  if (c && (state.camById[c] || c === ALL) && (c !== cam || t)) {
    cam = c; $('#cam', root).value = cam; setMode();
    if (t) { dayStart = startOfDay(t); $('#day', root).value = isoDay(dayStart); }
    reload(t);
  }
}

export function unmount() {
  clearInterval(timer); clearTimeout(fineTimer);
  document.removeEventListener('keydown', keyHandler);
  removeEventListener('resize', draw);
  if (multi) { multi.destroy(); multi = null; }
  const v = root && $('#v', root);
  if (v) { v.pause(); v.removeAttribute('src'); v.load(); }
  root = null;
}

function syncUrl() {
  history.replaceState(null, '', `#/recordings?cam=${encodeURIComponent(cam)}`);
}

function shiftDay(n) {
  const d = new Date(dayStart * 1000); d.setDate(d.getDate() + n);
  const s = d.getTime() / 1000;
  if (s > now()) return;
  dayStart = s; $('#day', root).value = isoDay(dayStart); reload(null);
}

async function reload(t, latest = false) {
  segs = []; si = -1; mDay = mFine = null;
  view = {a: dayStart, span: view.span};
  if (view.span < DAY && (t || latest)) view.a = (t || now()) - view.span / 2;
  clampView();
  loadMotion();
  await loadTimeline();
  if (!tl) return;
  if (t && t >= dayStart && t < dayStart + 86400) return seek(t, true);
  if (latest || !tl.recorded.length) {
    const last = tl.recorded.length ? tl.recorded[tl.recorded.length - 1][1] : null;
    if (last) return seek(Math.max(tl.recorded[tl.recorded.length - 1][0], last - 30), false);
  } else if (tl.recorded.length) {
    return seek(tl.recorded[0][0], false);
  }
  playhead = null;
  showMsg(tl.recorded.length ? '' : 'Nothing was recorded on this camera that day.');
  draw();
}

async function loadTimeline() {
  try {
    if (cam === ALL) {
      const all = await Promise.all(state.cameras.map(c =>
        api(`/api/timeline?camera=${encodeURIComponent(c.id)}&start=${dayStart}&end=${dayStart + 86400}`)
          .then(r => ({...r, events: r.events.map(e => ({...e, camera: c.id}))}))));
      const recorded = all.flatMap(r => r.recorded).sort((a, b) => a[0] - b[0]);
      tl = {recorded: recorded.reduce((m, r) => {   // union, so the bar shows when any camera recorded
        const last = m[m.length - 1];
        if (last && r[0] <= last[1] + 1) last[1] = Math.max(last[1], r[1]); else m.push([...r]);
        return m; }, []), events: all.flatMap(r => r.events).sort((a, b) => a.start - b.start)};
    } else {
      tl = await api(`/api/timeline?camera=${encodeURIComponent(cam)}&start=${dayStart}&end=${dayStart + 86400}`);
    }
  } catch (e) { if (e.status !== 401) toast(e.message); tl = null; return; }
  draw();
}

// One camera with its own controls, or all of them in a grid on one clock.
function setMode() {
  const all = cam === ALL, v = $('#v', root);
  $('#multi', root).hidden = !all; v.hidden = all; $('#mplay', root).hidden = !all; $('#mhint', root).hidden = !all;
  $('.player', root).classList.toggle('grid', all);
  $('.player', root).style.setProperty('--rows', Math.ceil(state.cameras.length / 2));
  if (all && !multi) {
    v.pause(); v.removeAttribute('src'); v.load(); segs = []; si = -1;
    setTimeout(() => multi && multi.setRate(rate));
    multi = new MultiView($('#multi', root), state.cameras, {
      onTime: t => { if (dragging || t == null) return; playhead = t;
        if (playhead >= dayStart + 86400) { dayStart = startOfDay(playhead); $('#day', root).value = isoDay(dayStart); loadTimeline(); }
        drawHead(); },
      onOpen: (c, t) => go(`#/recordings?cam=${encodeURIComponent(c)}&t=${Math.floor(t || playhead || now())}`),
      onCaughtUp: () => { showMultiPlaying(); toast('Caught up with the recordings. The newest minute appears once it has been saved.'); },
    });
  } else if (!all && multi) { multi.destroy(); multi = null; }
}
function showMultiPlaying() {
  const b = $('#mplay', root); if (!b || !multi) return;
  b.setAttribute('aria-pressed', multi.playing);
  b.innerHTML = multi.playing ? `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 5h3v14H7zM14 5h3v14h-3z" fill="currentColor"/></svg><span>Pause</span>`
                              : `${ICON.play}<span>Play</span>`;
}

function clampView() {
  view.span = Math.min(DAY, Math.max(MIN_SPAN, view.span));
  view.a = Math.max(dayStart, Math.min(view.a, dayStart + DAY - view.span));
}
function win() { return [view.a, view.a + view.span]; }

// Zoom so that time `t` stays at the same place (fraction `at` across the timeline).
function setSpan(span, t, at) {
  view.span = Math.min(DAY, Math.max(MIN_SPAN, span));
  view.a = t - at * view.span;
  clampView();
  for (const x of $$('#zoom button', root)) x.setAttribute('aria-pressed', Math.abs(+x.dataset.z - view.span) < 1);
  draw();
  scheduleFine();
}

// ---------- motion activity ----------
const camsShown = () => cam === ALL ? state.cameras.map(c => c.id) : [cam];
const mergeMax = rs => rs.reduce((m, r) => { if (!m) return {...r, levels: [...r.levels]};
  r.levels.forEach((v, i) => { if (v > m.levels[i]) m.levels[i] = v; }); return m; }, null);

async function loadMotion() {
  const day = dayStart, c = cam;
  try {
    const rs = await Promise.all(camsShown().map(id =>
      api(`/api/motion?camera=${encodeURIComponent(id)}&start=${day}&end=${day + DAY}&step=5`)));
    if (day !== dayStart || c !== cam) return;
    mDay = mergeMax(rs);
    drawActivity();
  } catch { /* the graph is optional */ }
  scheduleFine();
}

function scheduleFine() {
  clearTimeout(fineTimer);
  if (view.span > 3600) return;
  fineTimer = setTimeout(async () => {
    const pad = view.span * 0.5, a = Math.floor(view.a - pad), b = Math.ceil(view.a + view.span + pad), c = cam;
    if (mFine && mFine.cam === c && mFine.start <= view.a && mFine.start + mFine.levels.length >= view.a + view.span) return;
    try {
      const rs = await Promise.all(camsShown().map(id => api(`/api/motion?camera=${encodeURIComponent(id)}&start=${a}&end=${b}&step=1`)));
      if (c !== cam) return;
      mFine = {...mergeMax(rs), cam: c};
      drawActivity();
    } catch { /* keep the coarse graph */ }
  }, 200);
}

// Peak movement between t0 and t1, from the finest data that covers it.
function levelBetween(t0, t1) {
  const src = mFine && mFine.cam === cam && t0 >= mFine.start && t1 <= mFine.start + mFine.levels.length * mFine.step ? mFine : mDay;
  if (!src) return 0;
  const i0 = Math.max(0, Math.floor((t0 - src.start) / src.step)), i1 = Math.min(src.levels.length, Math.max(i0 + 1, Math.ceil((t1 - src.start) / src.step)));
  let m = 0;
  for (let i = i0; i < i1; i++) if (src.levels[i] > m) m = src.levels[i];
  return m;
}
// Log scale: a person across the yard (~0.1% of the picture) still shows, a truck doesn't flatten everything.
const heightOf = l => l <= 0 ? 0 : Math.max(0.1, Math.min(1, Math.log10(1 + l) / 4));
const pctText = l => l >= 1000 ? `${Math.round(l / 100)}%` : l >= 10 ? `${(l / 100).toFixed(1)}%` : l > 0 ? 'under 0.1%' : 'none';

function drawActivity() {
  const c = root && $('#scrub canvas', root);
  if (!c) return;
  const dpr = devicePixelRatio || 1, w = Math.round(c.clientWidth * dpr), h = Math.round(c.clientHeight * dpr);
  if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
  const g = c.getContext('2d');
  g.clearRect(0, 0, w, h);
  if (!mDay && !mFine) return;
  const [a, b] = win(), per = (b - a) / w, col = Math.max(1, Math.round(dpr));
  g.fillStyle = '#7F98AB';
  for (let x = 0; x < w; x += col) {
    const l = levelBetween(a + x * per, a + (x + col) * per);
    if (!l) continue;
    const bh = Math.max(dpr, heightOf(l) * h);
    g.fillRect(x, h - bh, col, bh);
  }
}

// ---------- timeline ----------
const STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600];

function draw() {
  if (!root || !tl) return;
  const [a, b] = win(), pct = t => ((t - a) / (b - a) * 100);
  const clip = (s, e) => [Math.max(s, a), Math.min(e, b)];
  let html = '<canvas class="act" aria-hidden="true"></canvas>';
  for (const [s, e] of tl.recorded) {
    const [x, y] = clip(s, e); if (y <= x) continue;
    html += `<i class="rec" style="left:${pct(x)}%;width:${Math.max(0.12, pct(y) - pct(x))}%"></i>`;
  }
  const inView = tl.events.filter(e => e.start < b && (e.end ?? now()) > a);
  for (const e of inView) {
    const [x, y] = clip(e.start, e.end ?? now());
    html += `<button class="tick k-${esc(e.label)}" data-t="${e.start}" tabindex="-1" aria-label="${esc(labelName(e.label))} at ${timeOf(e.start)}"
      style="left:${pct(x)}%;width:${Math.max(0, pct(y) - pct(x))}%"></button>`;
  }
  html += '<i class="hover" hidden></i><i class="head" hidden></i>';
  const scrub = $('#scrub', root);
  scrub.innerHTML = html;
  drawActivity();

  const width = scrub.clientWidth || 600, minPx = width < 600 ? 90 : 80;
  const step = STEPS.find(st => st / (b - a) * width >= minPx) || 21600;
  const fmt = step < 60 ? timeSec : timeOf;
  let ticks = '';
  for (let t = Math.ceil(a / step) * step; t <= b; t += step) {
    const p = pct(t); if (p < 3 || p > 97) continue;
    ticks += `<span style="left:${p}%">${fmt(t)}</span>`;
  }
  $('#axis', root).innerHTML = ticks;
  $('#evlist', root).innerHTML = inView.length ? inView.slice(0, 60).map(e =>
    `<button class="chip k-${esc(e.label)}" data-t="${e.start}"><span class="kind">${esc(labelName(e.label))}</span> ${timeOf(e.start)}${e.camera ? `, ${esc(camName(e.camera))}` : ''}</button>`).join('')
    : '<span class="muted">No events in this stretch.</span>';
  for (const c of $$('#evlist .chip', root)) c.onclick = () => seek(+c.dataset.t - 3, true);
  drawHead();
}

function drawHead() {
  if (!root) return;
  const head = $('#scrub .head', root);
  if (!head) return;
  let [a, b] = win();
  if (playhead != null && !dragging && (playhead < a || playhead > b) && playhead >= dayStart && playhead < dayStart + DAY) {
    // Playback ran off the edge: move the window along with it.
    view.a = playhead - (playhead > b ? 0.1 : 0.9) * view.span;
    clampView(); draw(); scheduleFine();
    return;
  }
  if (playhead == null || playhead < a || playhead > b) {
    head.hidden = true;
  } else {
    head.hidden = false;
    head.style.left = `${(playhead - a) / (b - a) * 100}%`;
  }
  $('#clock', root).textContent = playhead == null ? '–' : timeSec(playhead);
  $('#clockday', root).textContent = playhead == null ? '' :
    new Date(playhead * 1000).toLocaleDateString([], {weekday: 'long', month: 'long', day: 'numeric'});
  const s = $('#scrub', root);
  if (playhead != null) s.setAttribute('aria-valuetext', timeSec(playhead));
}

function timeAt(x) {
  const r = $('#scrub', root).getBoundingClientRect(), [a, b] = win();
  return a + Math.min(1, Math.max(0, (x - r.left) / r.width)) * (b - a);
}

function wireScrub() {
  const s = $('#scrub', root), tip = $('#tip', root);
  const pts = new Map();   // pointers down: one drags the playhead, two pinch-zoom
  let pinch = null;
  s.addEventListener('pointerdown', e => {
    s.setPointerCapture(e.pointerId);
    pts.set(e.pointerId, e.clientX);
    if (pts.size === 2) {        // second finger: stop scrubbing, start pinching
      dragging = false;
      const [x1, x2] = [...pts.values()];
      pinch = {d: Math.abs(x2 - x1) || 1, span: view.span, t: timeAt((x1 + x2) / 2), r: s.getBoundingClientRect()};
      return;
    }
    dragging = true;
    playhead = e.target.dataset.t ? +e.target.dataset.t - 3 : timeAt(e.clientX);
    drawHead();
  });
  s.addEventListener('pointermove', e => {
    if (pts.has(e.pointerId)) pts.set(e.pointerId, e.clientX);
    if (pinch && pts.size === 2) {
      const [x1, x2] = [...pts.values()], mid = (x1 + x2) / 2;
      view.span = Math.min(DAY, Math.max(MIN_SPAN, pinch.span * pinch.d / (Math.abs(x2 - x1) || 1)));
      view.a = pinch.t - (mid - pinch.r.left) / pinch.r.width * view.span;
      clampView(); draw(); scheduleFine();
      return;
    }
    const t = timeAt(e.clientX), hov = $('.hover', s), r = s.getBoundingClientRect();
    hov.hidden = false; hov.style.left = `${e.clientX - r.left}px`;
    const px = (b => (b[1] - b[0]) / r.width)(win());
    tip.hidden = false;
    tip.textContent = e.target.dataset.t ? `${labelName((e.target.className.match(/k-(\w+)/) || [])[1] || '')} ${timeOf(+e.target.dataset.t)}`
      : `${timeSec(t)} · movement ${pctText(levelBetween(t - 2 * px, t + 2 * px))}`;
    tip.style.left = `${Math.min(e.clientX + 12, innerWidth - 220)}px`; tip.style.top = `${r.top - 30}px`;
    if (dragging) { playhead = t; drawHead(); }
  });
  s.addEventListener('pointerleave', () => { tip.hidden = true; const h = $('.hover', s); if (h) h.hidden = true; });
  const end = e => {
    pts.delete(e.pointerId);
    if (pinch) { if (pts.size < 2) pinch = null; return; }
    if (!dragging) return;
    dragging = false; seek(playhead, true);
  };
  s.addEventListener('pointerup', end);
  s.addEventListener('pointercancel', end);
  // Mouse wheel / trackpad: up-down zooms around the pointer, sideways (or Shift) moves along.
  s.addEventListener('wheel', e => {
    e.preventDefault();
    const r = s.getBoundingClientRect(), sideways = e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY);
    if (sideways) {
      view.a += (e.shiftKey ? e.deltaY || e.deltaX : e.deltaX) / r.width * view.span;
      clampView(); draw(); scheduleFine();
    } else {
      const at = (e.clientX - r.left) / r.width;
      setSpan(view.span * Math.exp(e.deltaY * (e.deltaMode ? 0.05 : 0.002)), timeAt(e.clientX), at);
    }
  }, {passive: false});
}

// ---------- keyboard ----------
function onKey(e) {
  if (!root || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.closest('input, select, textarea, [contenteditable]')) return;
  const dlg = $('#keydlg', root);
  if ($('dialog[open]', root) && !(dlg.open && (e.key === '?' || e.key === 'Escape'))) return;
  const k = e.key, v = $('#v', root);
  const act = fn => { e.preventDefault(); fn(); };
  if (k === ' ' || k === 'k' || k === 'K') {
    if (e.target.closest('button') && k === ' ') return;   // let Space press the focused button
    return act(togglePlay);
  }
  if (k === 'ArrowLeft' || k === 'ArrowRight') {
    if (e.target.closest('video')) return;   // the video's own controls handle arrows when focused
    return act(() => jump((k === 'ArrowRight' ? 1 : -1) * (e.shiftKey ? 60 : 5)));
  }
  if (k === ',' || k === '.') return act(() => stepFrame(k === '.' ? 1 : -1));
  if (k === '[' || k === ']') return act(() => { const i = RATES.indexOf(rate); setRate(RATES[Math.max(0, Math.min(RATES.length - 1, i + (k === ']' ? 1 : -1)))], true); });
  if (k === 'n' || k === 'N') return act(() => nextEvent(k === 'n' ? 1 : -1));
  if (k === 'm' || k === 'M') return act(() => nextMotion(k === 'm' ? 1 : -1));
  if (k === '+' || k === '=') return act(() => setSpan(view.span / 2, playhead ?? view.a + view.span / 2, playhead != null ? (playhead - view.a) / view.span : 0.5));
  if (k === '-' || k === '_') return act(() => setSpan(view.span * 2, playhead ?? view.a + view.span / 2, playhead != null ? (playhead - view.a) / view.span : 0.5));
  if (k === '0') return act(() => setSpan(DAY, dayStart, 0));
  if (k === 'Home') return act(() => tl && tl.recorded.length && seek(tl.recorded[0][0], true));
  if (k === 'End') return act(() => $('#latest', root).click());
  if (k === 'f' || k === 'F') return act(() => { const el = multi ? $('.player', root) : v;
    if (document.fullscreenElement) document.exitFullscreen(); else if (el.requestFullscreen) el.requestFullscreen().catch(() => {}); });
  if (k === '?') return act(() => { if (dlg.open) dlg.close(); else dlg.showModal(); });
}

function togglePlay() {
  if (multi) { multi.setPlaying(!multi.playing); showMultiPlaying(); return; }
  const v = $('#v', root);
  if (si < 0) { if (playhead != null) seek(playhead, true); return; }
  if (v.paused) v.play().catch(() => {}); else v.pause();
}

// Move by `d` seconds: inside the loaded minute it's instant, otherwise load the right one.
function jump(d) {
  if (playhead == null) return;
  const t = playhead + d, v = $('#v', root);
  if (!multi && si >= 0 && t >= segs[si].start && t < segs[si].end - 0.05 && v.readyState >= 1) {
    v.currentTime = t - segs[si].start; playhead = t; drawHead(); return;
  }
  seek(t, multi ? multi.playing : !v.paused);
}

function stepFrame(dir) {
  if (multi) { multi.setPlaying(false); showMultiPlaying(); jump(dir * 0.2); return; }
  const v = $('#v', root);
  if (si < 0 || v.readyState < 1) return;
  v.pause();
  const t = v.currentTime + dir * frameDur;
  if (t < 0 || t > v.duration) { jump(dir * frameDur); return; }
  v.currentTime = t;
  playhead = segs[si].start + t; drawHead();
}

// Frame length of what's playing. Two estimates, both never shorter than a real frame: decoded
// frames per second of video while playing, and the smallest gap between frames shown on
// screen. The smaller wins, snapped to a common camera rate (a busy device skips frames, which
// only ever makes an estimate longer).
const FPS = [5, 8, 10, 12, 12.5, 15, 20, 24, 25, 30, 50, 60];
const snapDur = d => 1 / FPS.reduce((best, r) => Math.abs(1 / r - d) < Math.abs(1 / best - d) ? r : best);
function measureFrames(v) {
  let mark = null, byCount = Infinity, byGap = Infinity;
  const update = () => { const d = Math.min(byCount, byGap); if (d < 1) frameDur = snapDur(d); };
  const reset = () => { mark = null; };
  v.addEventListener('seeking', reset);
  v.addEventListener('emptied', reset);
  v.addEventListener('timeupdate', () => {
    const q = v.getVideoPlaybackQuality && v.getVideoPlaybackQuality();
    if (!q || v.paused || v.seeking || v.playbackRate !== 1) { mark = null; return; }
    if (!mark) { mark = {f: q.totalVideoFrames, t: v.currentTime}; return; }
    const dt = v.currentTime - mark.t, df = q.totalVideoFrames - mark.f;
    if (dt < 1) return;
    if (dt < 4 && df > 0) { byCount = dt / df; update(); }
    mark = {f: q.totalVideoFrames, t: v.currentTime};
  });
  if ('requestVideoFrameCallback' in HTMLVideoElement.prototype) {
    // Gaps between shown frames are whole frames, or several when frames were skipped, plus a
    // little timestamp jitter: take the median of the gaps close to the smallest one.
    let last = null;
    const gaps = [];
    const cb = (_, meta) => {
      if (last != null && !v.seeking && v.playbackRate === 1) {
        const d = meta.mediaTime - last;
        if (d > 0.012 && d < 0.5) {
          gaps.push(d); if (gaps.length > 80) gaps.shift();
          if (gaps.length >= 8) {
            const lo = Math.min(...gaps), near = gaps.filter(g => g < lo * 1.6).sort((x, y) => x - y);
            byGap = near[near.length >> 1]; update();
          }
        }
      }
      last = meta.mediaTime;
      if (root) v.requestVideoFrameCallback(cb);
    };
    v.requestVideoFrameCallback(cb);
    v.addEventListener('seeking', () => { last = null; });
  }
}

function setRate(r, announce = false) {
  rate = r;
  for (const x of $$('#mrate button', root)) x.setAttribute('aria-pressed', +x.dataset.r === r);
  if (multi) multi.setRate(r);
  const v = $('#v', root);
  v.playbackRate = v.defaultPlaybackRate = r;
  if (announce) toast(`Speed ${r}×`, 1200);
}

function nextEvent(dir) {
  if (!tl || playhead == null) return;
  const evs = tl.events;
  const e = dir > 0 ? evs.find(x => x.start > playhead + 4) : [...evs].reverse().find(x => x.start < playhead - 1);
  if (e) seek(e.start - 3, true);
  else toast(dir > 0 ? 'No later events this day' : 'No earlier events this day', 1800);
}

// Start of the next (or previous) stretch of movement, detected or not. A stretch starts
// after at least 10 s of quiet; very faint flicker (under 0.03% of the picture) is ignored.
function nextMotion(dir) {
  if (!mDay || playhead == null) return;
  const L = mDay.levels, st = mDay.step, on = i => L[i] >= 3;
  const starts = i => on(i) && !on(i - 1) && !on(i - 2);
  // Searching forward starts just past the playhead's own stretch (we land 2 s before a start).
  let i = Math.floor((playhead - mDay.start) / st);
  if (dir > 0) { for (i = Math.floor((playhead + 3 - mDay.start) / st) + 1; i < L.length; i++) if (starts(i)) break; }
  else { for (i -= 2; i >= 0; i--) if (starts(i)) break; }
  if (i < 0 || i >= L.length) { toast(dir > 0 ? 'No more movement this day' : 'No earlier movement this day', 1800); return; }
  seek(mDay.start + i * st - 2, true);
}

function showMsg(text) {
  const m = $('#pmsg', root);
  m.textContent = text; m.hidden = !text;
}

async function seek(t, play) {
  playhead = t; drawHead();
  if (multi) { showMsg(''); await multi.seek(t, play); showMultiPlaying(); draw(); return; }
  const v = $('#v', root);
  let got;
  try { got = await api(`/api/segments?camera=${encodeURIComponent(cam)}&start=${t - 180}&end=${t + 6 * 3600}`); }
  catch (e) { if (e.status !== 401) toast(e.message); return; }
  segs = got;
  si = segs.findIndex(s => s.end > t);
  if (si < 0) {
    v.removeAttribute('src'); v.load();
    showMsg(t > now() - 120 ? "That's the latest minute: it's still being recorded. It'll be ready shortly."
                            : 'Nothing was recorded at that time.');
    return;
  }
  showMsg('');
  pendingOffset = Math.max(0, t - segs[si].start);
  if (segs[si].start > t) playhead = segs[si].start;   // jumped over a gap
  v.src = `/media/recording/${segs[si].id}.mp4`;
  if (play) v.play().catch(() => {});
  draw();
}

async function nextSegment() {
  if (!root) return;
  const v = $('#v', root);
  if (si + 1 < segs.length) {
    si++; pendingOffset = 0;
    v.src = `/media/recording/${segs[si].id}.mp4`;
    v.play().catch(() => {});
    return;
  }
  // Reached the end of what we fetched: look for newer segments (live edge).
  const after = si >= 0 ? segs[si].end : playhead;
  try {
    const more = await api(`/api/segments?camera=${encodeURIComponent(cam)}&start=${after - 1}&end=${after + 6 * 3600}`);
    const fresh = more.filter(s => s.start >= after - 1 && (si < 0 || s.id !== segs[si].id));
    if (fresh.length) { segs = fresh; si = 0; pendingOffset = 0; v.src = `/media/recording/${segs[0].id}.mp4`; v.play().catch(() => {}); return; }
  } catch { /* fall through */ }
  showMsg('Caught up with the recording. The newest minute appears once it has been saved.');
}

function save() {
  if (cam === ALL) { toast('Pick the camera first: select it in the grid.'); return; }
  if (playhead == null) { toast('Pick a moment on the timeline first.'); return; }
  const start = Math.floor(playhead), end = start + 300;
  const a = document.createElement('a');
  a.href = `/media/export.mp4?camera=${encodeURIComponent(cam)}&start=${start}&end=${end}`;
  a.download = '';
  document.body.appendChild(a); a.click(); a.remove();
  toast('Preparing the video. The download starts in a few seconds.');
}
