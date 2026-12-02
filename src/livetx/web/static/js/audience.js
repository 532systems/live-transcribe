// Audience view. No controls except F (fullscreen).
//
// What it shows follows the operator's settings (config event):
//   audience_mode  live     the transcript, with the minute tiles underneath
//                  story    the illustrated summary of the talk, its
//                           language versions side by side
//                  standby  a title, nothing else: the standby title, else the (next) talk's
//                  synthesis  one slide across the talks of the event: three bullets per talk
//                           and what the talks have to do with each other (the AI's own take)
//   layout         strip    transcript across the full width
//                  split    transcript left, the latest picture large on the right
//   images         false    no pictures anywhere (and the strip layout)
//   display_language  ''    the transcript as it was spoken
//                  en, de   what was said in the other language is shown in
//                           its translation. That comes with the finished
//                           sentence: until then the words stand as spoken,
//                           in the lighter colour of text still in the making
//
// Pictures come from the story stage (minute_image events, see
// docs/INTERFACE.md). A page script can also set one by hand; that wins over
// what the stage delivered:
//   window.setMinuteImage(n, url)   put an image on minute n
//   window.setMinuteImage(n, null)  back to what the stage delivered
// Each tile is <div class="tile" data-minute="n">; the image goes into its
// .box as an <img>.
//
// URL parameters: theme=dark|light (override), ui=de|en (language of the few
// interface words), slots=N (tiles visible at once, default 15), event=NAME
// (shown in standby when neither a standby title nor a talk's title is set).

import { store, on, connect, params, sessionTime, fmtClock, speakerName, themeOverride, clamp, stageAge } from './core.js';

const $ = (id) => document.getElementById(id);
const root = document.documentElement;
const els = {
  status: $('status'),
  statusText: $('statusText'),
  title: $('title'),
  clock: $('clock'),
  transcript: $('transcript'),
  viewport: $('viewport'),
  flow: $('flow'),
  notice: $('notice'),
  noticeText: $('noticeText'),
  track: $('track'),
  stage: $('stage'),
  picture: $('picture'),
  frame: $('frame'),
  picN: $('picN'),
  picT: $('picT'),
  picCaption: $('picCaption'),
  story: $('story'),
  storyKicker: $('storyKicker'),
  storyVersions: $('storyVersions'),
  storySound: $('storySound'),
  storySoundText: $('storySoundText'),
  sheet: $('sheet'),
  standbyTitle: $('standbyTitle'),
  synthesis: $('synthesis'),
  synKicker: $('synKicker'),
  synHeadline: $('synHeadline'),
  synTalks: $('synTalks'),
  synPoints: $('synPoints'),
  synSound: $('synSound'),
  synSoundText: $('synSoundText'),
  narration: $('narration'),
};

const UI = {
  en: {
    title: 'Live transcript',
    live: 'Live',
    standby: 'Standby',
    ended: 'Ended',
    preparing: 'Preparing',
    connecting: 'Connecting',
    reconnecting: 'Reconnecting',
    nConnecting: 'Connecting …',
    nPreparing: 'Getting ready …',
    nStandby: 'The live transcript starts shortly.',
    nListening: 'Listening …',
    nEnded: 'The session has ended.',
    minute: 'Minute',
    picWaiting: 'The first picture follows shortly.',
    summary: 'Summary',
    summaryPending: 'The summary is being prepared.',
    // label over each version of the summary: the language's own name, whatever the interface language
    languages: { de: 'Deutsch', en: 'English' },
    sound: 'Click to enable sound',
    eventName: 'Event name',
  },
  de: {
    title: 'Live-Transkript',
    live: 'Live',
    standby: 'Bereit',
    ended: 'Beendet',
    preparing: 'Vorbereitung',
    connecting: 'Verbinden',
    reconnecting: 'Verbinden',
    nConnecting: 'Verbindung wird aufgebaut …',
    nPreparing: 'Wird vorbereitet …',
    nStandby: 'Das Live-Transkript beginnt in Kürze.',
    nListening: 'Bereit …',
    nEnded: 'Die Sitzung ist beendet.',
    minute: 'Minute',
    picWaiting: 'Das erste Bild folgt in Kürze.',
    summary: 'Zusammenfassung',
    summaryPending: 'Die Zusammenfassung wird vorbereitet.',
    languages: { de: 'Deutsch', en: 'English' },
    sound: 'Klicken, um den Ton einzuschalten',
    eventName: 'Name der Veranstaltung',
  },
};
const uiLang = params.get('ui') === 'de' ? 'de' : 'en';
const L = UI[uiLang];
root.lang = uiLang;

const NBSP = String.fromCharCode(160); // keeps an empty line's height
const MAX_SEGMENTS = 60; // segments kept in the DOM (about four minutes)
const SLOTS = clamp(parseInt(params.get('slots'), 10) || 15, 5, 30);

// ------------------------------------------------------------- scrolling
// The flow is anchored to the bottom of the viewport and moved with a
// transform. Height changes glide (critically damped), and removing old
// blocks at the top shifts current and target together, so nothing jumps.

const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;

