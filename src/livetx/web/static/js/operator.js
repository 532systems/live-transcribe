// Operator view: monitoring, alarms, controls and keyboard shortcuts.

import { store, on, connect, post, send, upload, get, handle, downloadExport, sessionTime, fmtClock, fmtNum, speakerName, clamp, latestImage, stageAge, params, DEMO } from './core.js';
import { initSynthesisPanel } from './synthesis_panel.js';

const $ = (id) => document.getElementById(id);
const root = document.documentElement;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

const NBSP = String.fromCharCode(160); // keeps an empty line's height

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

/** "0.61" + small unit, built without innerHTML. */
function setFigure(node, value, unit) {
  const key = `${value}|${unit || ''}`;
  if (node.dataset.v === key) return;
  node.dataset.v = key;
  node.replaceChildren(document.createTextNode(value));
  if (unit && value !== '–') node.append(el('span', 'unit', unit));
}

// ---------------------------------------------------------------- toast

let toastTimer = 0;
function toast(message) {
  const t = $('toast');
  t.textContent = message;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    t.hidden = true;
  }, 5000);
}

async function act(what, fn) {
  try {
    return await fn();
  } catch (err) {
    toast(`${what} failed: ${err.message}`);
    return null;
  }
}

// -------------------------------------------------------------- session

function phase() {
  if (store.conn !== 'open') return 'offline';
  const st = store.state;
  if (st.running) return 'running';
  if (!st.ready) return 'loading';
  return st.session ? 'stopped' : 'none';
}

const PHASE_TEXT = {
  offline: 'Not connected',
  running: 'Running',
  loading: 'Loading models …',
  stopped: 'Stopped',
  none: 'No session',
};

function renderSession() {
  const st = store.state;
  const p = phase();
  setText($('sessionStateText'), p === 'loading' && st.error ? 'Models failed to load' : PHASE_TEXT[p]);
  $('sessionState').classList.toggle('running', p === 'running');
  const s = st.session;
  setText($('sessionTitle'), s ? [s.title, s.id].filter(Boolean).join(' · ') : p === 'none' ? 'Press S to start' : '');

  const btn = $('btnSession');
  setText($('btnSessionText'), st.running ? 'Stop session' : 'Start session');
  btn.classList.toggle('primary', !st.running);
  btn.disabled = p === 'offline' || p === 'loading';

  const title = $('inTitle');
  title.disabled = st.running;
  if (st.running) title.value = s?.title || '';
  else if (st.config.next_title && document.activeElement !== title) title.value = st.config.next_title;

  $('btnBookmark').disabled = !st.running;
  $('inBookmark').disabled = !st.running;

  const conn = $('connState');
  const lost = store.conn !== 'open';
  setText(conn, lost ? (store.attempt > 0 ? `Reconnecting (${store.attempt})` : 'Connecting') : store.demo ? 'Connected (demo)' : 'Connected');
  conn.classList.toggle('lost', lost && store.attempt > 0);

  renderModels();
  renderClock();
}

// ---------------------------------------------------------------- models
// What is loaded on each machine, what it is for and how it is doing. This
// machine's models come with the state (models.list), the second machine's
// with its heartbeat (models of stage_status); both as { key, name, state },
// state 'ok', 'loading' or 'down'. What a model is for is said here.
const MODEL_USE = {
  streaming: 'Live text while people speak',
  final: 'The finished text of each segment',
  vad: 'Hears on which microphone somebody is speaking',
  llm: 'Picture descriptions and summaries; reads the talks and checks the synthesis slide',
  writer: 'Translates the live transcript; writes and translates the synthesis slide',
  image: 'A picture for every minute',
  voice: 'Reads the summaries and the slide in the selected voice',
};
const MODEL_STATE = { ok: 'ready', loading: 'loading', down: 'down' };

let modelsKey = '';
function renderModels() {
  const own = Array.isArray(store.state.models?.list) ? store.state.models.list : [];
  const order = ['llm', 'writer', 'image', 'voice']; // the two that write side by side
  const theirs = (Array.isArray(store.stage?.models) ? store.stage.models : []).slice().sort((a, b) => order.indexOf(a.key) - order.indexOf(b.key));
  const reach = stageState();
  const offline = store.conn !== 'open';
  const key = JSON.stringify([own, theirs, reach, offline]);
  if (key === modelsKey) return;
  modelsKey = key;
  const writes = theirs.some((m) => m.key === 'writer');
  const row = (m, old) => {
    const r = el('div', `model${m.state === 'down' && !old ? ' bad' : ''}${old ? ' old' : ''}`);
    // without a second language model the first one writes the slide as well
    const use = m.key === 'llm' && !writes ? 'Picture descriptions, summaries and the synthesis slide' : MODEL_USE[m.key] || '';
    r.append(el('b', 'model-name', m.name || m.key), el('span', 'model-state', old ? 'no signal' : MODEL_STATE[m.state] || String(m.state)), el('span', 'model-use', use));
    r.title = m.detail ? String(m.detail) : '';
    return r;
  };
  const group = (title, where) => {
    const h = el('div', 'model-group');
    h.append(el('span', '', title), el('span', 'h-note', where));
    return h;
  };
  const none = (text) => el('div', 'model-none', text);
  $('models').replaceChildren(
    group('Transcription', 'this machine'),
    ...(own.length ? own.map((m) => row(m, offline)) : [none(offline ? 'No connection to the service.' : 'The service does not say which models it runs.')]),
    group('Story', 'the second machine'),
    ...(reach === 'never' || !store.stage
      ? [none('It has not reported yet.')]
      : theirs.length
        ? theirs.map((m) => row(m, reach !== 'live'))
        : [none('Its service does not say which models it runs.')]),
  );
}

let shownClock = '';
function renderClock() {
  const text = fmtClock(store.state.session ? sessionTime() : 0);
  if (text !== shownClock) {
    $('clock').textContent = text;
    shownClock = text;
  }
}

// ------------------------------------------------------------ programme
// The talks of the event (GET /api/programme; none without a programme file,
// and then nothing of this is shown). Picking one fills the title field and
// announces it like a typed title; the next session is then started from
// that talk, which applies its speaker names and its picture style.
// The same answer lists the picture styles, with or without a programme file.

let talks = []; // { key, title, speakers, style }
let styles = []; // { key, text }: the picture styles, in display order
let eventStyle = null; // key of the style a talk starts in unless it names its own
let talkKey = null; // the talk the next session is started from, or null
let talkPicked = false; // the operator chose it (otherwise it is the suggestion)
const held = new Set(); // keys of the talks that already have a session
let talkLoad = 0;

const talkOf = (key) => talks.find((t) => t.key === key) || null;
/** The names on the transmitters for a talk: its speakers and, behind a single
 *  one, the host of the event (`names`; a service without it: the speakers). */
const namesOf = (talk) => ((talk && (talk.names || talk.speakers)) || []).slice(0, 2);

let talksKey = '';
function renderProgramme() {
  const st = store.state;
  const has = talks.length > 0;
  $('talkRow').hidden = !has;
  // While a session runs, the talk it was started from is the one shown.
  const current = talkOf(st.running ? st.session?.talk : talkKey);
  const names = namesOf(current);
  const startStyle = current ? current.style || eventStyle : null;
  const key = JSON.stringify([talks, [...held], current?.key, st.running, startStyle, styles]);
  if (key === talksKey) return;
  talksKey = key;
  $('talks').replaceChildren(
    ...talks.map((t) => {
      const now = st.running && t === current;
      const done = held.has(t.key) && !now;
      const b = el('button', done ? 'held' : '');
      b.type = 'button';
      b.dataset.key = t.key;
      b.disabled = st.running;
      b.title = `${t.title || t.key}${now ? ' — running now' : done ? ' — held: it has had a session' : ''}`;
      b.setAttribute('aria-pressed', String(t === current));
      b.append(el('span', 't', t.key));
      if (done) b.append(el('span', 's', '✓'));
      return b;
    }),
  );
  // the speaker names a start from this talk applies (always one line, so that nothing below moves)
  const line = $('talkNames');
  line.hidden = !has;
  line.classList.toggle('off', st.running || !current);
  line.replaceChildren(
    ...(!current
      ? [el('span', '', st.running ? 'This session is not a talk of the programme.' : 'No talk: title and speaker names as set here.')]
      : names.length
        ? [el('span', 'lead', 'Speakers'), ...names.flatMap((name, ch) => [el('b', 'chno num', String(ch + 1)), el('span', '', name)])]
        : [el('span', '', 'Speaker names stay as they are.')]),
  );
  line.title = current && names.length ? `Picking this talk fills the speaker fields with: ${names.join(', ')}. They can be changed there; the session starts with what stands in them.` : '';
  // ... and the picture style it starts in: its own, else the event's
  const look = $('talkStyle');
  look.hidden = !has;
  look.classList.toggle('off', st.running || !current);
  look.replaceChildren(
    ...(startStyle
      ? [el('span', 'lead', st.running ? 'Started in picture style' : 'Starts in picture style'), el('b', '', startStyle)]
      : [el('span', '', st.running ? NBSP : 'The picture style stays as it is.')]),
  );
  look.title = startStyle ? styles.find((s) => s.key === startStyle)?.text || '' : '';
}

// The style the story stage draws the next image in (config.style): one chip
// per style, the one in use inverted. A switch applies from the next image on.
let stylesKey = '';
function renderStyles() {
  const current = store.state.config.style || '';
  $('styleRow').hidden = !styles.length;
  const key = JSON.stringify([styles, current]);
  if (key === stylesKey) return;
  stylesKey = key;
  $('styles').replaceChildren(
    ...styles.map((s) => {
      const b = el('button');
      b.type = 'button';
      b.dataset.key = s.key;
      b.title = s.text || s.key;
      b.setAttribute('aria-pressed', String(s.key === current));
      b.append(el('span', 't', s.key));
      return b;
    }),
  );
}

function nextStyle() {
  if (!styles.length) {
    toast('This service offers no picture styles.');
    return;
  }
  const i = styles.findIndex((s) => s.key === store.state.config.style);
  setConfig({ style: styles[(i + 1) % styles.length].key });
}

/** Pick a talk for the next session (null: none). The title field follows,
 *  and so does the title the audience display shows in standby. */
function pickTalk(key) {
  const title = $('inTitle');
  const before = talkOf(talkKey);
  const talk = talkOf(key);
  talkKey = talk ? talk.key : null;
  talkPicked = true;
  // Unpicking leaves a title alone that was typed by hand.
  if (talk || (before && title.value.trim() === before.title)) announceTalk(talk);
  renderProgramme();
}

function announceTalk(talk, again = true) {
  const text = talk ? talk.title : '';
  $('inTitle').value = text;
  const patch = namesPatch(talk, again);
  if ((store.state.config.next_title || '') !== text) patch.next_title = text;
  if (Object.keys(patch).length) setConfig(patch);
}

/** What puts a talk's names into the speaker fields, where they can be changed
 *  before the start: the names, and for which talk they stand there
 *  (config.speakers_talk). A talk the operator picks always brings its names;
 *  one that is merely suggested (`again` false: this page was loaded, a
 *  session has stopped) only if the names there are not yet that talk's, so
 *  that a name the operator changed stays, on this screen and on any other. */
function namesPatch(talk, again) {
  const cfg = store.state.config;
  const names = namesOf(talk);
  if (!talk || !names.length || !Array.isArray(cfg.speakers)) return {};
  const known = 'speakers_talk' in cfg; // without the note there is nothing to compare with
  if (!again && (!known || cfg.speakers_talk === talk.key)) return {};
  if (cfg.speakers_talk === talk.key && names.every((name, ch) => name === cfg.speakers[ch])) return {};
  return known ? { speakers: names, speakers_talk: talk.key } : { speakers: names };
}

/** Without a choice of the operator's: the talk whose title is announced
 *  already, else the first one that has not been held. */
function suggestTalk() {
  if (!talks.length || store.state.running) return;
  const title = $('inTitle');
  const announced = store.state.config.next_title || '';
  const next = (announced && talks.find((t) => t.title === announced)) || talks.find((t) => !held.has(t.key)) || null;
  const changed = (next ? next.key : null) !== talkKey;
  talkKey = next ? next.key : null;
  // A new suggestion is announced like a pick, unless a title is there already.
  if (next && changed && !announced && !title.value.trim() && document.activeElement !== title) announceTalk(next, false);
  else if (next) {
    // its title is there already: its names follow if the ones in the fields are another talk's
    const patch = namesPatch(next, false);
    if (Object.keys(patch).length) setConfig(patch);
  }
  renderProgramme();
}

function nextTalk() {
  if (!talks.length) {
    toast('There is no programme: config/event.toml lists the talks.');
    return;
  }
  if (store.state.running) {
    toast('The next talk can be picked once this session has stopped.');
    return;
  }
  // through the talks in order, then "none"
  const i = talks.findIndex((t) => t.key === talkKey);
  pickTalk(i + 1 < talks.length ? talks[i + 1].key : null);
}

async function loadProgramme() {
  const mine = (talkLoad += 1);
  const [prog, sessions] = await Promise.all([get('/api/programme').catch(() => null), get('/api/sessions').catch(() => null)]);
  if (mine !== talkLoad) return; // a newer request is on its way
  if (prog) {
    talks = Array.isArray(prog.talks) ? prog.talks.filter((t) => t && typeof t.key === 'string') : [];
    styles = Array.isArray(prog.styles) ? prog.styles.filter((s) => s && typeof s.key === 'string') : [];
    eventStyle = prog.event?.style || null;
  }
  if (Array.isArray(sessions)) {
    held.clear();
    for (const s of sessions) if (s && s.talk) held.add(s.talk);
  }
  if (store.state.session?.talk) held.add(store.state.session.talk);
  if (!talkOf(talkKey)) talkKey = null;
  if (!(talkPicked && talkKey)) suggestTalk();
  renderProgramme();
  renderStyles();
}

