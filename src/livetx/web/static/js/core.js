// Shared by the audience and operator views: connection to the backend
// (WebSocket with reconnect, or the built-in simulator with ?demo=1), a small
// state store that mirrors docs/INTERFACE.md, and REST helpers.

export const params = new URLSearchParams(location.search);
export const DEMO = params.has('demo') && params.get('demo') !== '0';

const MAX_SEGMENTS = 400; // finals kept in memory per page

function emptyState() {
  return {
    session: null,
    running: false,
    t: 0,
    ready: false,
    config: {
      language: 'de',
      chunk_ms: 560,
      speakers: ['Speaker 1', 'Speaker 2'],
      show_partials: true,
      theme: 'light',
      final_model: 'none',
      audience_mode: 'live', // 'live' | 'story' | 'standby' | 'synthesis'
      layout: 'strip', // 'strip' | 'split'
      images: true,
      standby_title: '', // what standby shows; starts as the name of the event
      next_title: '', // title of the next talk as announced: standby shows it when standby_title is empty
      style: '', // key of the picture style the story stage draws in (one of `styles` in GET /api/programme)
      voice: '', // id of the voice the narration is spoken in ('' for none; one of `store.voices` that is `ready`)
      synthesis_language: 'de', // which version of the synthesis slide the audience display shows
      mics: [true, true], // one switch per microphone: one that is off writes no text (it is still metered and recorded)
      display_language: '', // language of the transcript on the audience display: '' as spoken, 'de' / 'en' translated
    },
    device: { status: 'starting', description: '', channels: 2, overruns: 0, reconnects: 0 },
    alarms: { silence: [false, false], clip: [false, false], mono: false, device: 'ok', overruns: 0, backlog: false },
    models: {},
    error: null, // string if loading the models failed
  };
}

export const store = {
  demo: DEMO,
  conn: 'connecting', // 'connecting' | 'open' | 'reconnecting'
  attempt: 0, // reconnect attempts since the connection was lost
  hello: false, // true once a hello has been received on the current connection
  state: emptyState(), // same object as GET /api/state
  segments: [], // finals of the current session, oldest first
  partials: new Map(), // id -> open partial
  minutes: new Map(), // n -> closed minute
  images: new Map(), // n -> image state of that minute (payload of `minute_image`)
  summary: null, // summary of the session, or null
  synthesis: null, // the slide across the talks of the event (GET /api/synthesis), or null
  voices: [], // the voice library (voice objects of GET /api/voices), drafts included
  recording: null, // the reading that is being recorded for a new voice ({ channel, seconds }), or null
  stage: null, // last heartbeat of the story stage (payload of `stage_status`), or null if it has never reported
  stageAt: 0, // performance.now() at which that heartbeat was received (by the server, for one taken from hello)
  bookmarks: [],
  levels: null,
  stats: null,
  telemetry: null,
  clock: { t: 0, at: performance.now(), running: false, rate: 1 },
};

// ---------------------------------------------------------------- events

const listeners = new Map();

/** Subscribe to one or more event types ('hello', 'partial', 'final',
 *  'segment_dropped', 'translation', 'minute', 'levels', 'alarms', 'stats', 'telemetry',
 *  'session', 'config', 'bookmark', 'state', 'conn', 'image', 'summary',
 *  'summary_play', 'stage', 'voices', 'narration_status', 'synthesis',
 *  'synthesis_play', 'synthesis_narration_status'). 'minute' covers
 *  minute_closed and minute_updated, 'image' is minute_image, 'stage' is
 *  stage_status. */
export function on(types, fn) {
  for (const type of [].concat(types)) {
    if (!listeners.has(type)) listeners.set(type, new Set());
    listeners.get(type).add(fn);
  }
}

function emit(type, payload) {
  const set = listeners.get(type);
  if (!set) return;
  for (const fn of set) {
    try {
      fn(payload);
    } catch (err) {
      console.error(`listener for "${type}" failed`, err);
    }
  }
}

// ----------------------------------------------------------------- clock

/** Best estimate of the current session time in seconds. Extrapolates
 *  between `stats` events so clocks tick smoothly. */
export function sessionTime() {
  const c = store.clock;
  if (!c.running) return c.t;
  return c.t + ((performance.now() - c.at) / 1000) * c.rate;
}