const scroller = (() => {
  const TAU = 170; // ms
  let cur = 0;
  let target = 0;
  let raf = 0;
  let last = 0;

  function apply() {
    els.flow.style.transform = `translate3d(0, ${-cur.toFixed(2)}px, 0)`;
  }

  function step(now) {
    const dt = Math.min(100, now - last);
    last = now;
    cur += (target - cur) * (1 - Math.exp(-dt / TAU));
    if (Math.abs(target - cur) < 0.4) cur = target;
    apply();
    raf = cur === target ? 0 : requestAnimationFrame(step);
  }

  return {
    get top() {
      return cur; // flow coordinate of the viewport's top edge
    },
    update(snap) {
      target = els.flow.offsetHeight - els.viewport.clientHeight;
      if (snap || reducedMotion || document.hidden) {
        cur = target;
        cancelAnimationFrame(raf);
        raf = 0;
        apply();
      } else if (!raf && cur !== target) {
        last = performance.now();
        raf = requestAnimationFrame(step);
      }
    },
    shift(dy) {
      cur -= dy;
      target -= dy;
      apply();
    },
  };
})();

function lineHeight() {
  return parseFloat(getComputedStyle(els.flow).lineHeight) || 60;
}

function fitViewport() {
  const lh = lineHeight();
  const height = els.transcript.clientHeight;
  const lines = Math.max(1, Math.floor(height / lh + 0.02));
  els.viewport.style.height = `${lines * lh}px`;
  // What is left above the first whole line; the large picture hangs from there.
  const rem = parseFloat(getComputedStyle(root).fontSize) || 16;
  els.stage.style.setProperty('--slack', `${(Math.max(0, height - lines * lh) / rem).toFixed(3)}rem`);
  scroller.update(true);
}

// ------------------------------------------------------------ transcript

const segEls = new Map(); // id -> span
let lastMinute = null;
let lastKey = null;
let curTurn = null;

function resetFlow() {
  for (const timer of waiting.values()) clearTimeout(timer);
  waiting.clear();
  els.flow.replaceChildren();
  segEls.clear();
  lastMinute = null;
  lastKey = null;
  curTurn = null;
}

function addMarker(minute) {
  const m = document.createElement('div');
  m.className = 'marker';
  m.dataset.minute = String(minute);
  const when = document.createElement('span');
  when.className = 'when num';
  when.textContent = fmtClock(minute * 60);
  const who = document.createElement('span');
  who.className = 'mwho'; // split layout: the speaker's name shares this line
  const line = document.createElement('span');
  line.className = 'line';
  m.append(when, who, line);
  els.flow.append(m);
}

function addTurn(seg) {
  const turn = document.createElement('div');
  turn.className = 'turn';
  turn.dataset.channel = String(seg.channel);
  const who = document.createElement('div');
  who.className = 'who';
  who.textContent = speakerName(seg);
  const say = document.createElement('p');
  say.className = 'say';
  turn.append(who, say);
  const before = els.flow.lastElementChild;
  if (before && before.classList.contains('marker')) before.querySelector('.mwho').textContent = who.textContent;
  els.flow.append(turn);
  return say;
}

// A finished segment comes with a translation by the model that recognised it
// (at once, not always right). While the story machine says it translates
// (`translate` in its heartbeat), its better one follows about a second later:
// the display waits this long for it before it shows the first one.
const TRANSLATION_WAIT_MS = 3500;
const STAGE_FRESH_S = 15;

function stageTranslates() {
  const age = stageAge();
  return !!(store.stage && store.stage.translate === true && age !== null && age < STAGE_FRESH_S);
}

/** What the display shows of a segment: its translation where the display
 *  language is another than the one spoken, else the words as spoken.
 *  `wait`: ms after which to look again, while the better translation of a
 *  finished segment is still expected (the words then stand as spoken, in the
 *  colour of text in the making). */
function shown(seg, isPartial) {
  const want = store.state.config.display_language;
  const spoken = { text: (seg.text || '').trim(), lang: seg.language, wait: 0 };
  if (!want || seg.language === want || isPartial) return spoken;
  const translated = String(seg.translation?.[want] || '').trim();
  const best = seg.translation_by?.[want] === 'stage';
  const left = typeof seg.at === 'number' ? TRANSLATION_WAIT_MS - (performance.now() - seg.at) : 0;
  if (!best && left > 0 && stageTranslates()) return { ...spoken, wait: left };
  return translated ? { text: translated, lang: want, wait: 0 } : spoken;
}

const waiting = new Map(); // segment id -> timer that looks again when the wait is over

function putSegment(seg, isPartial) {
  let span = segEls.get(seg.id);
  const { text, lang, wait } = shown(seg, isPartial);
  clearTimeout(waiting.get(seg.id));
  waiting.delete(seg.id);
  if (wait > 0) {
    waiting.set(
      seg.id,
      setTimeout(() => {
        waiting.delete(seg.id);
        if (!segEls.has(seg.id)) return;
        putSegment(seg, false);
        afterChange();
      }, wait + 30),
    );
  }
  if (!span) {
    if (!text) return;
    const minute = typeof seg.minute === 'number' ? seg.minute : Math.floor((seg.start || 0) / 60);
    const key = `${seg.channel}|${speakerName(seg)}`;
    if (lastMinute === null || minute > lastMinute) {
      addMarker(minute);
      lastMinute = minute;
      curTurn = null;
    }
    if (!curTurn || key !== lastKey) {
      curTurn = addTurn(seg);
      lastKey = key;
    }
    span = document.createElement('span');
    span.className = 'seg';
    span.dataset.id = seg.id;
    curTurn.append(span, ' ');
    segEls.set(seg.id, span);
  }
  if (lang) span.lang = lang;
  span.classList.toggle('partial', isPartial || wait > 0);
  if (text && span.textContent !== text) span.textContent = text;
}

