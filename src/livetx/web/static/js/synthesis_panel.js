// Operator view, panel "Synthesis": the slide across the talks of the event
// (store.synthesis, see docs/INTERFACE.md, "Synthesis").
//
// The slide is the AI's own take beside those of the people on stage, so the
// operator cannot rewrite it. What they can do here: see what every line
// rests on (the claims of the talks, with the quotes from the transcript),
// take a line off the slide, have the whole slide made again, preview it, and
// in one row at the top what reaches the audience: show the slide, choose its
// language, have it read out; beside it the voice it is read in.

import { store, on, post, handle } from './core.js';

const $ = (id) => document.getElementById(id);
const LANGS = { de: 'German', en: 'English' };
// A reading takes about 40 seconds (measured: 38 to 44 s); two are asked for at once, a talk's
// narrations may be ahead of them, and one is read again when a line is hidden meanwhile.
const READING_MAX_S = 300;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/** `toast(message)` and `setConfig(patch)` are the operator page's own. */
export function initSynthesisPanel({ toast, setConfig }) {
  let againArmed = 0; // "Make again" asks for a second click within a few seconds
  const asked = new Map(); // "language|voice" -> timer: a reading was asked for and has not arrived yet
  let askedOf = null; // id of the slide those readings are of
  let open = new Set(); // lines whose sources are unfolded

  const act = async (what, fn) => {
    try {
      return await fn();
    } catch (err) {
      toast(`${what} failed: ${err.message}`);
      return null;
    }
  };

  const language = () => {
    const syn = store.synthesis;
    const versions = syn?.versions || {};
    const wanted = store.state.config.synthesis_language;
    return versions[wanted] ? wanted : versions[syn?.language] ? syn.language : Object.keys(versions)[0] || wanted || 'de';
  };
  const narrationIn = (lang, voice = store.state.config.voice) =>
    voice ? (store.synthesis?.narrations || []).find((n) => n.language === lang && n.voice === voice) : null;
  const narration = () => narrationIn(language());
  const keyOf = (lang, voice) => `${lang}|${voice}`;
  const settle = (key) => {
    clearTimeout(asked.get(key));
    asked.delete(key);
  };

  function sources(line, syn) {
    const box = el('div', 'syn-sources');
    for (const id of line.sources || []) {
      const claim = syn.claims?.[id];
      if (!claim) continue;
      const item = el('div', 'syn-source');
      item.append(el('span', 'syn-id', `${id}${claim.time ? ` · ${claim.time}` : ''}`), el('span', 'syn-claim', claim.statement));
      item.append(el('q', 'syn-quote', claim.quote));
      box.append(item);
    }
    if (!box.children.length) box.append(el('div', 'syn-source', 'No source came with this line.'));
    return box;
  }

  function row(line, syn, hidden, reserve = false) {
    const off = hidden.has(line.id);
    const wrap = el('div', `syn-row${off ? ' off' : ''}${reserve ? ' reserve' : ''}`);
    const head = el('div', 'syn-head');
    const text = el('button', 'syn-text', line.text);
    if (line.grounds) {
      // a point of the synthesis: what the talks said, and what the AI concludes from it
      text.replaceChildren(el('span', 'syn-grounds', line.grounds), el('span', 'syn-so', `→ ${line.text}`));
      if (reserve) text.append(el('span', 'syn-reserve', 'reserve: on the slide when a point above it is hidden'));
    }
    text.type = 'button';
    text.title = 'What this line rests on: the claims of the talk and their quotes';
    text.setAttribute('aria-expanded', String(open.has(line.id)));
    text.addEventListener('click', () => {
      if (open.has(line.id)) open.delete(line.id);
      else open.add(line.id);
      render();
    });
    const toggle = el('button', 'link-btn', off ? 'show' : 'hide');
    toggle.type = 'button';
    toggle.title = off ? 'Put this line back on the slide' : 'Take this line off the slide (the text itself cannot be changed)';
    toggle.addEventListener('click', async () => {
      const now = await act('Change', () => post('/api/synthesis/line', { id: syn.id, line: line.id, hidden: !off }));
      if (!now) return;
      // the readings said the line and are gone with it: have the slide read as it is now
      handle({ type: 'synthesis', synthesis: now });
      prepare();
    });
    head.append(text, toggle);
    wrap.append(head);
    if (open.has(line.id)) wrap.append(sources(line, syn));
    return wrap;
  }

  function renderLines(syn) {
    const box = $('synLines');
    const slide = syn?.versions?.[language()];
    if (!slide) return box.replaceChildren();
    const hidden = new Set(syn.hidden || []);
    const about = new Map((syn.talks || []).map((t) => [t.letter, t]));
    const nodes = [];
    if (slide.headline) nodes.push(row({ id: 'H', text: slide.headline, sources: slide.synthesis.flatMap((p) => p.sources) }, syn, hidden));
    for (const t of slide.talks) {
      const talk = about.get(t.talk) || {};
      nodes.push(el('div', 'syn-group', [talk.title || `Talk ${t.talk}`, (talk.speakers || []).join(', ')].filter(Boolean).join(' · ')));
      for (const b of t.bullets) nodes.push(row(b, syn, hidden));
    }
    if (slide.synthesis.length) {
      nodes.push(el('div', 'syn-group accent', language() === 'de' ? 'Synthese' : 'Synthesis'));
      // the screen shows the first three that are not hidden; the ones behind them are the reserve
      let onScreen = 0;
      for (const p of slide.synthesis) {
        const visible = !hidden.has(p.id);
        nodes.push(row(p, syn, hidden, visible && onScreen >= 3));
        if (visible) onScreen += 1;
      }
    }
    // what a check turned down: lines of the slide, and candidates for the synthesis ("L-n"), of which there are many
    const turnedDown = (list, summary) => {
      if (!list.length) return;
      const note = el('details', 'syn-rejected');
      note.append(el('summary', '', summary));
      for (const r of list) {
        const item = el('div', 'syn-source');
        item.append(el('span', 'syn-id', `${r.id} · ${r.kept ? 'rewritten' : 'dropped'}`), el('span', 'syn-claim', r.text));
        // the reason is either the words of the line that no claim covers, or a sentence saying what else was wrong
        const sentence = /^the (line|check|translation|comparison|conclusion) /i.test(r.reason || '');
        item.append(el('span', 'syn-quote', sentence ? r.reason : `not covered: ${r.reason || '(no reason given)'}`));
        note.append(item);
      }
      nodes.push(note);
    };
    const all = syn.rejected || [];
    const rejected = all.filter((r) => !/^L-/.test(r.id));
    const kept = rejected.filter((r) => r.kept).length;
    turnedDown(rejected, `The check did not accept ${rejected.length} line${rejected.length === 1 ? '' : 's'} at first: ${kept} rewritten, ${rejected.length - kept} dropped`);
    const candidates = all.filter((r) => /^L-/.test(r.id) && !r.kept);
    turnedDown(candidates, `${candidates.length} candidate${candidates.length === 1 ? '' : 's'} for the synthesis did not pass (not covered by the talks, or the conclusion did not follow)`);
    box.replaceChildren(...nodes);
  }

  function render() {
    const syn = store.synthesis;
    const cfg = store.state.config;
    const status = syn?.status || 'none';
    const seconds = syn?.timings?.total_s;
    $('synState').textContent = { none: '–', requested: 'asked for', rendering: 'being made', failed: 'failed',
      ready: seconds ? `ready · made in ${Math.round(seconds)} s` : 'ready' }[status] || status;
    const empty = syn?.status === 'ready' && !(syn.versions?.[language()]?.synthesis || []).length;
    $('synNote').textContent = {
      none: 'It is made by itself when the last talk of the programme has stopped.',
      requested: 'Waiting for the story machine to take it on.',
      rendering: syn?.step ? `The story machine is ${syn.step}.` : 'The story machine is working on it.',
      failed: `It could not be made: ${syn?.detail || 'no reason given'}`,
      ready: empty ? 'No point for the synthesis passed the checks: the slide has the talks only.' : '',
    }[status] || '';
    $('synNote').hidden = !$('synNote').textContent;
    $('synNote').classList.toggle('alarm', status === 'failed');
    renderLines(status === 'ready' ? syn : null);

    const ready = status === 'ready';
    for (const b of $('choiceSynLang').children) {
      b.setAttribute('aria-pressed', String(b.dataset.value === (ready ? language() : cfg.synthesis_language)));
      b.disabled = ready && !syn.versions[b.dataset.value];
    }
    $('btnSynPreview').disabled = !ready;
    const again = $('btnSynAgain');
    again.firstElementChild.textContent = againArmed ? 'Really? Replaces this slide' : status === 'none' ? 'Make now' : 'Make again';
    again.disabled = status === 'requested' || status === 'rendering';

    const shown = cfg.audience_mode === 'synthesis';
    const show = $('btnSynShow');
    show.setAttribute('aria-pressed', String(shown));
    $('synShowText').textContent = shown ? 'Showing' : 'Show';
    show.title = shown ? 'The slide is on the audience display: a click takes it off again (standby)'
      : ready ? 'Show the slide on the audience display' : 'Switch the audience display to the slide (it is not ready yet)';

    const voice = store.voices.find((v) => v.id === cfg.voice);
    const label = $('synVoice');
    label.textContent = cfg.voice ? `Voice: ${voice?.name || cfg.voice}` : 'no voice selected';
    label.classList.toggle('none', !cfg.voice);
    label.title = cfg.voice ? 'The voice the slide is read in: click for the Voices panel, to pick another'
      : 'Click for the Voices panel, to pick a voice';

    const play = $('btnSynPlay');
    const have = narration();
    const waiting = !have && asked.has(keyOf(language(), cfg.voice));
    const name = LANGS[language()];
    play.disabled = !ready || !cfg.voice || waiting;
    play.classList.toggle('busy', waiting);
    $('synPlayText').textContent = waiting ? 'wait…' : have || !ready || !cfg.voice ? 'Play' : 'Read';
    play.title = !ready ? 'There is no slide to read yet' : !cfg.voice ? 'No voice is selected: pick one in the Voices panel'
      : have ? `Read the slide out on the audience display: ${name}, in ${have.voice_name || 'the selected voice'}`
        : waiting ? `The story machine is reading the slide in ${name} (about 40 seconds)`
          : `No ${name} reading in this voice yet: a click has it made (about 40 seconds)`;
    $('btnSynStop').disabled = !ready;
  }

  $('choiceSynLang').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (b && !b.disabled) setConfig({ synthesis_language: b.dataset.value });
  });
  $('btnSynShow').addEventListener('click', () => {
    setConfig({ audience_mode: store.state.config.audience_mode === 'synthesis' ? 'standby' : 'synthesis' });
  });
  $('synVoice').addEventListener('click', () => $('voices').closest('.panel').scrollIntoView({ block: 'nearest', behavior: 'smooth' }));
  $('btnSynPreview').addEventListener('click', () => window.open('/?mode=synthesis', 'synthesis-preview'));
  $('btnSynAgain').addEventListener('click', async () => {
    if (store.synthesis && !againArmed) {
      againArmed = setTimeout(() => {
        againArmed = 0;
        render();
      }, 4000);
      return render();
    }
    clearTimeout(againArmed);
    againArmed = 0;
    open = new Set();
    await act('The request', () => post('/api/synthesis/request', {}));
    render();
  });

  /** Ask the story machine for a reading of the slide in the selected voice. True when it took the request. */
  async function ask(lang) {
    const key = keyOf(lang, store.state.config.voice);
    if (asked.has(key)) return true;
    asked.set(key, setTimeout(() => {
      asked.delete(key);
      toast(`The ${LANGS[lang]} reading of the slide has not arrived within ${READING_MAX_S} s.`);
      render();
    }, READING_MAX_S * 1000));
    render();
    const taken = await act('The reading', () => post('/api/synthesis/narrate', { language: lang }));
    if (!taken) settle(key);
    render();
    return !!taken;
  }

  /** A voice was picked, or a line hidden or shown: have the slide read as it now is, in the selected
   *  voice, so that Play plays at once; the language on the display first. Not during a talk, when the
   *  story machine is busy with the pictures. */
  async function prepare() {
    const syn = store.synthesis;
    if (syn?.status !== 'ready' || !store.state.config.voice || store.state.running) return;
    const first = language();
    for (const lang of [first, ...Object.keys(syn.versions).filter((l) => l !== first)]) {
      if (!narrationIn(lang) && !(await ask(lang))) return; // one refusal says it: no second message
    }
  }

  async function play() {
    if (!store.synthesis || store.synthesis.status !== 'ready') return toast('There is no slide yet.');
    if (!store.state.config.voice) return toast('No voice is selected: pick one in the Voices panel first.');
    if (narration()) {
      if (store.state.config.audience_mode !== 'synthesis') await setConfig({ audience_mode: 'synthesis' });
      return act('Play', () => post('/api/synthesis/play', { action: 'play', language: language() }));
    }
    if (asked.has(keyOf(language(), store.state.config.voice))) return toast(`The ${LANGS[language()]} reading is being prepared.`);
    return ask(language());
  }
  $('btnSynPlay').addEventListener('click', play);
  $('btnSynStop').addEventListener('click', () => act('Stop', () => post('/api/synthesis/play', { action: 'stop' })));

  on(['hello', 'synthesis', 'config', 'voices'], () => {
    const id = store.synthesis?.id || null;
    for (const key of [...asked.keys()]) {
      const [lang, voice] = key.split('|');
      if (id !== askedOf || narrationIn(lang, voice)) settle(key); // another slide now, or the reading is here
    }
    askedOf = id;
    render();
  });
  on('synthesis_narration_status', (ev) => {
    if (ev.status !== 'failed') return;
    settle(keyOf(ev.language, ev.voice));
    toast(`Reading the slide failed: ${ev.detail || 'the story machine gave no reason'}`);
    render();
  });
  askedOf = store.synthesis?.id || null;
  render();
  return { play, prepare };
}