function syncClock(t, running, force) {
  const c = store.clock;
  const est = sessionTime();
  c.running = running;
  if (typeof t !== 'number' || !isFinite(t)) t = est;
  // While running only ever move the anchor forward (or resync after a real
  // gap), so a late `stats` frame cannot make the displayed second step back.
  if (force || !running || t > est || est - t > 1.5 * c.rate) {
    c.t = t;
    c.at = performance.now();
  } else {
    c.t = est;
    c.at = performance.now();
  }
}

// ------------------------------------------------------- applying events

function bySeqStart(a, b) {
  return (a.start ?? 0) - (b.start ?? 0) || (a.seq ?? 0) - (b.seq ?? 0);
}

/** Events of the story stage carry a session id; one for another session
 *  than the one on screen (a late image for an earlier talk) is not ours. */
function foreign(ev) {
  const id = store.state.session?.id;
  return !!(ev.session_id && id && ev.session_id !== id);
}

/** Image state from the two fields a minute payload carries. */
function imageOfMinute(m) {
  return { session_id: m.session_id, n: m.n, status: m.image_status, url: m.image_url || null, caption: null, gen_s: null };
}

/** Is this page older than the pages the service has now? The page carries the
 *  build it was loaded with, every hello the one on disk. One reload per build
 *  at most: a page that cannot get the new one (a proxy, a cache) must not spin. */
function outdated(build) {
  const mine = document.querySelector('meta[name="livetx-build"]')?.content;
  if (!build || !mine || build === mine) return false;
  try {
    if (sessionStorage.getItem('livetx-reloaded-for') === build) return false;
    sessionStorage.setItem('livetx-reloaded-for', build);
  } catch {
    return false; // no storage to remember the attempt in: stay as we are
  }
  return true;
}