function removeSegment(id) {
  clearTimeout(waiting.get(id));
  waiting.delete(id);
  const span = segEls.get(id);
  if (!span) return;
  segEls.delete(id);
  const say = span.parentNode;
  if (span.nextSibling && span.nextSibling.nodeType === Node.TEXT_NODE) span.nextSibling.remove();
  span.remove();
  if (say && !say.querySelector('.seg')) {
    say.parentNode.remove();
    if (say === curTurn) {
      curTurn = null;
      lastKey = null;
    }
  }
}

/** Drop whole blocks that have scrolled out at the top once there are more
 *  than MAX_SEGMENTS segments in the DOM. */
function trim() {
  if (segEls.size <= MAX_SEGMENTS) return;
  const limit = scroller.top - lineHeight();
  const blocks = els.flow.children;
  let count = 0;
  let segs = segEls.size;
  while (count < blocks.length - 2) {
    const b = blocks[count];
    if (b.offsetTop + b.offsetHeight > limit) break;
    const inside = b.querySelectorAll('.seg').length;
    if (segs - inside < MAX_SEGMENTS && inside > 0) break;
    segs -= inside;
    count += 1;
  }
  if (!count) return;
  const removedHeight = blocks[count].offsetTop;
  for (let i = 0; i < count; i += 1) {
    const b = els.flow.firstElementChild;
    for (const s of b.querySelectorAll('.seg')) segEls.delete(s.dataset.id);
    b.remove();
  }
  scroller.shift(removedHeight);
}

function rebuild() {
  resetFlow();
  for (const seg of store.segments.slice(-MAX_SEGMENTS)) putSegment(seg, false);
  if (store.state.config.show_partials) {
    const open = [...store.partials.values()].sort((a, b) => a.start - b.start);
    for (const p of open) putSegment(p, true);
  }
  scroller.update(true);
  renderStatus();
}

function afterChange() {
  scroller.update(false);
  trim();
  renderNotice();
}

// ------------------------------------------------------------ minute tiles

const tiles = []; // index = minute
const overrides = new Map(); // minute -> url set by hand (window.setMinuteImage)
let currentMinute = -1;

const imagesOn = () => store.state.config.images !== false;

/** URL of the picture to show for minute n, or null (none yet, failed,
 *  hidden by the operator, or pictures switched off). */
function shownUrl(n) {
  if (overrides.has(n)) return overrides.get(n);
  if (!imagesOn()) return null;
  const im = store.images.get(n);
  return im && im.status === 'done' && im.url ? im.url : null;
}

/** Show `url` in a box, cross-fading from whatever is there (null: fade it
 *  out). The new picture is only faded in once it has loaded. */
function setBoxImage(box, url) {
  url = url || '';
  if ((box.dataset.url || '') === url) return;
  box.dataset.url = url;
  const old = [...box.querySelectorAll('img')];
  const drop = () => setTimeout(() => old.forEach((i) => i.remove()), 1000);
  if (!url) {
    old.forEach((i) => i.classList.remove('on'));
    drop();
    return;
  }
  const img = document.createElement('img');
  img.alt = '';
  img.decoding = 'async';
  img.addEventListener(
    'load',
    () => {
      if (box.dataset.url !== url) return img.remove(); // replaced while loading
      void img.offsetWidth; // start the transition from opacity 0
      img.classList.add('on');
      drop();
    },
    { once: true },
  );
  img.addEventListener(
    'error',
    () => {
      img.remove();
      if (box.dataset.url === url) box.dataset.url = '';
    },
    { once: true },
  );
  img.src = url;
  box.append(img);
}

function makeTile(n) {
  const tile = document.createElement('div');
  tile.className = 'tile';
  tile.dataset.minute = String(n);
  const box = document.createElement('div');
  box.className = 'box';
  const label = document.createElement('div');
  label.className = 'n num';
  label.textContent = String(n).padStart(2, '0');
  tile.append(box, label);
  els.track.append(tile);
  tiles[n] = tile;
  applyImage(n);
  return tile;
}

function applyImage(n) {
  const tile = tiles[n];
  if (!tile) return;
  const url = shownUrl(n);
  setBoxImage(tile.firstElementChild, url);
  tile.classList.toggle('has-image', !!url);
  const making = imagesOn() && !overrides.has(n) && store.images.get(n)?.status === 'rendering';
  tile.classList.toggle('rendering', making);
}

/** Tiles, large picture and contact sheet after anything about pictures changed. */
function renderImages() {
  for (let n = 0; n < tiles.length; n += 1) applyImage(n);
  renderPicture();
  renderSheet();
}

/** Hook for page scripts: set a picture by hand (null: undo). */
function setMinuteImage(n, url) {
  n = Number(n);
  if (!Number.isInteger(n) || n < 0) return;
  if (url) overrides.set(n, String(url));
  else overrides.delete(n);
  renderImages();
}
window.setMinuteImage = setMinuteImage;

// ---------------------------------------------- large picture (split layout)