// --------------------------------------------------------------- config

const speakerInputs = [$('inSpeaker0'), $('inSpeaker1')];

function renderConfig() {
  const cfg = store.state.config;
  for (const b of $('choiceLanguage').children) b.setAttribute('aria-pressed', String(b.dataset.value === cfg.language));
  for (const b of $('choiceChunk').children) b.setAttribute('aria-pressed', String(Number(b.dataset.value) === cfg.chunk_ms));
  speakerInputs.forEach((input, ch) => {
    if (document.activeElement !== input) input.value = cfg.speakers?.[ch] ?? '';
  });
  const mode = ['story', 'standby', 'synthesis'].includes(cfg.audience_mode) ? cfg.audience_mode : 'live';
  for (const b of $('choiceMode').children) b.setAttribute('aria-pressed', String(b.dataset.value === mode));
  for (const b of $('choiceDisplay').children) b.setAttribute('aria-pressed', String(b.dataset.value === (cfg.display_language || '')));
  micEls.forEach((b, ch) => {
    const on = micOn(ch);
    b.setAttribute('aria-checked', String(on));
    setText(b.querySelector('.sw'), on ? 'on' : 'off');
  });
  setText($('layoutValue'), cfg.layout === 'split' ? 'split' : 'strip');
  setText($('imagesValue'), cfg.images === false ? 'off' : 'on');
  setText($('partialsValue'), cfg.show_partials ? 'on' : 'off');
  setText($('themeValue'), cfg.theme === 'dark' ? 'dark' : 'light');
  for (let ch = 0; ch < 2; ch += 1) setText(chEls[ch].name, cfg.speakers?.[ch] || `Speaker ${ch + 1}`);
  renderStyles();
}

// ---- one switch per microphone (config.mics): a channel that is off writes no text
const micEls = [$('mic0'), $('mic1')];
const micOn = (ch) => store.state.config.mics?.[ch] !== false;
function toggleMic(ch) {
  const mics = [0, 1].map(micOn);
  mics[ch] = !mics[ch];
  return setConfig({ mics });
}

async function setConfig(patch) {
  const config = await act('Change', () => post('/api/config', patch));
  if (config && typeof config === 'object') handle({ type: 'config', config });
  return config;
}

let hintTimer = 0;
let speakersSent = '';
async function saveSpeakers() {
  const names = speakerInputs.map((input, ch) => input.value.trim() || `Speaker ${ch + 1}`);
  const current = store.state.config.speakers || [];
  if (names[0] === current[0] && names[1] === current[1]) return;
  if (speakersSent === names.join('\n')) return; // Enter and the blur that follows it
  speakersSent = names.join('\n');
  const ok = await setConfig({ speakers: names });
  speakersSent = '';
  if (!ok) return;
  const hint = $('speakerHint');
  hint.textContent = 'saved';
  hint.classList.add('ok');
  clearTimeout(hintTimer);
  hintTimer = setTimeout(() => {
    hint.textContent = 'Enter saves';
    hint.classList.remove('ok');
  }, 2500);
}

// --------------------------------------------------------------- alarms

function alarmList() {
  const st = store.state;
  const a = st.alarms;
  const lv = store.levels;
  const who = (ch) => `Channel ${ch + 1} (${st.config.speakers?.[ch] || `Speaker ${ch + 1}`})`;
  const out = [];

  if (store.conn !== 'open') {
    if (store.attempt > 0) {
      out.push({
        level: 'critical',
        what: 'No connection to the transcription service',
        todo: `Reconnecting, attempt ${store.attempt}. Check that the service is still running; what you see below is stale.`,
      });
    }
    return out;
  }
  if (st.error) {
    out.push({
      level: 'critical',
      what: `Loading the models failed: ${String(st.error)}`,
      todo: 'Recognition cannot start. Check the service log, then restart the service.',
    });
  }
  if (a.device === 'disconnected') {
    out.push({
      level: 'critical',
      what: 'Audio device disconnected',
      todo: 'Reconnecting. Check the USB cable and the power of the receiver.',
    });
  }
  if (a.mono) {
    out.push({
      level: 'critical',
      what: 'Receiver is in mono mode',
      todo: 'Switch it to stereo, otherwise both speakers end up on one channel.',
    });
  }
  for (let ch = 0; ch < 2; ch += 1) {
    if (!a.silence?.[ch] || a.device === 'disconnected') continue;
    const secs = lv && typeof lv.silent_for?.[ch] === 'number' ? ` for ${Math.floor(lv.silent_for[ch])} s` : '';
    out.push({
      level: 'critical',
      what: `${who(ch)} silent${secs}`,
      todo: 'Transmitter off, muted or out of range.',
    });
  }
  if (st.running && !micOn(0) && !micOn(1)) {
    out.push({
      level: 'critical',
      what: 'Both microphones are switched off',
      todo: 'Nothing is written. Switch one on in the Audio panel (M for microphone 2, Shift+M for microphone 1).',
    });
  }
  if (st.config.display_language && st.ready && st.models && st.models.translation === false) {
    out.push({
      level: 'warning',
      what: 'No translation: the audience display shows the text as spoken',
      todo: 'The model that writes the finished text also translates; it is not loaded (yet). See the Models panel.',
    });
  }
  if (a.backlog) {
    const b = store.stats && typeof store.stats.backlog_s === 'number' ? `, ${fmtNum(store.stats.backlog_s, 1)} s behind` : '';
    out.push({
      level: 'critical',
      what: `Recognition is falling behind${b}`,
      todo: 'Text appears late. Switch to a larger chunk size (E = 1120 ms).',
    });
  }
  const stage = store.stage;
  if (stage && stageState() === 'stale') {
    const [n, unit] = fmtAge(stageAge() * 1000);
    out.push({
      level: 'critical',
      what: `Story stage silent for ${n} ${unit}`,
      todo: 'No status from the second machine. Check that it is running and on the network.',
    });
  } else if (stage) {
    if (stage.state === 'error') {
      out.push({
        level: 'critical',
        what: `Story stage reports an error${stage.detail ? `: ${stage.detail}` : ''}`,
        todo: 'Check the story service on the second machine.',
      });
    }
    for (const [name, status] of Object.entries(stage.workers || {})) {
      if (status !== 'down') continue;
      const known = WORKERS[name];
      out.push({
        level: 'critical',
        what: `Story stage: ${known ? known[0] : `worker "${name}"`} is down`,
        todo: known ? known[1] : 'Check the story service on the second machine.',
      });
    }
  }
  for (let ch = 0; ch < 2; ch += 1) {
    const heard = a.language?.[ch];
    if (!heard) continue;
    const name = { de: 'German', en: 'English' }[heard] || heard;
    const pinned = { de: 'German', en: 'English' }[st.config.language] || st.config.language;
    out.push({
      level: 'warning',
      what: `${who(ch)} is speaking ${name}, language is set to ${pinned}`,
      todo: `Finished text is correct; live text is not. Press ${heard === 'en' ? '2' : '1'} for ${name}, or 3 for automatic.`,
    });
  }
  for (let ch = 0; ch < 2; ch += 1) {
    if (!a.clip?.[ch]) continue;
    out.push({
      level: 'warning',
      what: `${who(ch)} is clipping`,
      todo: 'Lower the gain on the transmitter or move the microphone away from the mouth.',
    });
  }
  if (a.overruns > 0) {
    out.push({
      level: 'warning',
      what: `Audio was dropped (${a.overruns} overrun${a.overruns === 1 ? '' : 's'})`,
      todo: 'The machine could not keep up with the capture. Close other programs.',
    });
  }
  return out;
}

let alarmKey = null;
function renderAlarms() {
  const list = alarmList();
  const key = store.conn + JSON.stringify(list);
  if (key === alarmKey) return;
  alarmKey = key;
  const box = $('alarms');
  const rows = [];
  if (!list.length) {
    const row = el('div', 'alarm none');
    row.append(el('span', 'kind', 'Alarms'), el('span', 'what', store.conn === 'open' ? 'None' : 'Waiting for the connection'));
    rows.push(row);
  }
  for (const a of list) {
    const row = el('div', `alarm ${a.level}`);
    const what = el('span', 'what');
    what.append(el('b', '', a.what), document.createTextNode(` — ${a.todo}`));
    row.append(el('span', 'kind', a.level === 'critical' ? 'Alarm' : 'Warning'), what);
    rows.push(row);
  }
  box.replaceChildren(...rows);
  document.title = `${list.length ? `ALARM (${list.length}) – ` : ''}Operator – Live transcription`;
}

// --------------------------------------------------------------- levels

const chEls = [0, 1].map((ch) => {
  const box = $(`ch${ch}`);
  return {
    box,
    name: box.querySelector('.ch-name'),
    speech: box.querySelector('.ch-speech'),
    val: box.querySelector('.ch-val'),
    rms: box.querySelector('.rms'),
    peak: box.querySelector('.peak'),
    status: box.querySelector('.ch-status'),
    peakText: box.querySelector('.ch-peak'),
    hold: -200,
    heldAt: 0,
  };
});

const pct = (db) => `${(clamp((db + 60) / 60, 0, 1) * 100).toFixed(1)}%`;
const fmtDb = (db) => (typeof db !== 'number' || db <= -120 ? '−∞' : fmtNum(db, 1));

function renderLevels() {
  const lv = store.conn === 'open' ? store.levels : null;
  const a = store.state.alarms;
  const now = performance.now();
  for (let ch = 0; ch < 2; ch += 1) {
    const c = chEls[ch];
    const rms = lv ? lv.rms?.[ch] ?? -200 : -200;
    const peak = lv ? lv.peak?.[ch] ?? -200 : -200;
    // Peak hold: keep the highest peak for 1.5 s, then let it fall.
    if (!lv) {
      c.hold = -200;
    } else if (peak >= c.hold) {
      c.hold = peak;
      c.heldAt = now;
    } else if (now - c.heldAt > 1500) {
      c.hold = Math.max(peak, c.hold - 2);
    }
    c.rms.style.width = pct(rms);
    c.peak.style.left = pct(c.hold);
    setText(c.val, lv ? fmtDb(rms) : '–');
    setText(c.peakText, lv ? `peak ${fmtDb(c.hold)}` : '');
    c.speech.classList.toggle('on', !!(lv && lv.speech?.[ch]));

    const silent = lv ? lv.silent_for?.[ch] ?? 0 : 0;
    const clips = lv ? lv.clips?.[ch] ?? 0 : 0;
    const isSilent = !!a.silence?.[ch];
    const isClip = !!a.clip?.[ch];
    const off = !micOn(ch);
    let status = 'OK';
    if (!lv) status = 'No data';
    else if (a.device === 'disconnected') status = 'Device disconnected';
    else if (off) status = 'Switched off: not written';
    else if (isSilent) status = `Silent ${Math.floor(silent)} s`;
    else if (a.mono) status = 'Mono: same signal on both channels';
    else if (isClip) status = `Clipping · ${clips} samples`;
    else if (silent >= 1) status = `No signal ${Math.floor(silent)} s`;
    else if (clips > 0) status = `OK · ${clips} clipped samples so far`;
    setText(c.status, status);
    c.box.classList.toggle('bad', !!lv && (isSilent || a.mono || a.device === 'disconnected'));
    c.box.classList.toggle('clip', !!lv && isClip);
    c.box.classList.toggle('off', off);
  }
}

function renderDevice() {
  const st = store.state;
  const d = st.device || {};
  const status = st.alarms.device || d.status || '–';
  const label = { ok: 'OK', disconnected: 'Disconnected – reconnecting', starting: 'Starting', eof: 'File replay finished' }[status] || status;
  const node = $('devStatus');
  setText(node, store.conn === 'open' ? label : '–');
  node.classList.toggle('bad', store.conn === 'open' && status === 'disconnected');
  const desc = $('devDesc');
  setText(desc, d.description || '–');
  desc.title = d.description || '';
  const overruns = st.alarms.overruns ?? d.overruns;
  const counts = $('devCounts');
  setText(counts, `${fmtNum(overruns)} overruns · ${fmtNum(d.reconnects)} reconnects`);
  counts.classList.toggle('bad', overruns > 0);
}

// ---------------------------------------------------------------- stats

function renderStats() {
  const s = store.state.running ? store.stats : null;
  const lp = s?.latency?.partial;
  const lf = s?.latency?.final;
  setFigure($('latPartial'), fmtNum(lp?.median, 2), 's');
  setText($('latPartialSub'), lp ? `p95 ${fmtNum(lp.p95, 2)}` : 'p95 –');
  setFigure($('latFinal'), fmtNum(lf?.median, 2), 's');
  setText($('latFinalSub'), lf ? `p95 ${fmtNum(lf.p95, 2)}` : 'p95 –');
  setFigure($('rtf'), fmtNum(s?.rtf, 3));
  $('rtf').classList.toggle('bad', !!s && s.rtf >= 1);
  setText($('rtfSub'), s && s.rtf > 0 ? (s.rtf < 1 ? `${fmtNum(1 / s.rtf, 0)}× real time` : 'too slow') : NBSP);
  setFigure($('backlog'), fmtNum(s?.backlog_s, 2), 's');
  $('backlog').classList.toggle('bad', !!store.state.alarms.backlog);
  setText($('backlogSub'), s ? `${fmtNum(s.open_segments)} open` : NBSP);
}