/** Apply one server event to the store and notify listeners. */
export function handle(ev) {
  if (!ev || typeof ev.type !== 'string') return;
  const s = store;
  switch (ev.type) {
    case 'hello': {
      if (outdated(ev.build)) {
        location.reload(); // the service has newer pages than this one: run those
        return;
      }
      s.state = { ...emptyState(), ...(ev.state || {}) };
      s.state.config = { ...emptyState().config, ...(ev.state?.config || {}) };
      s.state.alarms = { ...emptyState().alarms, ...(ev.state?.alarms || {}) };
      s.state.device = { ...emptyState().device, ...(ev.state?.device || {}) };
      s.segments = [...(ev.segments || [])].sort(bySeqStart);
      s.partials = new Map((ev.partials || []).map((p) => [p.id, p]));
      s.minutes = new Map((ev.minutes || []).map((m) => [m.n, m]));
      s.images = new Map(
        Array.isArray(ev.images)
          ? ev.images.map((im) => [im.n, im])
          : (ev.minutes || []).filter((m) => m.image_status).map((m) => [m.n, imageOfMinute(m)]),
      );
      s.summary = ev.summary || null;
      s.synthesis = ev.synthesis || null;
      s.voices = Array.isArray(ev.voices) ? ev.voices : [];
      s.recording = ev.recording || null;
      // The heartbeat is `age_s` old by the server's count; from here on its
      // age is measured with this browser's clock (see stageAge).
      s.stage = ev.stage && typeof ev.stage === 'object' ? ev.stage : null;
      s.stageAt = s.stage ? performance.now() - Math.max(0, Number(s.stage.age_s) || 0) * 1000 : 0;
      s.bookmarks = [...(ev.bookmarks || [])];
      s.stats = null;
      s.hello = true;
      syncClock(s.state.t ?? 0, !!s.state.running, true);
      setConn('open');
      emit('hello', ev);
      break;
    }
    case 'partial':
      s.partials.set(ev.id, ev);
      emit('partial', ev);
      break;
    case 'final': {
      ev.at = performance.now(); // when this page got it: it waits a moment for the better translation
      s.partials.delete(ev.id);
      const i = s.segments.findIndex((x) => x.id === ev.id);
      if (i >= 0) s.segments[i] = ev;
      else s.segments.push(ev);
      if (s.segments.length > MAX_SEGMENTS) s.segments.splice(0, s.segments.length - MAX_SEGMENTS);
      emit('final', ev);
      break;
    }
    case 'translation': {
      // the story machine's translation of a finished segment: it replaces the one that came with the text
      const seg = s.segments.find((x) => x.id === ev.id);
      if (!seg || typeof ev.language !== 'string' || typeof ev.text !== 'string') break;
      seg.translation = { ...(seg.translation || {}), [ev.language]: ev.text };
      seg.translation_by = { ...(seg.translation_by || {}), [ev.language]: ev.by || 'stage' };
      emit('translation', seg);
      break;
    }
    case 'segment_dropped':
      s.partials.delete(ev.id);
      emit('segment_dropped', ev);
      break;
    case 'minute_closed':
    case 'minute_updated':
      if (foreign(ev)) break;
      s.minutes.set(ev.n, ev);
      if (ev.image_status && !s.images.has(ev.n)) s.images.set(ev.n, imageOfMinute(ev));
      emit('minute', ev);
      break;
    case 'minute_image':
      if (foreign(ev) || !Number.isInteger(ev.n)) break;
      s.images.set(ev.n, ev);
      emit('image', ev);
      break;
    case 'summary':
      if (foreign(ev)) break;
      s.summary = ev;
      emit('summary', ev);
      break;
    case 'summary_play':
      if (foreign(ev)) break;
      emit('summary_play', ev);
      break;
    case 'narration_status':
      // the story stage has started on a narration ('rendering') or given up on it ('failed')
      if (foreign(ev)) break;
      emit('narration_status', ev);
      break;
    case 'synthesis':
      // the slide across the talks, sent whole on every change (asked for, being made, ready, a line hidden, read out)
      s.synthesis = ev.synthesis || null;
      emit('synthesis', ev);
      break;
    case 'synthesis_play':
    case 'synthesis_narration_status':
      emit(ev.type, ev);
      break;
    case 'voices':
      // the whole voice library, sent on every change
      s.voices = Array.isArray(ev.voices) ? ev.voices : [];
      s.recording = ev.recording || null;
      emit('voices', ev);
      break;
    case 'stage_status': {
      const { type, ...status } = ev;
      s.stage = status;
      s.stageAt = performance.now();
      emit('stage', status);
      break;
    }
    case 'levels':
      s.levels = ev;
      emit('levels', ev);
      break;
    case 'alarms': {
      const { type, ...alarms } = ev;
      s.state.alarms = { ...s.state.alarms, ...alarms };
      if (alarms.device) s.state.device = { ...s.state.device, status: alarms.device };
      if (typeof alarms.overruns === 'number') s.state.device.overruns = alarms.overruns;
      emit('alarms', s.state.alarms);
      break;
    }
    case 'stats':
      s.stats = ev;
      s.state.t = ev.t;
      syncClock(ev.t, s.state.running, false);
      emit('stats', ev);
      break;
    case 'telemetry':
      s.telemetry = ev;
      emit('telemetry', ev);
      break;
    case 'session': {
      s.state.session = ev.session;
      if (ev.event === 'started') {
        s.segments = [];
        s.partials = new Map();
        s.minutes = new Map();
        s.images = new Map();
        s.summary = null;
        s.bookmarks = [];
        s.stats = null;
        s.state.running = true;
        s.state.t = 0;
        syncClock(0, true, true);
      } else if (ev.event === 'stopped') {
        s.state.running = false;
        s.partials = new Map();
        s.state.t = sessionTime();
        syncClock(s.state.t, false, true);
      } else if (ev.event === 'resumed') {
        s.state.running = true;
        syncClock(sessionTime(), true, false);
      }
      emit('session', ev);
      break;
    }
    case 'config':
      s.state.config = { ...s.state.config, ...(ev.config || {}) };
      emit('config', s.state.config);
      break;
    case 'bookmark':
      if (!s.bookmarks.some((b) => b.id === ev.id)) s.bookmarks.push(ev);
      emit('bookmark', ev);
      break;
    case 'state': {
      // Refresh of hello.state: sent by the server when the overall state
      // changes outside the other events (models loaded, loading error),
      // and also the result of polling GET /api/state.
      const st = { ...(ev.state || {}) };
      for (const k of Object.keys(st)) if (st[k] === undefined) delete st[k];
      const base = emptyState();
      s.state = {
        ...s.state,
        ...st,
        config: { ...base.config, ...s.state.config, ...(st.config || {}) },
        alarms: { ...base.alarms, ...s.state.alarms, ...(st.alarms || {}) },
        device: { ...base.device, ...s.state.device, ...(st.device || {}) },
      };
      if (typeof st.running === 'boolean') {
        const stopped = !st.running;
        syncClock(typeof st.t === 'number' ? st.t : sessionTime(), st.running, stopped);
        if (stopped) s.partials = new Map();
      }
      emit('state', s.state);
      break;
    }
    default:
      break; // unknown event types are ignored
  }
}