function renderPicture() {
  let n = -1; // the newest minute that has a picture to show
  for (const k of [...store.images.keys(), ...overrides.keys()]) if (k > n && shownUrl(k)) n = k;
  const empty = n < 0;
  els.picture.classList.toggle('empty', empty);
  setBoxImage(els.frame, empty ? null : shownUrl(n));
  els.picN.textContent = empty ? L.picWaiting : `${L.minute} ${String(n).padStart(2, '0')}`;
  els.picT.textContent = empty ? '' : `${fmtClock(n * 60)}–${fmtClock((n + 1) * 60)}`;
  els.picCaption.textContent = empty ? '' : store.images.get(n)?.caption || '';
}

function renderTiles(force) {
  const st = store.state;
  const t = sessionTime();
  const hasSession = !!st.session;
  const cur = hasSession && st.running ? Math.floor(t / 60) : -1;
  let highest = cur;
  for (const n of store.minutes.keys()) if (n > highest) highest = n;
  const needed = Math.min(600, Math.max(SLOTS, highest + 1));

  if (tiles.length > needed) {
    for (let n = tiles.length - 1; n >= needed; n -= 1) tiles[n].remove();
    tiles.length = needed;
  }
  for (let n = tiles.length; n < needed; n += 1) makeTile(n);

  if (force || cur !== currentMinute) {
    for (let n = 0; n < tiles.length; n += 1) {
      const c = tiles[n].classList;
      const closed = store.minutes.has(n);
      c.toggle('closed', closed);
      c.toggle('current', n === cur);
      c.toggle('past', !closed && hasSession && n !== cur && n <= highest);
    }
    currentMinute = cur;
    // Slide so that the newest tile is the last one visible.
    const over = Math.max(0, highest - (SLOTS - 1));
    els.track.style.transform = over
      ? `translate3d(calc(${-over} * (var(--tile-w) + var(--tile-gap))), 0, 0)`
      : '';
  }
  if (cur >= 0 && tiles[cur]) tiles[cur].style.setProperty('--progress', ((t % 60) / 60).toFixed(3));
}

// ------------------------------------------------------- story (summary)

// rem; the text of the summary steps down until it fits (the smallest step is the size of the captions)
const STORY_SIZES = [2, 1.875, 1.75, 1.625, 1.5, 1.4375, 1.375, 1.3125, 1.25, 1.1875, 1.125];
let storyKey = null;
let sheetKey = '';

const MODES = ['story', 'standby', 'synthesis'];
// ?mode=synthesis shows that mode whatever the operator has switched to: the preview tab of the operator page
const forcedMode = MODES.includes(params.get('mode')) ? params.get('mode') : null;

function mode() {
  const m = forcedMode || store.state.config.audience_mode;
  return MODES.includes(m) ? m : 'live';
}

/** The versions of the summary that have a text, in the order they are shown
 *  (German, English, then anything else). One version per language. */
function summaryVersions() {
  const sum = store.summary;
  if (!sum) return [];
  const rank = (v) => ({ de: 0, en: 1 })[v.language] ?? 2;
  const list = sum.versions && typeof sum.versions === 'object' ? Object.values(sum.versions) : [];
  const out = list.filter((v) => v && typeof v.text === 'string' && v.text.trim()).sort((x, y) => rank(x) - rank(y));
  // a summary without `versions` (older backend): the one at the top level
  if (!out.length && typeof sum.text === 'string' && sum.text.trim()) out.push({ language: sum.language, title: sum.title, text: sum.text });
  return out;
}

/** Title and text of one version (null: the summary is not there yet). With
 *  several versions each one is headed by the name of its language. */
function versionNode(v, title, labelled) {
  const box = document.createElement('article');
  box.className = 'version';
  const lang = v && v.language && v.language !== 'und' ? String(v.language) : '';
  if (lang) box.lang = lang; // hyphenation follows the language of the text
  if (labelled) {
    const label = document.createElement('div');
    label.className = 'version-lang';
    label.textContent = L.languages[lang] || lang.toUpperCase() || NBSP;
    box.append(label);
  }
  const h = document.createElement('h1');
  h.className = 'story-title';
  h.textContent = title;
  const body = document.createElement('div');
  body.className = 'story-body';
  const paras = (v ? v.text : '')
    .split(/\n\s*\n/)
    .map((t) => t.trim())
    .filter(Boolean)
    .map((t) => {
      const p = document.createElement('p');
      p.textContent = t;
      return p;
    });
  if (!paras.length) {
    const p = document.createElement('p');
    p.className = 'pending';
    p.textContent = L.summaryPending;
    paras.push(p);
  }
  body.append(...paras);
  box.append(h, body);
  return box;
}

/** The largest type at which every version fits its column without scrolling. */
function fitStoryText() {
  const box = els.storyVersions;
  const bodies = [...box.querySelectorAll('.story-body')];
  const over = (body) => body.scrollHeight > body.clientHeight + 1;
  for (const body of bodies) {
    body.style.maxHeight = '';
    for (const p of body.children) p.hidden = false;
  }
  for (const size of STORY_SIZES) {
    box.style.fontSize = `${size}rem`;
    if (!bodies.some(over)) return;
  }
  for (const body of bodies) {
    // Still too long: end at a paragraph rather than in the middle of a line ...
    const paras = [...body.children];
    for (let i = paras.length - 1; i > 0 && over(body); i -= 1) paras[i].hidden = true;
    if (!over(body)) continue;
    // ... and a single paragraph that is too long at a whole line.
    const lh = parseFloat(getComputedStyle(body).lineHeight);
    if (lh > 0) body.style.maxHeight = `${Math.max(1, Math.floor((body.clientHeight + 1) / lh)) * lh}px`;
  }
}