// ------------------------------------------------------------ telemetry

function fmtUptime(s) {
  if (typeof s !== 'number') return '–';
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  return d > 0 ? `${d} d ${h} h ${String(m).padStart(2, '0')} min` : `${h} h ${String(m).padStart(2, '0')} min`;
}

const withUnit = (v, digits, unit) => (typeof v === 'number' ? `${fmtNum(v, digits)} ${unit}` : '–');

/** One column of the Machines panel, `mt…` (this machine, the `telemetry`
 *  event) or `ms…` (the story machine, `telemetry` of stage_status): the same
 *  readings under the same names. A reading that is missing is a dash. */
function renderMachine(prefix, t) {
  t = t || {};
  const cell = (name, text) => setText($(prefix + name), text);
  const hot = $(`${prefix}Zone`);
  setFigure(hot, fmtNum(t.zone_max_c, 1), '°C');
  hot.classList.toggle('bad', typeof t.zone_max_c === 'number' && t.zone_max_c >= 90);
  cell('Gpu', withUnit(t.gpu_temp_c, 0, '°C'));
  const max = typeof t.gpu_clock_max_mhz === 'number' && t.gpu_clock_max_mhz > 0 ? ` of ${fmtNum(t.gpu_clock_max_mhz)}` : '';
  cell('Clock', typeof t.gpu_clock_mhz === 'number' ? fmtNum(t.gpu_clock_mhz) + max : '–');
  cell('Power', withUnit(t.gpu_power_w, 1, 'W'));
  cell('Util', withUnit(t.gpu_util_pct, 0, '%'));
  const hasMem = typeof t.mem_total_gb === 'number' && typeof t.mem_available_gb === 'number';
  cell('Mem', hasMem ? `${fmtNum(t.mem_total_gb - t.mem_available_gb, 1)} of ${fmtNum(t.mem_total_gb, 1)}` : '–');
  cell('Disk', withUnit(t.disk_free_gb, 0, 'GB'));
  cell('Up', fmtUptime(t.uptime_s));
  cell('Load', fmtNum(t.load1, 2));
}

function renderTelemetry() {
  const t = store.telemetry;
  if (!t) return;
  renderMachine('mt', t);
  setText($('mtRss'), withUnit(t.proc_rss_gb, 1, 'GB'));
  renderZones();
  // Wall time as the server reports it (Europe/Zurich), not the browser's.
  setText($('wallClock'), typeof t.wall === 'string' && t.wall.length >= 19 ? t.wall.slice(11, 19) : '');
}

/** The story machine's column. Its readings come with the heartbeat of the
 *  story service: without a fresh one they are the last that were heard (and
 *  shown dimmed), and dashes if there has never been one. */
function renderStoryMachine() {
  const h = store.stage;
  const state = stageState();
  renderMachine('ms', h ? h.telemetry : null);
  const old = !h || state !== 'live';
  $('machines').classList.toggle('story-old', old);
  $('zones').classList.toggle('story-old', old);
  const head = $('msHead');
  const silent = !!h && state === 'stale';
  setText(head, silent ? 'Story · no signal' : 'Story');
  head.classList.toggle('bad', silent);
  renderZones();
}

/** The thermal zones of both machines by name: this machine's reading first,
 *  the story machine's second (once it has sent any). */
let zoneKey = '';
function renderZones() {
  const zonesOf = (t) => (t && t.zones_c && typeof t.zones_c === 'object' ? t.zones_c : {});
  const own = zonesOf(store.telemetry);
  const story = zonesOf(store.stage?.telemetry);
  const paired = Object.keys(story).length > 0;
  const names = [...new Set([...Object.keys(own), ...Object.keys(story)])];
  const key = JSON.stringify(names.map((name) => [name, own[name], story[name]]));
  if (key === zoneKey) return;
  zoneKey = key;
  $('zonesHead').hidden = !names.length;
  setText($('zonesLegend'), paired ? 'transcription · story' : 'transcription');
  $('zones').replaceChildren(
    ...names.map((name) => {
      const row = el('span');
      row.title = name;
      const values = el('i');
      values.append(el('b', '', fmtNum(own[name], 1)));
      if (paired) values.append(el('b', 's', fmtNum(story[name], 1)));
      row.append(document.createTextNode(name.replace(/^thermal_/, '')), values);
      return row;
    }),
  );
}

// ----------------------------------------------------------- transcript

const MAX_ROWS = 300;
const rowsBox = $('rows');
const rowEls = new Map();

function atBottom(box) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < 32;
}

function putRow(seg, isPartial) {
  const stick = atBottom(rowsBox);
  let r = rowEls.get(seg.id);
  if (!r) {
    if (!(seg.text || '').trim()) return;
    if (!rowEls.size) rowsBox.replaceChildren();
    const row = el('div', 'trow');
    const who = el('span', 'who');
    const ch = el('span', 'c num');
    const name = el('span');
    who.append(ch, name);
    // the text as the audience display shows it and, under it, its other version: the translation under the
    // words as spoken, or the words as spoken under the translation the display is set to
    r = { row, time: el('span', 'time num'), who, ch, name, text: el('span', 'text'), said: el('span'), tr: el('span', 'tr'), lat: el('span', 'lat num r') };
    r.text.append(r.said, r.tr);
    row.append(r.time, who, r.text, r.lat);
    rowsBox.append(row);
    rowEls.set(seg.id, r);
  }
  r.row.classList.toggle('partial', isPartial);
  setText(r.time, fmtClock(seg.start));
  setText(r.ch, String((seg.channel ?? 0) + 1));
  setText(r.name, speakerName(seg));
  const want = store.state.config.display_language || '';
  const [trLang, trText] = Object.entries((!isPartial && seg.translation) || {})[0] || [];
  const spoken = { lang: seg.language, text: seg.text || '' };
  const other = trText ? { lang: trLang, text: trText } : null;
  // on top what the audience reads: the translation when the display is set to that language
  const [top, under] = other && want === trLang && seg.language !== want ? [other, spoken] : [spoken, other];
  if (top.lang) r.said.lang = top.lang;
  setText(r.said, top.text);
  if (under && under.lang) r.tr.lang = under.lang;
  setText(r.tr, under ? under.text : '');
  r.tr.hidden = !under;
  if (isPartial) {
    setText(r.lat, '…');
  } else {
    const lat = typeof seg.t_final === 'number' && typeof seg.end === 'number' ? seg.t_final - seg.end : null;
    setText(r.lat, lat === null ? '–' : `${fmtNum(lat, 2)} s`);
    r.lat.classList.toggle('slow', lat !== null && lat > 2);
  }
  if (rowEls.size > MAX_ROWS) {
    const [oldId, old] = rowEls.entries().next().value;
    old.row.remove();
    rowEls.delete(oldId);
  }
  if (stick) rowsBox.scrollTop = rowsBox.scrollHeight;
  renderTranscriptNote();
}

function dropRow(id) {
  const r = rowEls.get(id);
  if (!r) return;
  r.row.remove();
  rowEls.delete(id);
  renderTranscriptNote();
}

function renderTranscriptNote() {
  const open = store.partials.size;
  setText($('transcriptNote'), `${store.segments.length} final${store.segments.length === 1 ? '' : 's'}${open ? ` · ${open} open` : ''}`);
}

function rebuildTranscript() {
  rowEls.clear();
  rowsBox.replaceChildren(el('div', 'empty', 'No segments yet.'));
  for (const seg of store.segments.slice(-MAX_ROWS)) putRow(seg, false);
  for (const p of [...store.partials.values()].sort((a, b) => a.start - b.start)) putRow(p, true);
  rowsBox.scrollTop = rowsBox.scrollHeight;
  renderTranscriptNote();
}

function renderBookmarks() {
  const list = [...store.bookmarks].sort((a, b) => b.t - a.t);
  setText($('bookmarkCount'), String(list.length));
  const box = $('bookmarks');
  if (!list.length) {
    box.replaceChildren(el('div', 'empty', 'None yet. Press B.'));
    return;
  }
  box.replaceChildren(
    ...list.map((b) => {
      const item = el('div', 'item');
      item.append(el('span', 'a num', fmtClock(b.t)), el('span', b.label ? 'b' : 'b dim', b.label || 'no label'), el('span', 'c num', `#${b.id}`));
      return item;
    }),
  );
}

const pad2 = (n) => String(n).padStart(2, '0');

/** What the story stage has done for minute n: pending (nothing heard from
 *  it), rendering, done, failed, skipped (too little was said for a picture),
 *  or hidden (done, but taken off the audience display by the operator). */
function imageStatus(n) {
  return store.images.get(n)?.status || 'pending';
}

function statusText(n) {
  const im = store.images.get(n);
  const status = imageStatus(n);
  if (status === 'skipped') return 'no picture'; // why: the row's tooltip ("3 words")
  return status === 'done' && typeof im.gen_s === 'number' ? `done ${fmtNum(im.gen_s, 0)} s` : status;
}

/** Put the image of minute n into a thumbnail box (or empty it). */
function setThumb(box, n) {
  const im = n === null ? null : store.images.get(n);
  const url = im && im.url && (im.status === 'done' || im.status === 'hidden') ? im.url : '';
  box.classList.toggle('off', !!url && im.status === 'hidden');
  if ((box.dataset.url || '') === url) return;
  box.dataset.url = url;
  box.replaceChildren(...(url ? [picture(url)] : []));
}

function picture(url) {
  const img = el('img');
  img.alt = '';
  img.addEventListener('load', () => img.classList.add('on'), { once: true });
  img.src = url;
  return img;
}

const minuteRows = new Map(); // n -> row elements

function renderMinutes() {
  const list = [...store.minutes.values()].sort((a, b) => b.n - a.n);
  setText($('minuteCount'), String(list.length));
  const box = $('minutes');
  if (!list.length) {
    minuteRows.clear();
    box.replaceChildren(el('div', 'empty', 'None yet.'));
    return;
  }
  if (!minuteRows.size) box.replaceChildren();
  const keep = new Set(list.map((m) => m.n));
  for (const [n, r] of minuteRows) {
    if (keep.has(n)) continue;
    r.item.remove();
    minuteRows.delete(n);
  }
  let prev = null;
  for (const m of list) {
    let r = minuteRows.get(m.n);
    if (!r) {
      r = { item: el('div', 'item minute'), time: el('span', 'a num'), thumb: el('span', 'thumb'), text: el('span', 'b'), st: el('span', 'st num') };
      r.item.append(r.time, r.thumb, r.text, r.st);
      r.item.dataset.minute = String(m.n);
      minuteRows.set(m.n, r);
    }
    const text = (m.text || '').trim();
    setText(r.time, fmtClock(m.start ?? m.n * 60));
    setText(r.text, text || 'no speech');
    r.text.classList.toggle('dim', !text);
    const status = imageStatus(m.n);
    r.item.title = status === 'skipped' ? `No picture: too little was said (${store.images.get(m.n)?.detail || 'few words'}). ${text}`.trim() : text;
    setThumb(r.thumb, m.n);
    setText(r.st, statusText(m.n));
    r.st.className = `st num ${status}`;
    const after = prev ? prev.nextSibling : box.firstChild; // newest first
    if (after !== r.item) box.insertBefore(r.item, after);
    prev = r.item;
  }
}

// ---------------------------------------------------------- story stage

let serverSkew = 0; // server clock minus this browser's clock, ms (from telemetry)
const serverNow = () => Date.now() + serverSkew;
// Narration: one per summary language, in the voice picked in the Voices panel
// (summary.narrations). It is played by the audience browser; this page only
// knows that it was started.
const narr = { playing: false, lang: null, url: null, since: 0, timer: 0, want: null };
const narrLengths = new Map(); // url of a narration -> its length in seconds (null while that is being read)
const NARR_LANGS = { de: 'German', en: 'English' };
const prep = { de: null, en: null }; // language -> { voice, timer } while the story stage prepares that narration
const PREP_MAX_S = 90; // ... which is not waited for longer than this

const STAGE_STALE_S = 15; // the story service reports every 5 s
const STAGE_NOTE = 'images, summary and narration from the second machine';
const WORKERS = {
  llm: ['the language model', 'No image prompts and no summary until it is back.'],
  image: ['the image model', 'No new images until it is back.'],
  voice: ['the voice model', 'Nothing is read out until it is back.'],
  writer: ['the writing model', 'Until it is back the first language model writes the synthesis slide as well.'],
};

/** What is known about the story stage: 'offline' (this page has no
 *  connection itself), 'never' (the stage has not reported yet), 'stale' (it
 *  has stopped reporting) or 'live'. */
function stageState() {
  if (store.conn !== 'open') return 'offline';
  const age = stageAge();
  if (age === null) return 'never';
  return age > STAGE_STALE_S ? 'stale' : 'live';
}

function fmtAge(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 120) return [String(s), 's'];
  if (s < 7200) return [String(Math.floor(s / 60)), 'min'];
  return [String(Math.floor(s / 3600)), 'h'];
}

/** Read a narration's length once, to show it and to know when it is over. */
function probeNarration(url) {
  if (!url || narrLengths.has(url)) return;
  narrLengths.set(url, null);
  const a = new Audio();
  a.preload = 'metadata';
  a.addEventListener('loadedmetadata', () => {
    if (!isFinite(a.duration)) return;
    narrLengths.set(url, a.duration);
    if (narr.playing && narr.url === url) endNarrationAfter(a.duration - (performance.now() - narr.since) / 1000);
    renderStage();
  });
  a.src = url;
}