function setConn(status) {
  if (status === 'open') store.attempt = 0;
  if (store.conn === status && status === 'open') return;
  store.conn = status;
  if (status !== 'open') store.hello = false;
  emit('conn', { status, attempt: store.attempt });
}

// ------------------------------------------------------------ connection

let sim = null; // simulator instance in demo mode
let ws = null;
let lastFrame = 0;
let retryTimer = 0;
const BACKOFF_MS = [500, 1000, 2000, 3000, 5000];
const STALE_MS = 5000; // levels arrive at 10 Hz, so 5 s of nothing = dead link

function openSocket() {
  clearTimeout(retryTimer);
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  let sock;
  try {
    sock = new WebSocket(`${proto}://${location.host}/ws`);
  } catch (err) {
    scheduleRetry();
    return;
  }
  ws = sock;
  lastFrame = performance.now();
  sock.onmessage = (msg) => {
    if (ws !== sock) return;
    lastFrame = performance.now();
    let ev;
    try {
      ev = JSON.parse(msg.data);
    } catch {
      return;
    }
    handle(ev);
  };
  sock.onclose = () => {
    if (ws === sock) dropSocket();
  };
  sock.onerror = () => {
    if (ws === sock) dropSocket();
  };
}

function dropSocket() {
  const sock = ws;
  ws = null;
  if (sock) {
    sock.onmessage = sock.onclose = sock.onerror = null;
    try {
      sock.close();
    } catch {
      /* already closed */
    }
  }
  scheduleRetry();
}

function scheduleRetry() {
  const delay = BACKOFF_MS[Math.min(store.attempt, BACKOFF_MS.length - 1)];
  store.attempt += 1;
  setConn(store.attempt > 1 || store.conn !== 'connecting' ? 'reconnecting' : 'connecting');
  clearTimeout(retryTimer);
  retryTimer = setTimeout(openSocket, delay);
}

async function pollState() {
  if (store.conn !== 'open') return;
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    if (!res.ok) return;
    // Take only what no event other than `state` carries; a response that
    // crosses a `session` or `config` event must not undo it.
    const { ready, error, device, models } = await res.json();
    handle({ type: 'state', state: { ready, error, device, models } });
  } catch {
    /* the WebSocket watchdog deals with a dead server */
  }
}

/** Start the connection (or the simulator). Call once per page. */
export async function connect() {
  if (DEMO) {
    const mod = await import('/static/js/demo.js');
    sim = mod.startDemo({ handle, setConn, params, store });
    return;
  }
  openSocket();
  // Watchdog: a half-open TCP connection never fires onclose by itself.
  setInterval(() => {
    if (ws && ws.readyState === WebSocket.OPEN && performance.now() - lastFrame > STALE_MS) dropSocket();
  }, 1000);
  // The server pushes `state` events when something changes; polling
  // GET /api/state is only a safety net (faster while models load).
  let n = 0;
  setInterval(() => {
    n += 1;
    if (!store.state.ready || n % 5 === 0) pollState();
  }, 2000);
}

// ------------------------------------------------------------------ REST

/** An Error for an answer that is not 2xx: its message is the server's
 *  `detail` (the reason it gives), and it carries the HTTP `status`. */
function httpError(status, statusText, data) {
  const detail = data && data.detail;
  const err = new Error(typeof detail === 'string' && detail ? detail : `${status} ${statusText || ''}`.trim());
  err.status = status;
  return err;
}

/** Send JSON to the API with the given method (POST, PATCH, DELETE).
 *  Resolves with the parsed response, rejects with an Error carrying the
 *  server's `detail` and the HTTP `status`. Simulated locally in demo mode. */