function renderStory() {
  if (mode() !== 'story') return;
  const st = store.state;
  const versions = summaryVersions();
  const multi = versions.length > 1;
  const sessionTitle = st.session?.title || '';
  const titleOf = (v) => (v && v.title) || sessionTitle || L.title;
  // length of the talk, once it is over (a page loaded later has no session clock)
  const span = st.session && !st.running ? (Date.parse(st.session.stopped_wall) - Date.parse(st.session.started_wall)) / 60000 : NaN;
  const length = isFinite(span) ? `${Math.max(1, Math.round(span))} min` : '';
  // One version: its title stands for the talk, and the session's title moves
  // up into the kicker. Several: every version has its own title below it.
  const replaced = multi || titleOf(versions[0]) !== sessionTitle;
  els.storyKicker.textContent = [L.summary, replaced ? sessionTitle : '', length].filter(Boolean).join(' · ');
  const shown = versions.length ? versions : [null];
  const key = JSON.stringify(shown.map((v) => [v && v.language, titleOf(v), v && v.text]));
  if (key !== storyKey) {
    storyKey = key;
    els.storyVersions.replaceChildren(...shown.map((v) => versionNode(v, titleOf(v), multi)));
  }
  // Side by side the versions take the width; the contact sheet gets a narrower column.
  els.story.classList.toggle('multi', multi);
  renderSheet();
  fitStory();
}

/** Lay the story out: the contact sheet first (beside several versions its
 *  width is one of the steps), then the text in the room that is left. */
function fitStory() {
  fitSheet();
  fitStoryText();
}

/** Contact sheet: every minute of the talk in time order, with its picture
 *  (or the neutral tile) and the caption the summary gives it. */
function renderSheet() {
  if (mode() !== 'story') return;
  let last = -1;
  for (const n of store.minutes.keys()) if (n > last) last = n;
  for (const im of store.images.values()) if (im.url && im.n > last) last = im.n;
  // captions: the highlights at the top level of the summary (those of its first version)
  const captions = new Map((store.summary?.highlights || []).map((h) => [h.minute, h.caption || '']));
  const lang = store.summary?.language && store.summary.language !== 'und' ? String(store.summary.language) : '';
  const key = `${last}|${lang}|${[...captions].join('|')}`;
  if (key !== sheetKey) {
    sheetKey = key;
    const shots = [];
    for (let n = 0; n <= last; n += 1) {
      const shot = document.createElement('div');
      shot.className = 'shot';
      shot.dataset.minute = String(n);
      const box = document.createElement('div');
      box.className = 'box';
      const cap = document.createElement('div');
      cap.className = 'cap';
      const num = document.createElement('span');
      num.className = 'n num';
      num.textContent = String(n).padStart(2, '0');
      const c = document.createElement('span');
      c.className = 'c';
      c.textContent = captions.get(n) || '';
      if (lang) c.lang = lang; // hyphenated by the rules of their language
      cap.append(num, c);
      shot.append(box, cap);
      shots.push(shot);
    }
    els.sheet.replaceChildren(...shots);
    fitStory();
    stepHighlight();
  }
  for (const shot of els.sheet.children) setBoxImage(shot.firstElementChild, shownUrl(Number(shot.dataset.minute)));
}

// rem; beside several versions of the summary the sheet has a column of its
// own, which gives up width in steps (down to the picture size a fourth
// column would give) before the captions are cut or a column is added
const SHEET_WIDTHS = [33, 31.5, 30, 28.5, 27, 25.5];

/** As few columns (= as large pictures) as fit the height. Before another
 *  column is added, the sheet narrows where it can, and then the captions go
 *  from two lines to one. */
function fitSheet() {
  const sheet = els.sheet;
  const count = sheet.children.length;
  const widths = els.story.classList.contains('multi') ? SHEET_WIDTHS : [0];
  for (let cols = count <= 4 ? 2 : 3; cols <= 10; cols += 1) {
    for (const lines of [2, 1]) {
      for (const width of widths) {
        if (width) els.story.style.setProperty('--sheet-w', `${width}rem`);
        else els.story.style.removeProperty('--sheet-w');
        sheet.style.setProperty('--cols', String(cols));
        sheet.style.setProperty('--cap-lines', String(lines));
        sheet.classList.toggle('one-line', lines === 1);
        if (sheet.scrollHeight <= sheet.clientHeight + 1) return;
      }
    }
  }
}

// ---- narration: played here (this is the browser whose sound reaches the
// room), started and stopped by the operator through `summary_play`.

let narrating = false;

function setHighlight(index) {
  [...els.sheet.children].forEach((shot, i) => shot.classList.toggle('on', i === index));
}

function stepHighlight() {
  const a = els.narration;
  if (!narrating || !isFinite(a.duration) || a.duration <= 0) return setHighlight(-1);
  // There is no alignment between the narration and the minutes yet (the
  // story stage would have to deliver timestamps), so the highlight simply
  // walks through the pictures in proportion to the playback time.
  const count = els.sheet.children.length;
  setHighlight(Math.min(count - 1, Math.floor((a.currentTime / a.duration) * count)));
}