/** The summary version in that language, or null. */
function versionOf(lang) {
  const sum = store.summary;
  if (!sum) return null;
  if (sum.versions && typeof sum.versions === 'object') return sum.versions[lang]?.text ? sum.versions[lang] : null;
  return sum.text && sum.language === lang ? sum : null; // a summary without `versions` (older backend)
}

/** The narration of that language in the selected voice, or null. `any`
 *  marks one that is not filed under a language and a voice (a backend
 *  without `narrations`, or a narration pushed without them while no voice is
 *  selected): the German button plays it as "the newest one". */
function narrationOf(lang) {
  const sum = store.summary;
  if (!sum) return null;
  const voice = store.state.config.voice || '';
  if (!Array.isArray(sum.narrations)) return lang === 'de' && sum.audio_url ? { url: sum.audio_url, any: true } : null;
  const hit = sum.narrations.find((n) => n && n.language === lang && (n.voice || '') === voice);
  if (hit) return hit;
  const loose = !voice && lang === 'de' ? sum.narrations.find((n) => n && n.language === 'und' && !n.voice) : null;
  return loose ? { ...loose, any: true } : null;
}

const isPreparing = (lang) => !!prep[lang] && prep[lang].voice === (store.state.config.voice || '');

function clearPreparing(lang) {
  if (!prep[lang]) return;
  clearTimeout(prep[lang].timer);
  prep[lang] = null;
}

function setPreparing(lang, voice) {
  clearPreparing(lang);
  prep[lang] = {
    voice,
    timer: setTimeout(() => {
      prep[lang] = null;
      toast(`The ${NARR_LANGS[lang]} narration has not arrived within ${PREP_MAX_S} s.`);
      renderStage();
    }, PREP_MAX_S * 1000),
  };
}

/** The two narration buttons and the voice named beside them. */
function renderNarration() {
  const voiceId = store.state.config.voice || '';
  const voice = voiceOf(voiceId);
  const label = $('narrVoice');
  setText(label, voice ? voice.name || voiceId : voiceId || 'no voice selected');
  label.classList.toggle('none', !voiceId);
  label.title = voiceId ? 'The voice the narration is spoken in: click for the Voices panel' : 'Click for the Voices panel, to pick a voice';
  for (const lang of Object.keys(NARR_LANGS)) {
    const b = $(lang === 'de' ? 'btnNarrDe' : 'btnNarrEn');
    const code = lang.toUpperCase();
    const there = !!narrationOf(lang);
    const playing = narr.playing && narr.lang === lang;
    const waiting = !there && isPreparing(lang);
    const version = !!versionOf(lang);
    setText($(lang === 'de' ? 'narrDeText' : 'narrEnText'), playing ? `Stop ${code}` : waiting ? 'preparing…' : `Play ${code}`);
    b.disabled = !playing && (waiting || !(there || version));
    b.classList.toggle('ready', there);
    b.setAttribute('aria-pressed', String(playing));
    b.title = playing
      ? `Stop the ${NARR_LANGS[lang]} narration on the audience display`
      : there
        ? `Play the ${NARR_LANGS[lang]} narration on the audience display`
        : waiting
          ? `The story stage is preparing the ${NARR_LANGS[lang]} narration`
          : version
            ? voiceId
              ? `No ${NARR_LANGS[lang]} narration in this voice yet: a click asks the story stage for it`
              : 'No voice is selected: pick one in the Voices panel'
            : `There is no ${NARR_LANGS[lang]} summary yet`;
  }
}

function renderStage() {
  const cfg = store.state.config;
  const images = [...store.images.values()];
  const delivered = images.filter((im) => im.url && (im.status === 'done' || im.status === 'hidden'));
  const failed = images.filter((im) => im.status === 'failed').length;
  const rendering = images.filter((im) => im.status === 'rendering').length;
  const sum = store.summary;

  const latest = latestImage(true);
  const thumb = $('stageThumb');
  setThumb(thumb, latest ? latest.n : null);
  thumb.disabled = !latest;
  setFigure($('stLatest'), latest ? pad2(latest.n) : '–');
  setText($('stLatestSub'), !latest ? NBSP : cfg.images === false ? 'images off' : latest.status === 'hidden' ? 'hidden' : 'on audience');

  const times = [...images.map((im) => im.updated_wall), sum?.updated_wall, sum?.audio_wall].map((w) => (w ? Date.parse(w) : NaN)).filter(isFinite);
  const last = times.length ? Math.max(...times) : null;
  const age = last === null ? null : fmtAge(serverNow() - last);
  setFigure($('stLast'), age ? age[0] : '–', age ? `${age[1]} ago` : '');
  const lastWall = last === null ? '' : [...images.map((im) => im.updated_wall), sum?.updated_wall, sum?.audio_wall].find((w) => w && Date.parse(w) === last);
  setText($('stLastSub'), lastWall ? lastWall.slice(11, 19) : 'nothing yet');

  setFigure($('stImages'), images.length ? String(delivered.length) : '–', `of ${store.minutes.size}`);
  // one line, the worse news first; the list below has the state of every minute
  setText($('stImagesSub'), failed ? `${failed} failed` : rendering ? `${rendering} rendering` : images.length ? 'none failed' : NBSP);
  $('stImagesSub').classList.toggle('bad', failed > 0);

  const gens = delivered.filter((im) => typeof im.gen_s === 'number');
  const avg = gens.length ? gens.reduce((a, im) => a + im.gen_s, 0) / gens.length : null;
  setFigure($('stGen'), fmtNum(avg, 1), 's');
  const newest = gens.length ? gens.reduce((a, im) => (im.n > a.n ? im : a)) : null;
  setText($('stGenSub'), newest ? `last ${fmtNum(newest.gen_s, 1)} s` : NBSP);

  const hasSummary = !!(sum && sum.text);
  // one version per language; a summary without `versions` (older backend) is the one at the top level
  const versions = (sum?.versions && typeof sum.versions === 'object' ? Object.values(sum.versions) : hasSummary ? [sum] : []).filter((v) => v && v.text);
  const words = versions.map((v) => v.text.trim().split(/\s+/).length);
  const langs = versions.map((v) => (v.language && v.language !== 'und' ? v.language : 'yes'));
  setText($('stSummary'), store.state.session ? langs.join(' · ') || 'no' : '–');
  setText($('stSummarySub'), versions.length ? `${words.reduce((a, n) => a + n, 0)} words` : NBSP);
  $('stSummarySub').title = versions.length > 1 ? versions.map((v, i) => `${langs[i]}: ${words[i]} words`).join(', ') : '';
  const hasAudio = !!(sum && sum.audio_url);
  for (const url of [sum?.audio_url, ...(Array.isArray(sum?.narrations) ? sum.narrations.map((n) => n && n.url) : [])]) probeNarration(url);
  // the narrations there are in the selected voice, by language
  const mine = Object.keys(NARR_LANGS).filter((lang) => narrationOf(lang));
  const waiting = Object.keys(NARR_LANGS).some((lang) => !narrationOf(lang) && isPreparing(lang));
  const told = mine.map((lang) => (narrationOf(lang).any ? 'yes' : lang)).join(' · ');
  setText($('stNarration'), store.state.session ? (narr.playing ? 'playing' : told || (waiting ? 'preparing' : 'no')) : '–');
  const length = narrLengths.get(narr.playing ? narr.url : mine.length ? narrationOf(mine[0]).url : null);
  setText($('stNarrationSub'), length ? fmtClock(length) : waiting && mine.length ? 'preparing' : !mine.length && hasAudio && cfg.voice ? 'other voice' : NBSP);

  // the two controls that depend on what the stage has delivered
  const hide = $('btnHide');
  hide.disabled = !latest;
  setText($('hideText'), latest ? `${latest.status === 'hidden' ? 'Show' : 'Hide'} ${pad2(latest.n)}` : 'Hide latest');
  renderNarration();
  renderStageHealth();
  if (dlgImage.open) renderImageDialog();
}

/** The heartbeat of the story service (stage_status, every 5 s). */
function renderStageHealth() {
  const state = stageState();
  const h = store.stage;
  const stale = !!h && state === 'stale';
  $('stageOff').hidden = state !== 'never';
  const box = $('stageHealth');
  box.hidden = state === 'never';
  box.classList.toggle('old', !!h && state !== 'live'); // what is shown is the last that was heard
  const cell = (id, text, bad) => {
    const node = $(id);
    setText(node, text);
    node.classList.toggle('bad', !!bad);
  };
  cell('shState', !h ? '–' : stale ? 'no signal' : String(h.state), stale || h?.state === 'error');
  const age = h ? fmtAge(stageAge() * 1000) : null;
  cell('shBeat', age ? `${age[0]} ${age[1]} ago` : '–', stale);
  $('shBeat').parentNode.title = h?.received_wall ? `Last status of the story stage, received at ${String(h.received_wall).slice(11, 19)}` : 'Time since the last status of the story stage';
  cell('shQueue', h ? fmtNum(h.queue) : '–');
  cell('shLlm', h?.workers?.llm || '–', h?.workers?.llm === 'down');
  cell('shImage', h?.workers?.image || '–', h?.workers?.image === 'down');
  cell('shVersion', h?.version ? String(h.version) : '–');
  cell('shPrompt', withUnit(h?.last?.prompt_s, 1, 's'));
  cell('shPicture', withUnit(h?.last?.image_s, 1, 's'));
  cell('shSummary', withUnit(h?.last?.summary_s, 1, 's'));
  // what it is doing, beside the heading
  const note = h && h.detail ? String(h.detail) : '';
  setText($('stageNote'), note || STAGE_NOTE);
  $('stageNote').title = note;
  renderModels(); // what it has loaded: in the Models panel
  renderStoryMachine(); // load and temperatures of its machine: in the Machines panel
}

// ------------------------------------------------------- image preview

let imgN = null; // minute shown in the preview dialog

function renderImageDialog() {
  if (imgN === null) return;
  const n = imgN;
  const im = store.images.get(n);
  const m = store.minutes.get(n);
  const status = imageStatus(n);
  setText($('imgTitle'), `Minute ${pad2(n)} · ${fmtClock(n * 60)}–${fmtClock((n + 1) * 60)}`);
  const view = $('imgView');
  const url = im && im.url ? im.url : '';
  if ((view.dataset.url || '') !== url) {
    view.dataset.url = url;
    view.querySelector('img')?.remove();
    if (url) view.append(picture(url));
  }
  const none = { pending: 'No image yet: nothing received from the story stage.', rendering: 'The story stage is rendering this image.', failed: 'The story stage reported a failure.' }[status];
  setText($('imgNone'), url ? '' : none || '');
  const rows = [
    ['Status', status === 'hidden' ? 'hidden on the audience display' : status === 'done' ? 'done, on the audience display' : status],
    ['Generated in', typeof im?.gen_s === 'number' ? `${fmtNum(im.gen_s, 1)} s` : ''],
    ['Detail', im?.detail || ''],
    ['Caption', im?.caption || ''],
    ['Prompt', im?.prompt || ''],
    ['Model', im?.model || ''],
    ['Seed', im?.seed === null || im?.seed === undefined ? '' : String(im.seed)],
    ['Last update', im?.updated_wall ? im.updated_wall.slice(11, 19) : ''],
  ].filter(([, value]) => value);
  $('imgMeta').replaceChildren(...rows.flatMap(([k, v]) => [el('dt', '', k), el('dd', '', v)]));
  const text = (m?.text || '').trim();
  const segs = m?.segment_ids ? m.segment_ids.length : 0;
  setText($('imgText'), m ? `${segs} segments · ${text ? text.split(/\s+/).length : 0} words. ${text}` : 'This minute is not closed yet.');
  const canHide = !!url && (status === 'done' || status === 'hidden');
  $('btnImgHide').disabled = !canHide;
  setText($('imgHideText'), status === 'hidden' ? 'Show on audience' : 'Hide on audience');
  const ns = [...store.minutes.keys()];
  $('btnImgPrev').disabled = !ns.some((k) => k < n);
  $('btnImgNext').disabled = !ns.some((k) => k > n);
}

function openImage(n) {
  if (openDialog() && openDialog() !== dlgImage) return;
  imgN = n;
  if (!dlgImage.open) dlgImage.showModal();
  renderImageDialog();
}

function stepImage(dir) {
  const ns = [...store.minutes.keys()].filter((k) => (dir < 0 ? k < imgN : k > imgN)).sort((a, b) => a - b);
  if (ns.length) openImage(dir < 0 ? ns[ns.length - 1] : ns[0]);
}

function setHidden(n, hidden) {
  return act(hidden ? 'Hide' : 'Show', async () => {
    const ev = await post(`/api/minutes/${n}/image/hide`, { hidden });
    if (ev && ev.type === 'minute_image') handle(ev); // the same event also arrives over the WebSocket
  });
}

function toggleHide(n) {
  const im = store.images.get(n);
  if (!im || !im.url) return;
  setHidden(n, im.status !== 'hidden');
}

/** Blackout / whiteout of the audience display; the same colour again takes it off. */
function toggleBlank(colour) {
  setConfig({ blank: store.state.config.blank === colour ? '' : colour });
}
function renderBlank() {
  const now = store.state.config.blank || '';
  for (const [id, colour] of [['btnBlack', 'black'], ['btnWhite', 'white']]) {
    const b = $(id);
    b.setAttribute('aria-pressed', String(now === colour));
    b.classList.toggle('on', now === colour);
  }
}
$('btnBlack').addEventListener('click', () => toggleBlank('black'));
$('btnWhite').addEventListener('click', () => toggleBlank('white'));
on('config', renderBlank);
on('hello', renderBlank);