export async function send(method, path, body) {
  if (DEMO) {
    if (!sim) throw new Error('Simulator not ready');
    return sim.request(method, path, body || {});
  }
  const res = await fetch(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  let data = null;
  try {
    data = await res.json();
  } catch {
    /* empty or non-JSON body */
  }
  if (!res.ok) throw httpError(res.status, res.statusText, data);
  return data;
}

/** POST JSON to the API, see `send`. */
export function post(path, body) {
  return send('POST', path, body);
}

/** POST a file as the request body (metadata travels in the query string).
 *  `onProgress` is called with the share that has been sent, 0 to 1. The
 *  promise resolves with the parsed response and rejects like `send`; it has
 *  an `abort()` that gives the upload up (the rejection then has `aborted`).
 *  Simulated locally in demo mode. */
export function upload(path, file, onProgress) {
  if (DEMO) {
    if (!sim) return Object.assign(Promise.reject(new Error('Simulator not ready')), { abort() {} });
    return sim.upload(path, file, onProgress);
  }
  const xhr = new XMLHttpRequest();
  const done = new Promise((resolve, reject) => {
    xhr.open('POST', path);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total > 0 && onProgress) onProgress(e.loaded / e.total);
    };
    xhr.upload.onload = () => onProgress && onProgress(1);
    xhr.onload = () => {
      let data = null;
      try {
        data = JSON.parse(xhr.responseText);
      } catch {
        /* empty or non-JSON body */
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(httpError(xhr.status, xhr.statusText, data));
    };
    xhr.onerror = () => reject(new Error('the connection was lost during the upload'));
    xhr.onabort = () => reject(Object.assign(new Error('upload cancelled'), { aborted: true }));
    xhr.send(file);
  });
  done.abort = () => xhr.abort();
  return done;
}

/** GET JSON from the API. Rejects with an Error if the answer is not 2xx.
 *  Simulated locally in demo mode. */
export async function get(path) {
  if (DEMO) {
    // Asked for while the first hello is handled: the simulator is still starting.
    if (!sim) await new Promise((resolve) => setTimeout(resolve));
    if (!sim) throw new Error('Simulator not ready');
    return sim.get(path);
  }
  const res = await fetch(path, { cache: 'no-store' });
  if (!res.ok) throw httpError(res.status, res.statusText, null);
  return res.json();
}

/** Download an export (md, srt, vtt, json) of the current or most recent session. */
export function downloadExport(fmt) {
  const a = document.createElement('a');
  let revoke = null;
  if (DEMO) {
    if (!sim) return;
    const { blob, filename } = sim.exportFile(fmt);
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    revoke = a.href;
  } else {
    const id = store.state.session?.id;
    a.href = `/api/export/${encodeURIComponent(fmt)}` + (id ? `?session=${encodeURIComponent(id)}` : '');
    a.download = '';
  }
  a.hidden = true;
  document.body.append(a);
  a.click();
  a.remove();
  if (revoke) setTimeout(() => URL.revokeObjectURL(revoke), 10000);
}

// --------------------------------------------------------------- helpers

/** mm:ss (minutes keep counting past 99). */
export function fmtClock(t) {
  if (typeof t !== 'number' || !isFinite(t)) return '--:--';
  const s = Math.max(0, Math.floor(t));
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}

/** Speaker name for a segment or partial, falling back to the configured name. */
export function speakerName(seg) {
  if (seg.speaker) return seg.speaker;
  const names = store.state.config.speakers || [];
  return names[seg.channel] || `Speaker ${(seg.channel ?? 0) + 1}`;
}

/** Number with fixed digits and a proper minus sign; en dash for null. */
export function fmtNum(v, digits = 0) {
  if (v === null || v === undefined || !isFinite(v)) return '–';
  return Number(v).toFixed(digits).replace('-', '−');
}

export function clamp(v, lo, hi) {
  return Math.min(hi, Math.max(lo, v));
}

/** The newest minute that has a picture: by default one that may be shown
 *  (status "done"); with `any` also one the operator has hidden. */
export function latestImage(any = false) {
  let best = null;
  for (const im of store.images.values()) {
    if (!im.url || !(im.status === 'done' || (any && im.status === 'hidden'))) continue;
    if (!best || im.n > best.n) best = im;
  }
  return best;
}

/** Seconds since the story stage last reported, by this browser's own clock
 *  from the moment of receipt (the laptop's wall clock and the server's may
 *  differ); null if it has never reported. */
export function stageAge() {
  return store.stage ? Math.max(0, (performance.now() - store.stageAt) / 1000) : null;
}

/** Theme for this page: ?theme= wins, then the given fallback. */
export function themeOverride() {
  const t = params.get('theme');
  return t === 'dark' || t === 'light' ? t : null;
}