/** Show or hide the "click to enable sound" line; it shares the column with the text. */
function setSoundNotice(shown) {
  if (els.storySound.hidden === !shown) return;
  els.storySound.hidden = !shown;
  els.synSound.hidden = !shown;
  if (mode() === 'story') fitStoryText();
  if (mode() === 'synthesis') fitSynthesis();
}

function startPlayback() {
  const done = els.narration.play();
  if (!done || !done.then) return;
  done.then(
    () => setSoundNotice(false),
    () => {
      // The browser refuses sound that no click has allowed (autoplay policy).
      if (narrating) setSoundNotice(true);
    },
  );
}

/** Play the narration the operator asked for: the one named by the
 *  `summary_play` event (a language in the selected voice), else the newest. */
function playNarration(wanted) {
  const url = (typeof wanted === 'string' && wanted) || store.summary?.audio_url;
  if (!url) return;
  const a = els.narration;
  if (a.dataset.url !== url) {
    a.dataset.url = url;
    a.src = url;
  }
  try {
    a.currentTime = 0;
  } catch {
    /* not loaded yet: it starts at 0 anyway */
  }
  narrating = true;
  startPlayback();
  stepHighlight();
}

function stopNarration() {
  if (!narrating && els.narration.paused) return;
  narrating = false;
  reading = null;
  els.narration.pause();
  setSoundNotice(false);
  setHighlight(-1);
  stepReading();
}

els.storySoundText.textContent = L.sound;
els.synSoundText.textContent = L.sound;
els.narration.addEventListener('timeupdate', stepHighlight);
els.narration.addEventListener('timeupdate', stepReading);
els.narration.addEventListener('loadedmetadata', stepHighlight);
els.narration.addEventListener('ended', () => {
  narrating = false;
  reading = null;
  setHighlight(-1);
  stepReading();
});
addEventListener('click', () => {
  if (narrating && els.narration.paused) startPlayback();
});

// ------------------------------------------------------------- synthesis
// One slide across the talks of the event (store.synthesis): a question as
// headline, a column per talk with its picture and three bullets, and
// underneath what the talks have to do with each other. It is the AI's own
// take, and says so. Lines the operator has hidden are not shown.

const SLIDE = {
  de: { kicker: 'KI-Synthese · nur aus den Vorträgen erzeugt', label: 'Synthese', given: 'aus den Vorträgen', so: 'Schluss der KI', pending: 'Die Synthese wird vorbereitet.', and: 'und' },
  en: { kicker: 'AI synthesis · made from the talks only', label: 'Synthesis', given: 'from the talks', so: 'the AI\'s conclusion', pending: 'The synthesis is being prepared.', and: 'and' },
};
const SLIDE_SIZES = [2.125, 2, 1.875, 1.75, 1.625, 1.5, 1.4375, 1.375, 1.3125, 1.25, 1.1875, 1.125];
let slideKey = '';
let reading = null; // while the slide is read out: where each part starts, [{ part, t }]

/** The version the display shows: the language the operator chose, else the one it was written in. */
function slideVersion() {
  const syn = store.synthesis;
  const versions = syn?.versions || {};
  const wanted = store.state.config.synthesis_language;
  const language = versions[wanted] ? wanted : versions[syn?.language] ? syn.language : Object.keys(versions)[0];
  return language ? { language, slide: versions[language] } : null;
}

function bullets(lines, hidden) {
  const ul = document.createElement('ul');
  for (const line of lines) {
    if (hidden.has(line.id)) continue;
    const li = document.createElement('li');
    li.textContent = line.text;
    ul.append(li);
  }
  return ul;
}