function toggleHideLatest() {
  const latest = latestImage(true);
  if (!latest) {
    toast('There is no image to hide yet.');
    return;
  }
  toggleHide(latest.n);
}

/** The button of one language: stop it if it plays, play it if the narration
 *  in the selected voice is there, else ask the story stage to make it. */
function toggleNarration(lang) {
  const name = NARR_LANGS[lang];
  if (narr.playing && narr.lang === lang) {
    act('Stop', () => post('/api/summary/play', { action: 'stop' }));
    return;
  }
  const there = narrationOf(lang);
  if (there) {
    act('Play', async () => {
      // The narration belongs to the summary screen: bring that up first.
      if (store.state.config.audience_mode !== 'story') await post('/api/config', { audience_mode: 'story' }).then((config) => handle({ type: 'config', config }));
      narr.want = lang;
      await post('/api/summary/play', there.any ? { action: 'play' } : { action: 'play', language: lang });
    });
    return;
  }
  if (isPreparing(lang)) {
    toast(`The ${name} narration is being prepared.`);
    return;
  }
  if (!versionOf(lang)) {
    toast(`There is no ${name} summary for this session yet, so nothing to narrate.`);
    return;
  }
  const voice = store.state.config.voice || '';
  if (!voice) {
    toast('No voice is selected: pick one in the Voices panel first.');
    return;
  }
  // No narration in this voice yet: have it made. It is not played by itself.
  setPreparing(lang, voice);
  renderStage();
  act('Narration', async () => {
    await post('/api/summary/narrate', { language: lang });
    return true;
  }).then((ok) => {
    if (ok) return;
    if (prep[lang]?.voice === voice) clearPreparing(lang);
    renderStage();
  });
}

/** Another voice was picked: have the summaries of this talk spoken in it right
 *  away, so that the Play buttons work without a first press that only prepares. */
function prepareNarrations() {
  const voice = store.state.config.voice || '';
  if (!voice || store.state.running) return;
  for (const lang of Object.keys(NARR_LANGS)) {
    if (!versionOf(lang) || narrationOf(lang) || isPreparing(lang)) continue;
    setPreparing(lang, voice);
    act('Narration', async () => {
      await post('/api/summary/narrate', { language: lang });
      return true;
    }).then((ok) => {
      if (ok) return;
      if (prep[lang]?.voice === voice) clearPreparing(lang);
      renderStage();
    });
  }
  renderStage();
}

/** `narration_status` of the story stage: it has started on a narration by
 *  itself (after a talk) or on request, or it has given up on one. */
function onNarrationStatus(ev) {
  const lang = ev.language;
  if (!(lang in prep)) return;
  const voice = ev.voice || '';
  const selected = voice === (store.state.config.voice || '');
  if (ev.status === 'rendering') {
    if (selected) setPreparing(lang, voice);
  } else if (ev.status === 'failed') {
    const waited = prep[lang]?.voice === voice;
    if (waited) clearPreparing(lang);
    if (waited || selected) toast(`The ${NARR_LANGS[lang]} narration failed: ${ev.detail || 'the story stage gave no reason'}`);
  }
  renderStage();
}

/** A `summary` arrived: what was being prepared may be there now. */
function settlePreparing() {
  const list = Array.isArray(store.summary?.narrations) ? store.summary.narrations : [];
  for (const lang of Object.keys(prep)) {
    if (prep[lang] && list.some((n) => n && n.language === lang && (n.voice || '') === prep[lang].voice)) clearPreparing(lang);
  }
}

// -------------------------------------------------------------- actions

const dlgStop = $('dlgStop');
const dlgExport = $('dlgExport');
const dlgHelp = $('dlgHelp');
const dlgImage = $('dlgImage');
const dlgRecord = $('dlgRecord');
const dlgUpload = $('dlgUpload');
const dlgReview = $('dlgReview');
const dlgVoiceDel = $('dlgVoiceDel');
const dlgSessions = $('dlgSessions');
const dialogs = [dlgStop, dlgExport, dlgHelp, dlgImage, dlgRecord, dlgUpload, dlgReview, dlgVoiceDel, dlgSessions];
const openDialog = () => dialogs.find((d) => d.open) || null;

function show(dlg) {
  if (openDialog()) return;
  dlg.showModal();
}

function toggleSession() {
  const p = phase();
  if (p === 'offline' || p === 'loading') return;
  if (store.state.running) {
    show(dlgStop);
    $('btnStopConfirm').focus();
    return;
  }
  const title = $('inTitle').value.trim();
  const talk = talkOf(talkKey);
  // what stands in the speaker fields is what the session starts with, also a name typed a moment ago
  const speakers = speakerInputs.map((input, ch) => input.value.trim() || `Speaker ${ch + 1}`);
  act('Start', () => post('/api/session/start', { ...(talk ? { talk: talk.key, title } : title ? { title } : {}), speakers }));
}

function addBookmark() {
  if (!store.state.running) {
    toast('Bookmarks need a running session.');
    return;
  }
  const input = $('inBookmark');
  const label = input.value.trim();
  input.value = '';
  act('Bookmark', async () => {
    const b = await post('/api/bookmark', label ? { label } : {});
    if (b && typeof b.id !== 'undefined') handle({ type: 'bookmark', ...b });
  });
}

function doExport(fmt) {
  if (!store.state.session) {
    toast('Nothing to export yet: there is no session.');
    return;
  }
  downloadExport(fmt);
}

function toggleOwnTheme() {
  const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
  root.dataset.theme = next;
  try {
    localStorage.setItem('livetx-operator-theme', next);
  } catch {
    /* private mode */
  }
}

$('btnSession').addEventListener('click', toggleSession);
$('btnStopConfirm').addEventListener('click', () => {
  dlgStop.close();
  act('Stop', () => post('/api/session/stop', {}));
});
$('btnStopCancel').addEventListener('click', () => dlgStop.close());
$('btnBookmark').addEventListener('click', addBookmark);
$('talks').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (b) pickTalk(b.dataset.key === talkKey ? null : b.dataset.key); // a second click takes the pick back
});
const togglePartials = () => setConfig({ show_partials: !store.state.config.show_partials });
const toggleTheme = () => setConfig({ theme: store.state.config.theme === 'dark' ? 'light' : 'dark' });
const toggleLayout = () => setConfig({ layout: store.state.config.layout === 'split' ? 'strip' : 'split' });
const toggleImages = () => setConfig({ images: store.state.config.images === false });
$('btnPartials').addEventListener('click', togglePartials);
$('btnTheme').addEventListener('click', toggleTheme);
$('btnLayout').addEventListener('click', toggleLayout);
$('btnImages').addEventListener('click', toggleImages);
$('btnHide').addEventListener('click', toggleHideLatest);
$('btnNarrDe').addEventListener('click', () => toggleNarration('de'));
$('btnNarrEn').addEventListener('click', () => toggleNarration('en'));
$('narrVoice').addEventListener('click', () => $('voices').closest('.panel').scrollIntoView({ block: 'nearest', behavior: 'smooth' }));
const synthesisPanel = initSynthesisPanel({ toast, setConfig });
$('choiceMode').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (b) setConfig({ audience_mode: b.dataset.value });
});
$('styles').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (b && b.dataset.key !== store.state.config.style) setConfig({ style: b.dataset.key });
});
$('minutes').addEventListener('click', (e) => {
  const row = e.target.closest('.item.minute');
  if (row) openImage(Number(row.dataset.minute));
});
$('stageThumb').addEventListener('click', () => {
  const latest = latestImage(true);
  if (latest) openImage(latest.n);
});
$('btnImgHide').addEventListener('click', () => toggleHide(imgN));
$('btnImgPrev').addEventListener('click', () => stepImage(-1));
$('btnImgNext').addEventListener('click', () => stepImage(1));
$('btnHelp').addEventListener('click', () => show(dlgHelp));
$('choiceDisplay').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (b) setConfig({ display_language: b.dataset.value });
});
micEls.forEach((b, ch) => b.addEventListener('click', () => toggleMic(ch)));
$('choiceLanguage').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (b) setConfig({ language: b.dataset.value });
});
$('choiceChunk').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (b) setConfig({ chunk_ms: Number(b.dataset.value) });
});
$('exportButtons').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (b) doExport(b.dataset.fmt);
});
$('btnExportAll').addEventListener('click', () => doExport('zip'));
dlgExport.addEventListener('click', (e) => {
  const b = e.target.closest('button[data-fmt]');
  if (!b) return;
  dlgExport.close();
  doExport(b.dataset.fmt);
});
for (const d of dialogs) {
  d.addEventListener('click', (e) => {
    if (e.target.closest('[data-close]')) d.close();
  });
}

// The standby title: what the audience display shows in standby. The service starts it as the
// name of the event; saved when the field is left or on Enter.
let standbyHintTimer = 0;
function renderStandbyTitle() {
  const input = $('inStandby');
  if (document.activeElement !== input) input.value = store.state.config.standby_title || '';
}
async function saveStandbyTitle() {
  const input = $('inStandby');
  const text = input.value.trim();
  if (text === (store.state.config.standby_title || '')) return;
  if (!(await setConfig({ standby_title: text }))) return;
  const hint = $('standbyHint');
  hint.textContent = 'saved';
  hint.classList.add('ok');
  clearTimeout(standbyHintTimer);
  standbyHintTimer = setTimeout(() => {
    hint.textContent = 'Enter saves';
    hint.classList.remove('ok');
  }, 1500);
}
$('inStandby').addEventListener('change', saveStandbyTitle);
$('inStandby').addEventListener('blur', renderStandbyTitle);
$('inStandby').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') e.target.blur(); // leaving the field saves it (change)
  else if (e.key === 'Escape') {
    e.target.value = store.state.config.standby_title || '';
    e.target.blur();
  }
});
on(['hello', 'config', 'state'], renderStandbyTitle);

// The title typed before a talk is announced when the field is left ("next talk"): the
// audience display shows it in standby while the standby title is empty.
let startingFromTitle = false;
$('inTitle').addEventListener('change', (e) => {
  if (startingFromTitle || store.state.running) return;
  setConfig({ next_title: e.target.value.trim() });
});
$('inTitle').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    startingFromTitle = !store.state.running; // Enter starts the session: nothing to announce
    e.target.blur();
    if (!store.state.running) toggleSession();
    startingFromTitle = false;
  }
});
$('inBookmark').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    addBookmark();
    e.target.blur();
  }
});
for (const input of speakerInputs) {
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      saveSpeakers();
      input.blur();
    }
  });
  input.addEventListener('blur', saveSpeakers); // clicking elsewhere saves too
}

// --------------------------------------------------------------- voices
// The voice library (GET /api/voices, event `voices`): a voice is made here
// from a reading through one of the microphones or from an uploaded file,
// judged as a draft, kept, and one of the kept ones is picked for the
// narration (config.voice). A service that does not know the library yet
// answers 404: the list is then simply empty.

const VOICE_LIMITS = { record_max_s: 60, upload_max_mb: 500, extensions: ['wav', 'mp3', 'm4a', 'mp4'] };
const lib = { reading: { de: '', en: '' }, limits: { ...VOICE_LIMITS } }; // what GET /api/voices says besides the voices
let voiceLoad = 0;

const voiceOf = (id) => (id && store.voices.find((v) => v && v.id === id)) || null;
const voicePath = (id) => `/api/voices/${encodeURIComponent(id)}`;
const fmtMinSec = (s) => `${Math.floor(s / 60)}:${pad2(Math.floor(s % 60))}`;

async function loadVoices() {
  const mine = (voiceLoad += 1);
  const data = await get('/api/voices').catch(() => null); // 404: no voice library
  if (mine !== voiceLoad) return;
  if (data && typeof data === 'object') {
    if (data.reading && typeof data.reading === 'object') lib.reading = { de: String(data.reading.de || ''), en: String(data.reading.en || '') };
    if (data.limits && typeof data.limits === 'object') lib.limits = { ...VOICE_LIMITS, ...data.limits };
    if (Array.isArray(data.voices)) handle({ type: 'voices', voices: data.voices, recording: data.recording || null });
  }
  renderVoices();
  renderRecord();
  renderUpload();
}

/** Take the voice object an answer carried into the library without waiting
 *  for the `voices` event, which brings the same. */
function applyVoice(v, recording = store.recording) {
  const list = [...store.voices];
  if (v && typeof v.id === 'string') {
    const i = list.findIndex((x) => x.id === v.id);
    if (i < 0) list.push(v);
    else {
      // an event may already have brought test sentences this answer does not know of
      const old = list[i];
      list[i] = { ...old, ...v, samples: { de: v.samples?.de || old.samples?.de || null, en: v.samples?.en || old.samples?.en || null } };
    }
  }
  handle({ type: 'voices', voices: list, recording });
}

/** DELETE a voice (a draft or a kept one). Resolves true if it is gone. */
async function removeVoice(id, what) {
  const ok = await act(what, async () => {
    await send('DELETE', voicePath(id));
    return true;
  });
  if (!ok) return false;
  handle({ type: 'voices', voices: store.voices.filter((v) => v.id !== id), recording: store.recording });
  if (store.state.config.voice === id) handle({ type: 'config', config: { voice: '' } }); // the service unselects it
  return true;
}

// ---- playback on this laptop: reference clips and test sentences share one
// player, so starting one stops the other. (The narration is played by the
// audience display, not here.)

const player = new Audio();
let clipKey = ''; // "<voice id>:ref|de|en" of what is playing, or ''

function syncClips() {
  for (const b of document.querySelectorAll('[data-clip]')) b.setAttribute('aria-pressed', String(b.dataset.clip === clipKey));
}

function stopClip() {
  if (!clipKey) return;
  clipKey = '';
  player.pause();
  syncClips();
}

function playClip(key, url) {
  if (clipKey === key || !url) {
    stopClip();
    return;
  }
  clipKey = key;
  player.src = url;
  const started = player.play();
  if (started && started.catch) {
    started.catch((err) => {
      if (clipKey !== key) return; // stopped, or another clip was started
      clipKey = '';
      syncClips();
      toast(`Playback failed: ${err && err.name === 'NotSupportedError' ? 'the clip could not be loaded' : err?.message || 'unknown reason'}`);
    });
  }
  syncClips();
}

player.addEventListener('ended', () => {
  clipKey = '';
  syncClips();
});

/** Turn a button into the play/stop button of one clip (disabled without a URL). */
function setClip(b, key, url, title) {
  b.dataset.clip = key;
  if (url) b.dataset.url = url;
  else delete b.dataset.url;
  b.disabled = !url;
  b.title = title;
  b.setAttribute('aria-pressed', String(key === clipKey));
  return b;
}

function clipButton(key, url, label, title) {
  const b = el('button', 'mini');
  b.type = 'button';
  b.append(el('i', 'ico'), el('span', '', label));
  return setClip(b, key, url, title);
}

const sampleTitle = (v, lang) =>
  v.samples?.[lang]
    ? `Play the ${NARR_LANGS[lang]} test sentence in this voice`
    : v.clone_error
      ? `No ${NARR_LANGS[lang]} test sentence: cloning failed`
      : `The ${NARR_LANGS[lang]} test sentence has not arrived yet`;

document.addEventListener('click', (e) => {
  const b = e.target instanceof Element ? e.target.closest('[data-clip]') : null;
  if (b && !b.disabled) playClip(b.dataset.clip, b.dataset.url);
});

// ---- the list

/** What to say about a voice besides its origin and length. */
function voiceState(v) {
  if (v.status === 'draft') return { text: 'draft – review', todo: true };
  if (v.clone_error) return { text: String(v.clone_error), bad: true };
  if (!v.samples?.de && !v.samples?.en) return { text: 'cloning…' };
  return { text: 'ready' };
}

let voicesKey = '';
let renaming = null; // id of the voice whose name is being edited

function renderVoices() {
  const list = store.voices.filter((v) => v && typeof v.id === 'string');
  const selected = store.state.config.voice || '';
  if (renaming && voiceOf(renaming)) return; // not under the operator's cursor; drawn when the name is done
  const key = JSON.stringify([list, selected]);
  if (key === voicesKey) return;
  voicesKey = key;

  const none = el('div', 'voice');
  const pickNone = el('button', 'voice-pick');
  pickNone.type = 'button';
  pickNone.dataset.act = 'none';
  pickNone.setAttribute('role', 'radio');
  pickNone.setAttribute('aria-checked', String(!selected));
  pickNone.title = 'No voice: the summary is not narrated';
  pickNone.append(el('span', 'pick-mark'), el('span', 'v-name', 'None'), el('span', 'v-note', 'no narration'));
  none.append(pickNone);

  const rows = list.map((v) => {
    const draft = v.status !== 'ready';
    const row = el('div', draft ? 'voice draft' : 'voice');
    row.dataset.id = v.id;
    const pick = el('button', 'voice-pick');
    pick.type = 'button';
    pick.dataset.act = draft ? 'review' : 'pick';
    if (!draft) {
      pick.setAttribute('role', 'radio');
      pick.setAttribute('aria-checked', String(v.id === selected));
    }
    pick.title = draft ? 'A draft: click to review it, then keep or discard it' : 'Use this voice for the narration';
    pick.append(el('span', 'pick-mark'), el('span', 'v-name', v.name || 'unnamed'));

    const state = voiceState(v);
    const meta = el('div', 'v-meta');
    meta.append(document.createTextNode(`${v.origin === 'upload' ? 'upload' : 'recording'} · ${fmtNum(v.seconds, 1)} s · `), el('span', state.bad ? 'bad' : state.todo ? 'todo' : '', state.text));
    meta.title = state.bad ? `The story stage could not clone this voice: ${state.text}` : '';
    meta.classList.toggle('wrap', !!state.bad);

    const tools = el('div', 'v-tools');
    const tool = (label, actName, title) => {
      const b = el('button', 'mini quiet', label);
      b.type = 'button';
      b.dataset.act = actName;
      b.title = title;
      return b;
    };
    tools.append(
      clipButton(`${v.id}:ref`, v.audio_url, 'Ref', 'Play the reference clip the voice is cloned from'),
      clipButton(`${v.id}:de`, v.samples?.de, 'DE', sampleTitle(v, 'de')),
      clipButton(`${v.id}:en`, v.samples?.en, 'EN', sampleTitle(v, 'en')),
      el('span', 'gap'),
      draft ? tool('Review', 'review', 'Listen to the draft, then keep or discard it') : tool('Rename', 'rename', 'Change the name'),
      tool('Delete', 'delete', 'Delete this voice'),
    );
    row.append(pick, meta, tools);
    return row;
  });
  $('voices').replaceChildren(none, ...rows, ...(rows.length ? [] : [el('div', 'empty', 'No voices yet: record or upload one.')]));
  const drafts = list.filter((v) => v.status !== 'ready').length;
  setText($('voicesNote'), drafts ? `${drafts} draft${drafts === 1 ? '' : 's'} to review` : 'use for narration');
}

/** Edit the name in place: Enter or leaving the field saves, Esc does not. */
function renameVoice(id) {
  const v = voiceOf(id);
  const row = [...$('voices').children].find((r) => r.dataset.id === id);
  if (!v || !row || renaming) return;
  const input = el('input', 'v-rename');
  input.type = 'text';
  input.maxLength = 60;
  input.autocomplete = 'off';
  input.spellcheck = false;
  input.value = v.name || '';
  input.setAttribute('aria-label', 'Name of the voice');
  row.querySelector('.voice-pick').replaceWith(input);
  renaming = id;
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const name = input.value.trim();
    if (save && name && name !== v.name) {
      const out = await act('Rename', () => send('PATCH', voicePath(id), { name }));
      if (out) applyVoice(out.id ? out : { ...v, name });
    }
    renaming = null;
    voicesKey = '';
    renderVoices();
  };
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      finish(true);
    } else if (e.key === 'Escape') finish(false);
  });
  input.addEventListener('blur', () => finish(true)); // clicking elsewhere saves too
  input.focus();
  input.select();
}

let deleting = null; // id of the voice the confirmation is about

function askDeleteVoice(id) {
  const v = voiceOf(id);
  if (!v || openDialog()) return;
  deleting = id;
  const used = store.state.config.voice === id ? ' It is the voice selected for the narration; afterwards none is selected.' : '';
  setText($('voiceDelWhat'), `“${v.name || 'unnamed'}”: the recording and its test sentences are removed. This cannot be undone.${used}`);
  dlgVoiceDel.showModal();
  $('btnVoiceDelConfirm').focus();
}

$('btnVoiceDelConfirm').addEventListener('click', () => {
  dlgVoiceDel.close();
  if (deleting) removeVoice(deleting, 'Delete');
  deleting = null;
});

$('voices').addEventListener('click', (e) => {
  const b = e.target.closest('[data-act]');
  if (!b) return;
  const id = b.closest('.voice')?.dataset.id || '';
  const actName = b.dataset.act;
  if (actName === 'none') {
    if (store.state.config.voice) setConfig({ voice: '' });
  } else if (actName === 'pick') {
    if (store.state.config.voice !== id) {
      // readings in the new voice, so that Play plays at once: first of what the audience display shows
      setConfig({ voice: id }).then(async () => {
        const slideFirst = store.state.config.audience_mode === 'synthesis';
        if (slideFirst) await synthesisPanel.prepare();
        prepareNarrations();
        if (!slideFirst) await synthesisPanel.prepare();
      });
    }
  } else if (actName === 'review') openReview(id);
  else if (actName === 'rename') renameVoice(id);
  else if (actName === 'delete') askDeleteVoice(id);
});

// ---- record: a reading through one of the transmitters

// state: idle | starting | recording | processing | failed
const rec = { state: 'idle', channel: 0, text: 'de', at: 0, took: 0, tick: 0, run: 0, error: '' };
const recLimit = () => Math.max(1, Number(lib.limits.record_max_s) || VOICE_LIMITS.record_max_s);
const cancelRecording = () => post('/api/voices/record/cancel').catch(() => {});

function renderRecTime() {
  const limit = recLimit();
  const s = rec.state === 'recording' ? Math.min(limit, (performance.now() - rec.at) / 1000) : rec.took;
  setText($('recTime'), fmtMinSec(s));
  $('recBar').style.width = `${((s / limit) * 100).toFixed(1)}%`;
}

/** The live level of every transmitter, in its option. */
function renderRecLevels() {
  if (!dlgRecord.open) return;
  const lv = store.conn === 'open' ? store.levels : null;
  for (const b of $('recChannels').children) {
    const rms = lv ? lv.rms?.[Number(b.dataset.ch)] ?? -200 : -200;
    b.querySelector('.rms').style.width = pct(rms);
    setText(b.querySelector('.tx-val'), lv ? `${fmtDb(rms)} dB` : '–');
  }
}

let recChannelsKey = '';
function renderRecord() {
  if (!dlgRecord.open) return;
  const locked = rec.state === 'starting' || rec.state === 'recording' || rec.state === 'processing';

  for (const b of $('recText').children) {
    b.setAttribute('aria-pressed', String(b.dataset.value === rec.text));
    b.disabled = locked || (b.dataset.value !== 'free' && !lib.reading[b.dataset.value]);
  }

  // one option per channel, named after its speaker
  const names = store.state.config.speakers || [];
  const count = clamp(names.length || store.state.device?.channels || 2, 1, 8);
  if (rec.channel >= count) rec.channel = 0;
  const box = $('recChannels');
  const key = JSON.stringify([names, count]);
  if (key !== recChannelsKey) {
    recChannelsKey = key;
    box.replaceChildren(
      ...Array.from({ length: count }, (_, ch) => {
        const b = el('button');
        b.type = 'button';
        b.dataset.ch = String(ch);
        b.setAttribute('role', 'radio');
        const meter = el('div', 'meter');
        meter.append(el('div', 'rms'));
        b.append(el('span', 'pick-mark'), el('b', 'chno num', String(ch + 1)), el('span', 'tx-name', names[ch] || `Speaker ${ch + 1}`), el('span', 'tx-val num', '–'), meter);
        return b;
      }),
    );
  }
  for (const b of box.children) {
    b.setAttribute('aria-checked', String(Number(b.dataset.ch) === rec.channel));
    b.disabled = locked;
  }
  renderRecLevels();

  const text = rec.text === 'free' ? '' : lib.reading[rec.text] || '';
  const reading = $('recReading');
  reading.classList.toggle('note', !text);
  reading.lang = text ? rec.text : 'en';
  setText(reading, text || (rec.text === 'free' ? 'No text: the person speaks freely, in German or English, about anything they like. At least 6 seconds of speech are needed.' : 'This service has not delivered a reading text. Choose free speech.'));

  $('recName').disabled = rec.state === 'processing';
  $('recConsent').disabled = locked;
  const complete = !!$('recName').value.trim() && $('recConsent').checked;
  const line = $('recLine');
  line.classList.toggle('on', rec.state === 'recording');
  line.classList.toggle('off', rec.state === 'idle' || rec.state === 'starting');
  setText($('recLimit'), `limit ${fmtMinSec(recLimit())}`);
  renderRecTime();

  const start = $('btnRecStart');
  start.hidden = !(rec.state === 'idle' || rec.state === 'starting');
  start.disabled = rec.state !== 'idle' || !complete || store.conn !== 'open';
  const stop = $('btnRecStop');
  stop.hidden = !(rec.state === 'recording' || rec.state === 'processing');
  stop.disabled = rec.state !== 'recording';
  $('btnRecAgain').hidden = rec.state !== 'failed';

  const msg = $('recMsg');
  msg.classList.toggle('bad', rec.state === 'failed');
  setText(
    msg,
    {
      idle: store.conn !== 'open' ? 'Not connected to the transcription service.' : complete ? 'Start, then the person reads the text aloud. At least 6 seconds of speech are needed.' : 'Enter the name and confirm the agreement to start.',
      starting: 'starting…',
      recording: `Recording transmitter ${rec.channel + 1}. Stop when the text has been read; the recording ends by itself at ${fmtMinSec(recLimit())}.`,
      processing: 'processing…',
      failed: rec.error,
    }[rec.state],
  );
}

/** Open the record dialog. `fresh`: for a new person; else with what is in
 *  it, or with `name` and `text` (de | en | free) of the take to be repeated. */
function openRecord(opts = {}) {
  if (openDialog()) return;
  const name = $('recName');
  const consent = $('recConsent');
  if (opts.fresh) {
    name.value = '';
    consent.checked = false;
  } else if (typeof opts.name === 'string' && opts.name !== name.value.trim()) {
    name.value = opts.name; // another person than the one the agreement was confirmed for
    consent.checked = false;
  }
  if (opts.text) rec.text = opts.text;
  if (rec.text !== 'free' && !lib.reading[rec.text]) rec.text = ['de', 'en'].find((lang) => lib.reading[lang]) || 'free';
  rec.run += 1;
  rec.state = 'idle';
  rec.took = 0;
  rec.error = '';
  // A take left running (this page was reloaded in the middle of one) would block the next.
  if (store.recording) cancelRecording();
  dlgRecord.showModal();
  renderRecord();
  if (name.value.trim() && !$('btnRecStart').disabled) $('btnRecStart').focus();
  else name.focus();
}