function renderSynthesis() {
  if (mode() !== 'synthesis') return;
  const syn = store.synthesis;
  const version = slideVersion();
  const words = SLIDE[version?.language] || SLIDE[store.state.config.synthesis_language] || SLIDE.de;
  const hidden = new Set(syn?.hidden || []);
  const key = JSON.stringify([syn?.id, syn?.updated_wall, version?.language, syn?.talks?.map((t) => t.image_url), imagesOn()]);
  els.synKicker.textContent = words.kicker;
  if (key === slideKey) return;
  slideKey = key;
  els.synthesis.lang = version?.language || store.state.config.synthesis_language || 'de'; // words break by its rules
  if (!version) {
    // asked for but not there yet (or never asked for): say so, show nothing half-made
    els.synHeadline.textContent = words.pending;
    els.synHeadline.classList.add('pending');
    els.synTalks.replaceChildren();
    els.synPoints.replaceChildren();
    return fitSynthesis();
  }
  const { slide } = version;
  els.synHeadline.classList.remove('pending');
  const about = new Map((syn.talks || []).map((t) => [t.letter, t]));
  // no question passed the check, or the operator took it off: the titles of the talks stand in
  const titles = slide.talks.map((t) => about.get(t.talk)?.title).filter(Boolean);
  const standIn = titles.length > 1 ? `${titles.slice(0, -1).join(', ')} ${words.and} ${titles.at(-1)}` : titles[0] || '';
  els.synHeadline.textContent = (!hidden.has('H') && slide.headline) || standIn;
  els.synTalks.replaceChildren(
    ...slide.talks
      .filter((t) => t.bullets.some((b) => !hidden.has(b.id)))
      .map((t) => {
        const talk = about.get(t.talk) || {};
        const el = document.createElement('article');
        el.className = 'syn-talk syn-part';
        el.dataset.part = `talk:${t.talk}`;
        const box = document.createElement('div');
        box.className = 'box';
        const url = imagesOn() ? talk.image_url : null;
        if (url) box.style.backgroundImage = `url("${url}")`;
        else el.classList.add('plain');
        const text = document.createElement('div');
        const name = document.createElement('h2');
        name.className = 'syn-name';
        name.textContent = talk.title || `Talk ${t.talk}`;
        const by = document.createElement('p');
        by.className = 'syn-by';
        by.textContent = (talk.speakers || []).join(` ${words.and} `);
        text.append(name, by, bullets(t.bullets, hidden));
        el.append(box, text);
        return el;
      }),
  );
  // the first three points the operator has not hidden; the ones behind them are a reserve that moves up.
  // A point is two things: what the talks said (small), and what the AI concludes from it (after the arrow)
  const points = slide.synthesis.filter((p) => !hidden.has(p.id)).slice(0, 3);
  if (points.length) {
    const label = document.createElement('div');
    label.className = 'syn-label';
    label.textContent = words.label;
    if (points.some((p) => p.grounds)) {
      const legend = document.createElement('span');
      legend.className = 'syn-legend';
      legend.append(words.given, document.createElement('br'), `→ ${words.so}`);
      label.append(legend);
    }
    const ul = document.createElement('ul');
    for (const p of points) {
      const li = document.createElement('li');
      if (p.grounds) {
        const given = document.createElement('span');
        given.className = 'syn-given';
        given.textContent = p.grounds;
        li.append(given);
      }
      const so = document.createElement('strong');
      so.className = 'syn-so';
      so.textContent = p.text;
      li.append(so);
      ul.append(li);
    }
    els.synPoints.replaceChildren(label, ul);
  } else els.synPoints.replaceChildren();
  fitSynthesis();
  stepReading();
}

/** Step the type size down until the whole slide fits its sheet. The talks sit
 *  in the row that takes what the others leave, so it is their row that
 *  overflows first, inside the sheet: both are measured. */
function fitSynthesis() {
  const box = els.synthesis;
  const fits = (el) => el.scrollHeight <= el.clientHeight + 1;
  for (const size of SLIDE_SIZES) {
    box.style.fontSize = `${size}rem`;
    if (fits(box) && fits(els.synTalks)) break;
  }
}

/** While the slide is read out, the part being read stands out: the story
 *  service delivers the second at which each part starts. */
function stepReading() {
  const marks = narrating && mode() === 'synthesis' ? reading : null;
  els.synthesis.classList.toggle('reading', !!marks && marks.length > 0);
  let current = null;
  if (marks) for (const m of marks) if (els.narration.currentTime + 0.15 >= m.t) current = m.part;
  els.synHeadline.classList.toggle('on', current === 'headline');
  for (const part of els.synthesis.querySelectorAll('.syn-part')) part.classList.toggle('on', part.dataset.part === current);
}

function playSynthesis(ev) {
  if (mode() !== 'synthesis' || typeof ev.audio_url !== 'string') return;
  reading = Array.isArray(ev.marks) ? ev.marks.filter((m) => m && typeof m.part === 'string' && typeof m.t === 'number') : [];
  playNarration(ev.audio_url);
  stepReading();
}

// --------------------------------------------------------------- standby

function renderStandby() {
  if (mode() !== 'standby') return;
  const st = store.state;
  // The talk that is running, else the title the operator has typed for the
  // next one; never the talk that is already over.
  // The operator's standby title first (it starts as the name of the event); without one, the talk.
  const title = st.config.standby_title || (st.running && st.session?.title) || st.config.next_title || params.get('event') || '';
  els.standbyTitle.textContent = title || L.eventName;
  els.standbyTitle.classList.toggle('placeholder', !title);
}

// ------------------------------------------------- mode and layout switch

function applyDisplay() {
  const m = mode();
  const layout = imagesOn() && store.state.config.layout === 'split' ? 'split' : 'strip';
  const stage = els.stage;
  const changed = stage.dataset.mode !== m || stage.dataset.layout !== layout;
  if (stage.dataset.mode !== m && (stage.dataset.mode === 'story' || stage.dataset.mode === 'synthesis')) stopNarration();
  if (stage.dataset.mode !== m) slideKey = '';
  stage.dataset.mode = m;
  stage.dataset.layout = layout;
  if (changed && m === 'live') fitViewport(); // the line length changed: lay the text out again
  renderImages();
  renderStory();
  renderSynthesis();
  renderStandby();
}

// --------------------------------------------------------- status, clock

function applyTheme() {
  const theme = themeOverride() || (store.state.config.theme === 'dark' ? 'dark' : 'light');
  if (root.dataset.theme !== theme) root.dataset.theme = theme;
}

function phase() {
  if (store.conn !== 'open') return store.conn === 'reconnecting' ? 'reconnecting' : 'connecting';
  const st = store.state;
  if (st.running) return 'live';
  if (!st.ready) return 'preparing';
  if (st.session) return 'ended';
  return 'standby';
}