async function startRecording() {
  if (rec.state !== 'idle') return;
  const run = (rec.run += 1);
  rec.state = 'starting';
  rec.took = 0;
  renderRecord();
  try {
    await post('/api/voices/record/start', { channel: rec.channel });
  } catch (err) {
    if (run !== rec.run) return;
    rec.state = 'failed';
    rec.error = `The recording did not start: ${err.message}`;
    renderRecord();
    return;
  }
  if (run !== rec.run || rec.state !== 'starting') {
    cancelRecording(); // the dialog was closed in the meantime
    return;
  }
  rec.state = 'recording';
  rec.at = performance.now();
  clearInterval(rec.tick);
  rec.tick = setInterval(() => {
    if ((performance.now() - rec.at) / 1000 >= recLimit()) stopRecording(); // the limit: what was said until now is the take
    else renderRecTime();
  }, 100);
  renderRecord();
  $('btnRecStop').focus();
}

async function stopRecording() {
  if (rec.state !== 'recording') return;
  const run = rec.run;
  clearInterval(rec.tick);
  rec.took = Math.min(recLimit(), (performance.now() - rec.at) / 1000);
  rec.state = 'processing';
  renderRecord();
  const here = () => run === rec.run && dlgRecord.open; // still the dialog this take was made in
  let voice = null;
  try {
    voice = await post('/api/voices/record/stop', {
      name: $('recName').value.trim() || 'Unnamed voice',
      language: rec.text === 'free' ? null : rec.text,
      consent: true,
    });
  } catch (err) {
    // Unusable: the service has dropped the take and says why.
    if (here()) {
      rec.state = 'failed';
      rec.error = `This take cannot be used: ${err.message}`;
      renderRecord();
      $('btnRecAgain').focus();
    } else {
      if (run === rec.run) rec.state = 'idle';
      toast(`The recording could not be used: ${err.message}`);
    }
    return;
  }
  applyVoice(voice, null);
  if (run !== rec.run) return;
  rec.state = 'idle';
  if (dlgRecord.open) dlgRecord.close();
  if (voice && voice.id) openReview(voice.id);
}

$('btnVoiceRecord').addEventListener('click', () => openRecord({ fresh: true }));
$('btnRecStart').addEventListener('click', startRecording);
$('btnRecStop').addEventListener('click', stopRecording);
$('btnRecAgain').addEventListener('click', () => {
  if (store.recording) cancelRecording();
  rec.state = 'idle';
  rec.took = 0;
  rec.error = '';
  renderRecord();
  if (!$('btnRecStart').disabled) $('btnRecStart').focus();
});
$('recName').addEventListener('input', renderRecord);
$('recConsent').addEventListener('change', renderRecord);
$('recText').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b || b.disabled) return;
  rec.text = b.dataset.value;
  renderRecord();
});
$('recChannels').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b || b.disabled) return;
  rec.channel = Number(b.dataset.ch);
  renderRecord();
});
// Closing it (Cancel, Esc) gives a running recording up.
dlgRecord.addEventListener('close', () => {
  clearInterval(rec.tick);
  if (rec.state === 'starting' || rec.state === 'recording') {
    rec.run += 1;
    act('Cancel', () => post('/api/voices/record/cancel'));
  }
  if (rec.state !== 'processing') rec.state = 'idle'; // a take that is being processed still becomes a draft
});

// ---- upload: an audio or video file

// state: idle | uploading | processing | failed
const up = { state: 'idle', req: null, run: 0, share: 0, error: '', auto: '' };

function uploadExtensions() {
  const more = Array.isArray(lib.limits.extensions) ? lib.limits.extensions : [];
  return [...new Set([...VOICE_LIMITS.extensions, ...more].map((x) => String(x).toLowerCase().replace(/^\./, '')).filter((x) => /^[a-z0-9]+$/.test(x)))];
}

const uploadMaxMb = () => Number(lib.limits.upload_max_mb) || VOICE_LIMITS.upload_max_mb;

function renderUpload() {
  if (!dlgUpload.open) return;
  const busy = up.state === 'uploading' || up.state === 'processing';
  const file = $('upFile').files[0] || null;
  const complete = !!file && !!$('upName').value.trim() && $('upConsent').checked;
  for (const id of ['upFile', 'upName', 'upConsent']) $(id).disabled = busy;
  $('upLine').classList.toggle('off', !busy);
  $('upBar').style.width = `${(up.share * 100).toFixed(1)}%`;
  setText($('upPct'), `${Math.round(up.share * 100)} %`);
  $('btnUpStart').hidden = up.state === 'failed';
  $('btnUpStart').disabled = busy || !complete || store.conn !== 'open';
  $('btnUpAgain').hidden = up.state !== 'failed';
  const msg = $('upMsg');
  msg.classList.toggle('bad', up.state === 'failed');
  setText(
    msg,
    {
      idle: store.conn !== 'open' ? 'Not connected to the transcription service.' : !file ? 'Choose a file.' : complete ? 'Ready to upload.' : 'Enter the name and confirm the agreement to upload.',
      uploading: 'uploading…',
      processing: 'processing…',
      failed: up.error,
    }[up.state],
  );
}

/** Open the upload dialog. `fresh`: for a new person; `name`: to replace a draft of that name. */
function openUpload(opts = {}) {
  if (openDialog()) return;
  const name = $('upName');
  const consent = $('upConsent');
  if (opts.fresh) {
    name.value = '';
    consent.checked = false;
    up.auto = '';
  } else if (typeof opts.name === 'string' && opts.name !== name.value.trim()) {
    name.value = opts.name;
    consent.checked = false;
    up.auto = '';
  }
  const exts = uploadExtensions();
  $('upFile').value = '';
  $('upFile').accept = exts.map((x) => `.${x}`).join(',');
  setText($('upWhat'), `An audio or video file in which one person speaks, with at least 6 seconds of speech: ${exts.join(', ')}, up to ${fmtNum(uploadMaxMb())} MB.`);
  up.run += 1;
  up.state = 'idle';
  up.share = 0;
  up.error = '';
  dlgUpload.showModal();
  renderUpload();
}

/** The reason a refused upload is shown with: the server's, or one for the bare status. */
function uploadReason(err) {
  const bare = /^\d{3}\b/.test(err.message);
  if (err.status === 413 && bare) return `The file is too large: the limit is ${fmtNum(uploadMaxMb())} MB.`;
  if (err.status === 415 && bare) return `This kind of file cannot be used. Possible are: ${uploadExtensions().join(', ')}.`;
  if (err.status === 422) return `This file cannot be used: ${err.message}`;
  return err.message;
}

async function startUpload() {
  if (up.state !== 'idle') return;
  const file = $('upFile').files[0];
  const name = $('upName').value.trim();
  if (!file || !name || !$('upConsent').checked) return;
  if (file.size > uploadMaxMb() * 1024 * 1024) {
    up.state = 'failed';
    up.error = `This file is too large: ${fmtNum(file.size / 1048576, 0)} MB, the limit is ${fmtNum(uploadMaxMb())} MB.`;
    renderUpload();
    return;
  }
  const run = (up.run += 1);
  up.state = 'uploading';
  up.share = 0;
  renderUpload();
  const query = new URLSearchParams({ name, filename: file.name, consent: '1' });
  const req = upload(`/api/voices/upload?${query}`, file, (share) => {
    if (run !== up.run) return;
    up.share = clamp(share, 0, 1);
    if (share >= 1 && up.state === 'uploading') up.state = 'processing'; // sent: the service now cuts and checks it
    renderUpload();
  });
  up.req = req;
  let voice = null;
  try {
    voice = await req;
  } catch (err) {
    if (run !== up.run || err.aborted) return;
    up.state = 'failed';
    up.error = uploadReason(err);
    renderUpload();
    $('btnUpAgain').focus();
    return;
  } finally {
    if (up.req === req) up.req = null;
  }
  applyVoice(voice);
  if (run !== up.run) return;
  up.state = 'idle';
  if (dlgUpload.open) dlgUpload.close();
  if (voice && voice.id) openReview(voice.id);
}

$('btnVoiceUpload').addEventListener('click', () => openUpload({ fresh: true }));
$('btnUpStart').addEventListener('click', startUpload);
$('btnUpAgain').addEventListener('click', () => {
  const input = $('upFile');
  input.value = '';
  up.state = 'idle';
  up.share = 0;
  up.error = '';
  renderUpload();
  input.focus();
  input.click(); // straight to the file picker
});
$('upFile').addEventListener('change', (e) => {
  const file = e.target.files[0];
  const name = $('upName');
  if (file && (!name.value.trim() || name.value === up.auto)) {
    // the name of the person is often the name of the file
    name.value = file.name.replace(/\.[^.]+$/, '').replace(/[_]+/g, ' ').trim().slice(0, 60);
    up.auto = name.value;
  }
  if (up.state === 'failed') up.state = 'idle';
  renderUpload();
});
$('upName').addEventListener('input', renderUpload);
$('upConsent').addEventListener('change', renderUpload);
// Closing it (Cancel, Esc) gives a running upload up.
dlgUpload.addEventListener('close', () => {
  up.run += 1;
  if (up.req) up.req.abort();
  up.req = null;
  up.state = 'idle';
});

// ---- review of a draft: keep it, do it again, or discard it

let reviewId = null;
let reviewBusy = false;

function renderReview() {
  if (!dlgReview.open) return;
  const v = voiceOf(reviewId);
  if (!v || v.status === 'ready') {
    dlgReview.close(); // kept or deleted, here or elsewhere
    return;
  }
  const uploaded = v.origin === 'upload';
  setText($('revTitle'), `Review: ${v.name || 'unnamed voice'}`);
  setText($('revWhat'), `A draft from ${uploaded ? 'an uploaded file' : 'a recording'}. Listen to the clip and to the cloned voice, then keep it, ${uploaded ? 'upload another file' : 'record again'} or discard it.`);
  setClip($('btnRevRef'), `${v.id}:ref`, v.audio_url, 'Play the reference clip the voice is cloned from');
  setFigure($('revSeconds'), fmtNum(v.seconds, 1), 's');
  setFigure($('revSpeech'), fmtNum(v.speech_s, 1), 's');
  setFigure($('revLevel'), fmtNum(v.level_db, 1), 'dB');
  const read = typeof v.match === 'number'; // a reading: how much of the text was heard
  $('revMatchFig').hidden = !read;
  setFigure($('revMatch'), read ? fmtNum(v.match * 100, 0) : '–', '%');
  const words = (v.transcript || '').trim();
  const transcript = $('revTranscript');
  transcript.classList.toggle('none', !words);
  if (v.language) transcript.lang = v.language;
  setText(transcript, words || 'No words were recognised in the clip.');
  setClip($('btnRevDe'), `${v.id}:de`, v.samples?.de, sampleTitle(v, 'de'));
  setClip($('btnRevEn'), `${v.id}:en`, v.samples?.en, sampleTitle(v, 'en'));
  const note = $('revNote');
  const both = !!(v.samples?.de && v.samples?.en);
  note.classList.toggle('bad', !!v.clone_error);
  // the test sentences are spoken by the story stage: without it there are none to wait for
  const waiting = stageState() === 'live' || stageState() === 'offline' ? 'cloning the voice… about 10 s' : 'The story stage is not connected: the test sentences arrive once it is.';
  setText(note, v.clone_error ? `Cloning failed: ${v.clone_error}` : both ? 'Both test sentences are ready.' : waiting);
  setText($('btnRevAgain'), uploaded ? 'Upload another file' : 'Record again');
  for (const id of ['btnRevKeep', 'btnRevAgain', 'btnRevDiscard']) $(id).disabled = reviewBusy;
}

function openReview(id) {
  if (!voiceOf(id) || openDialog()) return;
  reviewId = id;
  reviewBusy = false;
  dlgReview.showModal();
  renderReview();
}

/** One of the three decisions; the buttons are off while it is on its way. */
async function decideReview(fn) {
  const v = voiceOf(reviewId);
  if (!v || reviewBusy) return;
  reviewBusy = true;
  renderReview();
  try {
    await fn(v);
  } finally {
    reviewBusy = false;
    renderReview();
  }
}

$('btnRevKeep').addEventListener('click', () =>
  decideReview(async (v) => {
    const kept = await act('Keep', async () => (await post(`${voicePath(v.id)}/keep`)) || {});
    if (!kept) return;
    applyVoice(kept.id ? kept : { ...v, status: 'ready' }); // ready: the dialog closes itself
  }),
);
$('btnRevAgain').addEventListener('click', () =>
  decideReview(async (v) => {
    if (!(await removeVoice(v.id, 'Discard'))) return;
    if (dlgReview.open) dlgReview.close();
    if (v.origin === 'upload') openUpload({ name: v.name || '' });
    else openRecord({ name: v.name || '', text: typeof v.match === 'number' && lib.reading[v.language] ? v.language : rec.text });
  }),
);
$('btnRevDiscard').addEventListener('click', () => decideReview((v) => removeVoice(v.id, 'Discard')));
dlgReview.addEventListener('close', () => {
  if (reviewId && clipKey.startsWith(`${reviewId}:`)) stopClip();
  reviewId = null;
});

// ------------------------------------------------------------- keyboard

const EXPORT_KEYS = { 1: 'md', 2: 'srt', 3: 'vtt', 4: 'json', 5: 'zip' };

document.addEventListener('keydown', (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return;
  const target = e.target;
  const typing = target instanceof HTMLElement && (target.matches('input, textarea, select') || target.isContentEditable);
  const dlg = openDialog();

  if (e.key === 'Escape') {
    if (dlg) {
      e.preventDefault();
      dlg.close();
    } else if (typing) {
      // Leave the field without saving a half-typed speaker name.
      const ch = speakerInputs.indexOf(target);
      if (ch >= 0) target.value = store.state.config.speakers?.[ch] ?? '';
      target.blur();
    }
    return;
  }
  if (typing) return;

  const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;

  if (dlg) {
    if (dlg === dlgExport && EXPORT_KEYS[key]) {
      e.preventDefault();
      dlg.close();
      doExport(EXPORT_KEYS[key]);
    } else if (dlg === dlgHelp && key === '?') {
      e.preventDefault();
      dlg.close();
    } else if (dlg === dlgImage && (key === 'h' || key === 'ArrowLeft' || key === 'ArrowRight')) {
      e.preventDefault();
      if (key === 'h') toggleHide(imgN);
      else stepImage(key === 'ArrowLeft' ? -1 : 1);
    }
    return; // no global shortcuts behind a dialog
  }

  if (e.code === 'Digit0' && !e.ctrlKey && !e.metaKey && !e.altKey) { // by position: Shift+0 is another character on every layout
    e.preventDefault();
    toggleBlank(e.shiftKey ? 'white' : 'black');
    return;
  }

  const actions = {
    s: toggleSession,
    k: nextTalk,
    b: addBookmark,
    1: () => setConfig({ language: 'de' }),
    2: () => setConfig({ language: 'en' }),
    3: () => setConfig({ language: 'auto' }),
    4: () => setConfig({ display_language: '' }),
    5: () => setConfig({ display_language: 'en' }),
    m: () => toggleMic(e.shiftKey ? 0 : 1),
    q: () => setConfig({ chunk_ms: 320 }),
    w: () => setConfig({ chunk_ms: 560 }),
    e: () => setConfig({ chunk_ms: 1120 }),
    p: togglePartials,
    t: toggleTheme,
    7: () => setConfig({ audience_mode: 'live' }),
    8: () => setConfig({ audience_mode: 'story' }),
    9: () => setConfig({ audience_mode: 'standby' }),
    6: () => setConfig({ audience_mode: 'synthesis' }),
    g: () => synthesisPanel.play(),
    l: toggleLayout,
    i: toggleImages,
    y: nextStyle,
    h: toggleHideLatest,
    v: () => toggleNarration(e.shiftKey ? 'en' : 'de'),
    d: toggleOwnTheme,
    n: () => {
      speakerInputs[0].focus();
      speakerInputs[0].select();
    },
    x: () => show(dlgExport),
    '?': () => show(dlgHelp),
  };
  const fn = actions[key];
  if (!fn) return;
  e.preventDefault();
  // A focused button would otherwise keep reacting to Space/Enter.
  if (document.activeElement instanceof HTMLElement && document.activeElement !== document.body) document.activeElement.blur();
  fn();
});

// --------------------------------------------------------------- events

function renderAll() {
  renderSession();
  renderProgramme();
  renderConfig();
  renderAlarms();
  renderLevels();
  renderDevice();
  renderStats();
  renderTelemetry();
  renderBookmarks();
  renderMinutes();
  renderVoices();
  renderStage();
}

// Nobody tells us when the audience browser has finished playing.
function endNarrationAfter(seconds) {
  clearTimeout(narr.timer);
  narr.timer = setTimeout(() => narrationState(false), Math.max(0, seconds) * 1000 + 500);
}

/** A `summary_play` event: the audience display starts or stops a narration. */
function narrationState(playing, ev) {
  clearTimeout(narr.timer);
  narr.playing = playing;
  narr.lang = playing ? (ev && NARR_LANGS[ev.language] ? ev.language : narr.want || 'de') : null;
  narr.url = playing ? (ev && ev.audio_url) || narrationOf(narr.lang)?.url || store.summary?.audio_url || null : null;
  narr.since = performance.now();
  narr.want = null;
  if (playing && narr.url) {
    probeNarration(narr.url);
    const length = narrLengths.get(narr.url);
    if (length) endNarrationAfter(length);
  }
  renderStage();
}

on('hello', () => {
  renderAll();
  rebuildTranscript();
  loadProgramme(); // also after a reconnect: the service may have been restarted with another programme
  loadVoices(); // the reading texts and the limits; the voices themselves also come with hello
  setTimeout(() => root.classList.remove('booting'), 300);
});
on('conn', () => {
  renderSession();
  renderAlarms();
  renderLevels();
  renderDevice();
  renderStage();
  renderRecord();
  renderUpload();
});
let stateKey = '';
const sessionKey = () => `${store.state.session?.id}|${store.state.running}`;
on(['hello', 'session'], () => {
  stateKey = sessionKey();
});
on('state', () => {
  renderAll();
  if (sessionKey() !== stateKey) {
    stateKey = sessionKey();
    rebuildTranscript(); // session started or stopped without a `session` event
  }
});
// ---- which talk the pages show while none is running (the review at the end)
const selReview = $('selReview');
let reviewKey = '';
async function loadReview() {
  let sessions = [];
  try {
    sessions = await get('/api/sessions');
  } catch {
    return; // a service without that list, or the simulator: the selector stays as it is
  }
  if (!Array.isArray(sessions)) return;
  const shown = store.state.session?.id || '';
  const key = JSON.stringify([sessions.map((s) => [s.id, s.title, s.stopped_wall]), shown, store.state.running]);
  if (key === reviewKey) return;
  reviewKey = key;
  selReview.replaceChildren(...sessions.map((s, i) => {
    const o = document.createElement('option');
    const time = String(s.started_wall || '').slice(11, 16);
    o.value = s.id;
    o.textContent = `${time}  ${s.title || 'untitled'}${i === 0 ? '  (latest)' : ''}${s.stopped_wall ? '' : '  (running)'}`;
    o.selected = s.id === shown;
    return o;
  }));
  selReview.disabled = !!store.state.running || sessions.length < 2;
}
selReview.addEventListener('change', () => {
  act('Show talk', () => post('/api/review', { session: selReview.value })).then(loadReview);
});

// ---- all sessions, with the way to delete one. Deleting takes two clicks on the same row:
// "Delete", then "Delete for good"; anything else (Keep, Esc, closing) leaves the session alone.
const sessList = $('sessList');
let sessAll = [];
let sessAsk = ''; // id of the session whose row asks for the confirmation
function renderSessions() {
  const shown = store.state.session?.id || '';
  if (!sessAll.some((s) => s.id === sessAsk)) sessAsk = '';
  sessList.replaceChildren(...sessAll.map((s) => {
    const row = el('li', 'sess-row');
    row.dataset.id = s.id;
    const wall = String(s.started_wall || '');
    const what = el('div', 'sess-what');
    what.append(el('span', 'sess-title', s.title || 'untitled'),
      el('span', 'sess-when num', `${wall.slice(8, 10)}.${wall.slice(5, 7)}.${wall.slice(0, 4)} ${wall.slice(11, 16)}`
        + `${!s.stopped_wall ? ' · running' : s.id === shown ? ' · shown on the pages' : ''}`));
    row.append(what);
    const acts = el('div', 'sess-acts');
    if (!s.stopped_wall) {
      acts.append(el('span', 'sess-note', 'stop it first'));
    } else if (sessAsk === s.id) {
      row.classList.add('asking');
      const yes = el('button', 'btn danger', 'Delete for good');
      yes.type = 'button';
      yes.dataset.act = 'confirm';
      const no = el('button', 'btn', 'Keep');
      no.type = 'button';
      no.dataset.act = 'keep';
      acts.append(yes, no);
    } else {
      const del = el('button', 'btn', 'Delete');
      del.type = 'button';
      del.dataset.act = 'ask';
      acts.append(del);
    }
    row.append(acts);
    return row;
  }));
  if (!sessAll.length) sessList.append(el('li', 'sess-empty', 'No sessions yet.'));
}
async function loadSessions() {
  try {
    const list = await get('/api/sessions');
    if (Array.isArray(list)) sessAll = list;
  } catch {
    // keep what is shown
  }
  renderSessions();
}
$('btnSessions').addEventListener('click', () => {
  if (openDialog()) return;
  sessAsk = '';
  renderSessions();
  dlgSessions.showModal();
  loadSessions();
});
dlgSessions.addEventListener('close', () => {
  sessAsk = '';
});
sessList.addEventListener('click', async (e) => {
  const b = e.target.closest('button[data-act]');
  const id = b?.closest('.sess-row')?.dataset.id;
  if (!id) return;
  if (b.dataset.act === 'ask') {
    sessAsk = id;
    renderSessions();
    sessList.querySelector('.asking [data-act="keep"]')?.focus(); // Enter on the default keeps it
  } else if (b.dataset.act === 'keep') {
    sessAsk = '';
    renderSessions();
  } else if (b.dataset.act === 'confirm') {
    b.disabled = true;
    const gone = await act('Delete session', () => send('DELETE', `/api/sessions/${encodeURIComponent(id)}`));
    sessAsk = '';
    if (gone) toast('Session deleted.');
    await loadSessions();
    loadReview();
    loadProgramme(); // a talk whose only session is gone has not been held
  }
});
on('hello', () => {
  if (dlgSessions.open) loadSessions(); // deleted or started elsewhere
});
on('hello', loadReview);
on('state', loadReview);

on('session', (ev) => {
  loadReview();
  renderSession();
  renderStats();
  if (ev.session?.talk) held.add(ev.session.talk);
  if (ev.event === 'started') {
    rebuildTranscript();
    renderBookmarks();
    renderMinutes();
    for (const lang of Object.keys(prep)) clearPreparing(lang); // those narrations were the last session's
    narrationState(false);
    $('inBookmark').value = '';
    talkPicked = false; // that pick is used up
  } else if (ev.event === 'stopped') {
    for (const [id, r] of [...rowEls]) if (r.row.classList.contains('partial')) dropRow(id);
    $('inTitle').value = ''; // the next session gets its own title
    suggestTalk(); // ... and, with a programme, the next talk
  }
  renderProgramme();
});
let transcriptLanguage = '';
on('hello', () => {
  transcriptLanguage = store.state.config.display_language || '';
});
on('config', () => {
  if ((store.state.config.display_language || '') !== transcriptLanguage) {
    transcriptLanguage = store.state.config.display_language || '';
    rebuildTranscript(); // every row changes which of its two texts is on top
  }
  renderConfig();
  renderSession();
  renderAlarms();
  renderVoices();
  renderStage();
  renderRecord(); // the transmitters carry the speaker names
});
on('voices', () => {
  if (clipKey && !voiceOf(clipKey.split(':')[0])) stopClip(); // the voice that was playing is gone
  renderVoices();
  renderReview();
  renderStage(); // the name of the selected voice
});
on('image', () => {
  renderMinutes();
  renderStage();
});
on('summary', () => {
  settlePreparing();
  renderStage();
});
on('narration_status', onNarrationStatus);
on('stage', () => {
  renderStageHealth();
  renderAlarms();
});
on('summary_play', (ev) => narrationState(ev.action === 'play', ev));
on('partial', (p) => putRow(p, true));
on('final', (seg) => putRow(seg, false));
on('translation', (seg) => {
  if (rowEls.has(seg.id)) putRow(seg, false); // the story machine's translation takes the place of the first one
});
on('segment_dropped', (ev) => dropRow(ev.id));
on('minute', () => {
  renderMinutes();
  renderStage();
});
on('bookmark', renderBookmarks);
on('levels', () => {
  renderLevels();
  renderRecLevels();
  renderAlarms(); // silence duration counts up
});
on('alarms', () => {
  renderAlarms();
  renderDevice();
  renderLevels();
  renderStats();
});
on('stats', () => {
  renderStats();
  renderAlarms();
});
on('telemetry', (t) => {
  const ms = typeof t.wall === 'string' ? Date.parse(t.wall) : NaN;
  if (isFinite(ms)) serverSkew = ms - Date.now();
  renderTelemetry();
});

setInterval(renderClock, 200);
setInterval(() => {
  renderStage(); // "last message … ago" and the age of the heartbeat count up
  renderAlarms(); // ... until the story stage counts as silent
  renderReview(); // ... and a draft's test sentences are not to be waited for
}, 1000);

renderAll();
rebuildTranscript();
connect();

// Demo only: ?demo_dialog=help|stop|export|image|record|upload|review opens a dialog straight away.
if (DEMO && params.get('demo_dialog')) {
  const dlg = { help: dlgHelp, stop: dlgStop, export: dlgExport }[params.get('demo_dialog')];
  if (dlg) dlg.showModal();
  // the voice dialogs need the library first; review opens the first draft (demo_voices=states has one)
  const voiceDialog = { record: () => openRecord({ fresh: true }), upload: () => openUpload({ fresh: true }), review: () => openReview(store.voices.find((v) => v.status === 'draft')?.id) }[params.get('demo_dialog')];
  if (voiceDialog) setTimeout(voiceDialog, 500);
  // demo_dialog=image opens the preview of the newest image (demo_images=1)
  if (params.get('demo_dialog') === 'image') setTimeout(() => latestImage(true) && openImage(latestImage(true).n), 500);
}