function renderNotice() {
  const empty = segEls.size === 0;
  const p = phase();
  const text = {
    connecting: L.nConnecting,
    reconnecting: L.nConnecting,
    preparing: L.nPreparing,
    standby: L.nStandby,
    live: L.nListening,
    ended: L.nEnded,
  }[p];
  els.notice.hidden = !empty;
  if (empty && els.noticeText.textContent !== text) els.noticeText.textContent = text;
}

function renderStatus() {
  const p = phase();
  els.statusText.textContent = L[p];
  els.status.classList.toggle('live', p === 'live');
  const title = store.state.session?.title;
  els.title.textContent = title || L.title;
  document.title = title ? `${title} – ${L.title}` : L.title;
  renderNotice();
  renderClock();
  renderTiles(true);
  applyDisplay();
}

let shownClock = '';
function renderClock() {
  const has = !!store.state.session;
  const text = fmtClock(has ? sessionTime() : 0);
  if (text !== shownClock) {
    els.clock.textContent = text;
    shownClock = text;
  }
}

// ---------------------------------------------------------------- events

on('hello', () => {
  applyTheme();
  rebuild();
  setTimeout(() => root.classList.remove('booting'), 300);
});

on('partial', (p) => {
  if (!store.state.config.show_partials) return;
  putSegment(p, true);
  afterChange();
});

on('final', (seg) => {
  putSegment(seg, false);
  afterChange();
});

on('translation', (seg) => {
  if (!segEls.has(seg.id)) return; // scrolled out and trimmed, or of another session
  putSegment(seg, false);
  afterChange();
});

on('segment_dropped', (ev) => {
  removeSegment(ev.id);
  afterChange();
});

on('minute', () => {
  renderTiles(true);
  renderImages();
});
on('image', renderImages);
on('summary', renderStory);
on('summary_play', (ev) => {
  if (mode() === 'synthesis') return; // the slide is on: a talk's summary is not read over it
  reading = null;
  if (ev.action === 'play') playNarration(ev.audio_url);
  else stopNarration();
});
on(['hello', 'synthesis', 'image', 'summary'], renderSynthesis);
on('synthesis_play', (ev) => {
  if (ev.action === 'play') playSynthesis(ev);
  else if (mode() === 'synthesis') stopNarration();
});

on('session', (ev) => {
  if (ev.event === 'started') {
    overrides.clear(); // pictures belong to the old session
    stopNarration();
    rebuild();
  } else if (ev.event === 'stopped') {
    // Anything still open will not get a final any more.
    for (const [id, span] of [...segEls]) if (span.classList.contains('partial')) removeSegment(id);
    scroller.update(false);
  }
  renderStatus();
});

let partialsShown = true;
let languageShown = '';
function applyBlank() {
  const cover = document.getElementById('blank');
  if (!cover) return;
  const colour = store.state.config.blank || '';
  cover.hidden = !colour;
  cover.dataset.colour = colour;
}

function followConfig() {
  applyBlank();
  applyTheme();
  applyDisplay();
  const show = !!store.state.config.show_partials;
  const language = store.state.config.display_language || '';
  if (show !== partialsShown || language !== languageShown) {
    partialsShown = show;
    languageShown = language; // the text of every segment changes: lay the transcript out again
    rebuild();
  }
}
on('config', followConfig);
on('hello', applyBlank);
on('hello', () => {
  partialsShown = !!store.state.config.show_partials;
  languageShown = store.state.config.display_language || '';
});
let stateKey = '';
const sessionKey = () => `${store.state.session?.id}|${store.state.running}`;
on(['hello', 'session'], () => {
  stateKey = sessionKey();
});
on('state', () => {
  followConfig();
  if (sessionKey() !== stateKey) {
    stateKey = sessionKey();
    rebuild(); // session started or stopped without a `session` event
  }
  renderStatus();
});
on('conn', renderStatus);

// Clock and current-minute progress, a few times per second.
setInterval(() => {
  renderClock();
  renderTiles(false);
}, 200);

// Layout: whole lines only; re-measure when the window or the font changes.
function refit() {
  fitViewport();
  if (mode() === 'story') fitStory();
  if (mode() === 'synthesis') fitSynthesis();
}
addEventListener('resize', refit);
if (document.fonts && document.fonts.ready) document.fonts.ready.then(refit);
if (document.fonts && document.fonts.load) document.fonts.load('450 48px Inter').then(refit, () => {});
if ('ResizeObserver' in window) {
  // While the first state is drawn (and the font may still arrive) snap.
  new ResizeObserver(() => scroller.update(root.classList.contains('booting'))).observe(els.flow);
}

// F toggles fullscreen. Nothing else is interactive.
addEventListener('keydown', (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === 'f' || e.key === 'F') {
    e.preventDefault();
    if (document.fullscreenElement) document.exitFullscreen();
    else root.requestFullscreen?.().catch(() => {});
  }
});

// Hide the pointer when it rests.
let cursorTimer = 0;
function restCursor() {
  root.classList.remove('idle-cursor');
  clearTimeout(cursorTimer);
  cursorTimer = setTimeout(() => root.classList.add('idle-cursor'), 2500);
}
addEventListener('mousemove', restCursor);
restCursor();

fitViewport();
renderStatus();
connect();
