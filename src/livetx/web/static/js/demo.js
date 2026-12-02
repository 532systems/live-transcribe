// Built-in simulator for ?demo=1. Only loaded in demo mode (dynamic import
// from core.js). It produces the same events as the backend's /ws, following
// docs/INTERFACE.md, and answers the POST endpoints locally.
//
// Query parameters:
//   speed=N            session clock runs N times faster (minutes close
//                      quickly); words still appear every ~300 ms real time
//   demo_prefill=1     start with ~6.5 minutes of content already there
//   demo_prefill=N     ... or with N minutes (N > 1)
//   demo_alarm=a,b     force alarms: silence, clip, mono, device, backlog,
//                      overruns, error (demo_alarm=1 means silence)
//   demo_state=X       loading | idle | stopped | disconnected (default: running)
//   demo_partials=0    start with show_partials off
//   demo_images=1      play the story stage too: a drawn placeholder picture
//                      per closed minute, and a summary with a narration
//                      (sine tones) once the session has stopped
//   demo_gen=S         seconds of session time a picture takes (default 14)
//   demo_fail=N        every Nth picture fails
//   demo_summary=0     the stage delivers no summary
//   demo_summary=de    ... or only this version of it (de | en). Default: both,
//                      the German one first, the English one two seconds later
//   demo_stage=X       health the story stage reports every 5 s: ok | stale |
//                      error | down | starting | off. stale: the last status
//                      is 40 s old and none follows; down: the image worker is
//                      down; off: it has never reported. Default: ok with
//                      demo_images=1, else off
//   demo_programme=0   no programme (as without config/event.toml); by default
//                      there is one with two talks, and the session that runs
//                      at the start is its first talk
//   demo_styles=a,b    picture styles the programme adds to the six built-in
//                      ones (keys; the operator view shows one chip per style)
//   demo_layout=split  start with the split layout (default strip)
//   demo_mode=X        audience mode: live | story | standby | synthesis (default live)
//   demo_slide=X       the synthesis slide: en (its English version), pending (asked for, not there yet),
//                      long (every line at its limit), 3 (three talks), nohead (no headline passed the
//                      check), bare (no synthesis point passed either); pictures with demo_images=1
//   demo_next=TITLE    title of the next talk, shown in standby
//   demo_play=1        send summary_play "play" two seconds after loading
//   demo_voice=0       start with no voice selected for the narration (default:
//                      the first of the two voices of the library is selected)
//   demo_voices=states the library also has a draft to review, a voice that is
//                      still being cloned and one whose cloning failed
//   demo_narrate=fail  a narration asked for with POST /api/summary/narrate fails
//
// The voice library (operator view): a recording shorter than 6 s is refused,
// and so is an uploaded file smaller than 20 kB, so that the refusals can be seen.
//
// Without demo_alarm, channel 2 "loses its transmitter" for a while once per
// 70 s so the silence alarm can be seen.

const DE = [
  'Guten Tag zusammen, ich freue mich, dass Sie heute so zahlreich erschienen sind.',
  'In den nächsten fünfzehn Minuten geht es um Post-Quanten-Kryptografie.',
  'Die Frage ist nicht, ob Quantencomputer unsere heutige Verschlüsselung brechen, sondern wann.',
  'Ein ausreichend grosser Quantencomputer löst das Faktorisierungsproblem mit dem Shor-Algorithmus in wenigen Stunden.',
  'Damit wären RSA und elliptische Kurven auf einen Schlag wertlos.',
  'Angreifer zeichnen schon heute verschlüsselten Datenverkehr auf, um ihn später zu entschlüsseln.',
  'Dieses Vorgehen nennt man «Harvest now, decrypt later».',
  'Für Daten mit langer Schutzdauer, etwa Patientenakten oder Vertragsunterlagen, ist das ein reales Risiko.',
  'Das NIST hat im August 2024 die ersten drei Standards veröffentlicht.',
  'ML-KEM ersetzt den klassischen Schlüsselaustausch.',
  'ML-DSA und SLH-DSA ersetzen die heutigen digitalen Signaturen.',
  'Die neuen Verfahren beruhen auf Gitterproblemen und auf Hashfunktionen.',
  'Sie sind schnell, aber die Schlüssel und Signaturen sind deutlich grösser.',
  'Das hat Folgen für Netzwerkprotokolle, Smartcards und Zertifikatsinfrastrukturen.',
  'Wir empfehlen deshalb hybride Schlüsselaustauschverfahren als Übergangslösung.',
  'Dabei wird ein klassisches Verfahren mit einem quantensicheren kombiniert.',
  'Der erste Schritt ist ein vollständiges Kryptografie-Inventar.',
  'Sie müssen wissen, wo in Ihrem Unternehmen welche Algorithmen eingesetzt werden.',
  'Der zweite Schritt heisst Krypto-Agilität.',
  'Systeme müssen so gebaut sein, dass sich Algorithmen ohne Neuentwicklung austauschen lassen.',
  'Die Migration dauert erfahrungsgemäss fünf bis zehn Jahre.',
  'Wer erst beginnt, wenn der Quantencomputer da ist, kommt zu spät.',
  'Viele Aufsichtsbehörden erwarten, dass kritische Systeme bis 2030 umgestellt sind.',
  'Zusammengefasst heisst das: inventarisieren, priorisieren und hybrid migrieren.',
  'Vielen Dank für Ihre Aufmerksamkeit, ich übergebe das Wort an meinen Kollegen.',
];

const EN = [
  'Thank you, and good afternoon everyone.',
  'I would like to talk about what artificial intelligence actually changes in our daily work.',
  'Large language models are now good enough to draft, summarise and translate at a professional level.',
  'What you see on the screen behind me is a speech recognition model running live on a single machine.',
  'Nothing leaves this room, there is no cloud service involved.',
  'That matters, because many of our use cases involve confidential client data.',
  'The model was trained on several hundred thousand hours of speech.',
  'It handles German and English, and it copes reasonably well with Swiss accents.',
  'The real question for us is not the technology, it is governance.',
  'Who is accountable when a model gives a wrong answer?',
  'We need clear rules for data protection, traceability and human oversight.',
  'Our approach is to start with narrow, well understood tasks.',
  'Meeting minutes, document search and code review are good examples.',
  'We measure quality before and after, and we keep a human in the loop.',
  'In the first pilot, the time spent on documentation dropped by about a third.',
  'The second lesson is that running models locally has become surprisingly affordable.',
  'A single workstation is enough for transcription, summarisation and retrieval.',
  'Over the next twelve months we will move three of these pilots into production.',
  'Let me hand back for the conclusion.',
];

// What the streaming model shows before the final clean-up.
const STREAMING_FORMS = [
  ['ML-KEM', 'ML Kem'],
  ['ML-DSA', 'ML DSA'],
  ['SLH-DSA', 'SLH DSA'],
  ['NIST', 'Nist'],
  ['Post-Quanten-Kryptografie', 'Postquantenkryptografie'],
  ['Krypto-Agilität', 'Kryptoagilität'],
  ['Kryptografie-Inventar', 'Kryptografieinventar'],
];

// One version of the summary per language, about 160 words each.
const SUMMARIES = {
  de: {
    title: 'Post-Quanten-Kryptografie: inventarisieren, priorisieren, hybrid migrieren',
    text: [
      'Quantencomputer werden die heute verbreiteten Verschlüsselungsverfahren brechen; offen ist nur der Zeitpunkt. Ein ausreichend grosser Rechner löst das Faktorisierungsproblem mit dem Shor-Algorithmus in wenigen Stunden, womit RSA und elliptische Kurven wertlos wären. Weil Angreifer verschlüsselten Datenverkehr schon jetzt aufzeichnen, um ihn später zu entschlüsseln, sind Daten mit langer Schutzdauer, etwa Patientenakten oder Vertragsunterlagen, bereits heute gefährdet.',
      'Mit ML-KEM, ML-DSA und SLH-DSA liegen seit August 2024 standardisierte Nachfolger vor. Sie beruhen auf Gitterproblemen und Hashfunktionen und sind schnell, benötigen aber deutlich grössere Schlüssel und Signaturen. Das betrifft Netzwerkprotokolle, Smartcards und Zertifikatsinfrastrukturen und macht die Umstellung zu einem Vorhaben, das weit über den Austausch einzelner Bibliotheken hinausgeht.',
      'Empfohlen wird ein Vorgehen in drei Schritten: ein vollständiges Kryptografie-Inventar, Krypto-Agilität in allen Systemen und hybride Schlüsselaustauschverfahren als Übergangslösung, bei denen ein klassisches mit einem quantensicheren Verfahren kombiniert wird. Die Migration dauert erfahrungsgemäss fünf bis zehn Jahre, und viele Aufsichtsbehörden erwarten, dass kritische Systeme bis 2030 umgestellt sind. Wer erst beginnt, wenn der Quantencomputer da ist, kommt zu spät.',
    ].join('\n\n'),
    captions: ['Die Bedrohung', 'Harvest now, decrypt later', 'Die neuen Standards', 'Hybride Verfahren', 'Kryptografie-Inventar', 'Krypto-Agilität', 'Zeitplan bis 2030'],
  },
  en: {
    title: 'Post-quantum cryptography: take stock, prioritise, migrate with hybrids',
    text: [
      'Quantum computers will break the encryption in widespread use today; the only open question is when. A sufficiently large machine solves the factoring problem with Shor’s algorithm in a few hours, which would render RSA and elliptic curves worthless. Because attackers are already recording encrypted traffic in order to decrypt it later, data that must stay confidential for a long time, such as patient records or contracts, is at risk today.',
      'With ML-KEM, ML-DSA and SLH-DSA, standardised successors have been available since August 2024. They are based on lattice problems and hash functions and are fast, but need considerably larger keys and signatures. That affects network protocols, smart cards and certificate infrastructures.',
      'The recommended approach has three steps: a complete cryptography inventory, crypto-agility in every system, and hybrid key exchange as a transitional solution that combines a classical with a quantum-safe method. Migration typically takes five to ten years, and many supervisory authorities expect critical systems to be converted by 2030. Those who only start once the quantum computer exists will be too late.',
    ].join('\n\n'),
    captions: ['The threat', 'Harvest now, decrypt later', 'The new standards', 'Hybrid schemes', 'Cryptography inventory', 'Crypto-agility', 'Timeline to 2030'],
  },
};

// What GET /api/voices hands out to be read aloud for a new voice.
const READING = {
  de: 'Guten Tag. Ich lese jetzt einen kurzen Text vor, damit meine Stimme für diese Vorführung nachgebildet werden kann. Einst stritten sich Nordwind und Sonne, wer von ihnen beiden wohl der Stärkere wäre, als ein Wanderer, der in einen warmen Mantel gehüllt war, des Weges daherkam. Sie wurden einig, dass derjenige für den Stärkeren gelten sollte, der den Wanderer zwingen würde, seinen Mantel abzunehmen.',
  en: 'Good afternoon. I am now reading a short text so that my voice can be reproduced for this demonstration. The North Wind and the Sun were disputing which was the stronger, when a traveller came along wrapped in a warm cloak. They agreed that the one who first succeeded in making the traveller take his cloak off should be considered stronger than the other.',
};
const VOICE_LIMITS = { record_max_s: 60, upload_max_mb: 500, extensions: ['wav', 'mp3', 'm4a', 'mp4', 'flac', 'ogg'] };

// The built-in picture styles (DEFAULT_STYLES in src/livetx/config.py): key and description of the look.
const STYLES = [
  { key: 'editorial', text: 'flat editorial illustration, muted colours, clean geometric shapes, soft paper texture' },
  { key: 'ink', text: 'fine black ink line drawing on off-white paper with a single red accent colour, hand-drawn, generous white space' },
  { key: 'papercraft', text: 'isometric paper-craft diorama, layered cut paper, soft studio light, pastel palette' },
  { key: 'riso', text: 'two-colour risograph print in deep blue and warm orange, grainy halftone, bold simple shapes' },
  { key: 'watercolour', text: 'loose watercolour and pencil sketch, light airy washes, visible paper grain' },
  { key: 'blueprint', text: 'technical blueprint drawing, fine white lines on deep blue, schematic and precise' },
];
const DEFAULT_STYLE = 'editorial';

// What GET /api/programme returns: the talks of the event (config/event.toml)
// and the picture styles. A talk without a style of its own starts in the event's.
const PROGRAMME = {
  // the host has the second transmitter in a talk that names one speaker (`names`: who is on which transmitter)
  event: { name: 'Tech Session', host: 'Ben Beispiel', summary_languages: ['de', 'en'], style: DEFAULT_STYLE },
  styles: STYLES,
  talks: [
    { key: 'pqc', title: 'Post-Quanten-Kryptografie: Was jetzt zu tun ist', speakers: ['Anna Muster'], names: ['Anna Muster', 'Ben Beispiel'], style: 'blueprint' },
    { key: 'ai', title: 'KI im Arbeitsalltag: Was sich wirklich ändert', speakers: ['Carla Exempel'], names: ['Carla Exempel', 'Ben Beispiel'], style: 'riso' },
  ],
};

/** Placeholder picture for minute n as an SVG data URL: a few rectangles,
 *  lines and a circle on a grid, one red element, labelled as a placeholder.
 *  Nothing is fetched. */
function placeholderPicture(n) {
  const rnd = mulberry32(1000 + n);
  const int = (lo, hi) => lo + Math.floor(rnd() * (hi - lo + 1));
  const dark = n % 4 === 3;
  const ground = dark ? '#161615' : '#f4f3ef';
  const greys = dark ? ['#31312f', '#4a4a47', '#74746f', '#a6a6a1', '#dcdcd6'] : ['#d6d6d0', '#b8b8b2', '#8c8c87', '#5a5a56', '#282826'];
  const line = dark ? '#74746f' : '#8c8c87';
  const C = 128;
  const out = [`<rect width="1024" height="768" fill="${ground}"/>`];
  for (let i = int(3, 5); i > 0; i -= 1) {
    const w = int(1, 4);
    const h = int(1, 3);
    out.push(`<rect x="${int(0, 8 - w) * C}" y="${int(0, 5 - h) * C}" width="${w * C}" height="${h * C}" fill="${greys[int(0, 4)]}"/>`);
  }
  for (let i = int(2, 3); i > 0; i -= 1) {
    if (rnd() < 0.5) {
      const y = int(1, 5) * C;
      out.push(`<path d="M0 ${y}H1024" stroke="${line}" stroke-width="2"/>`);
    } else {
      const x = int(1, 7) * C;
      out.push(`<path d="M${x} 0V640" stroke="${line}" stroke-width="2"/>`);
    }
  }
  out.push(`<circle cx="${int(1, 7) * C}" cy="${int(1, 4) * C}" r="${[64, 128, 192][int(0, 2)]}" fill="none" stroke="${greys[4]}" stroke-width="6"/>`);
  const x = int(0, 6) * C;
  const y = int(0, 3) * C;
  const kind = int(0, 2);
  if (kind === 0) out.push(`<rect x="${x}" y="${y}" width="${C}" height="${C}" fill="#da291c"/>`);
  else if (kind === 1) out.push(`<rect x="${x}" y="${y + C - 24}" width="${2 * C}" height="24" fill="#da291c"/>`);
  else out.push(`<circle cx="${x + 64}" cy="${y + 64}" r="48" fill="#da291c"/>`);
  out.push(`<rect y="704" width="1024" height="64" fill="${ground}"/><path d="M0 704H1024" stroke="${line}" stroke-width="2"/>`);
  out.push(`<text x="24" y="744" font-family="Inter, Helvetica, Arial, sans-serif" font-size="22" fill="${greys[3]}">placeholder · minute ${String(n).padStart(2, '0')}</text>`);
  return `data:image/svg+xml,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 768">${out.join('')}</svg>`)}`;
}

/** A few seconds of quiet sine tones as a WAV blob URL: the "narration", and
 *  with another `base` pitch the clips of the voice library. */
function placeholderNarration(seconds = 12, base = 220) {
  const rate = 8000;
  const count = Math.floor(seconds * rate);
  const buf = new ArrayBuffer(44 + count * 2);
  const v = new DataView(buf);
  const str = (off, text) => [...text].forEach((ch, i) => v.setUint8(off + i, ch.charCodeAt(0)));
  str(0, 'RIFF');
  v.setUint32(4, 36 + count * 2, true);
  str(8, 'WAVEfmt ');
  v.setUint32(16, 16, true);
  v.setUint16(20, 1, true);
  v.setUint16(22, 1, true);
  v.setUint32(24, rate, true);
  v.setUint32(28, rate * 2, true);
  v.setUint16(32, 2, true);
  v.setUint16(34, 16, true);
  str(36, 'data');
  v.setUint32(40, count * 2, true);
  const notes = [1, 1.26, 1.5, 1.26].map((x) => x * base);
  for (let i = 0; i < count; i += 1) {
    const local = (i % rate) / rate;
    const env = Math.min(1, local / 0.05) * Math.exp(-local * 3);
    v.setInt16(44 + i * 2, Math.round(Math.sin(2 * Math.PI * notes[Math.floor(i / rate) % 4] * local) * env * 0.08 * 32767), true);
  }
  return URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
}

const BLOCKS = [8, 4, 9, 5, 8, 6]; // sentences per speaker before the other one talks
const WORDS_PER_S = 2.7;

function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let x = a;
    x = Math.imul(x ^ (x >>> 15), x | 1);
    x ^= x + Math.imul(x ^ (x >>> 7), x | 61);
    return ((x ^ (x >>> 14)) >>> 0) / 4294967296;
  };
}

function pad(n, w = 2) {
  return String(n).padStart(w, '0');
}

function isoLocal(ms) {
  const d = new Date(ms);
  const off = -d.getTimezoneOffset();
  const sign = off >= 0 ? '+' : '-';
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}` +
    `${sign}${pad(Math.floor(Math.abs(off) / 60))}:${pad(Math.abs(off) % 60)}`
  );
}

function r2(x) {
  return Math.round(x * 100) / 100;
}

function streamingText(words, k) {
  let text = words.slice(0, k).join(' ');
  for (const [a, b] of STREAMING_FORMS) text = text.split(a).join(b);
  return text.replace(/[.,:?!«»]+$/u, '').replace(/[«»]/gu, '');
}

function clock(t) {
  const s = Math.max(0, Math.floor(t));
  return `${pad(Math.floor(s / 60))}:${pad(s % 60)}`;
}

function stamp(t, sep) {
  const ms = Math.max(0, Math.round(t * 1000));
  return `${pad(Math.floor(ms / 3600000))}:${pad(Math.floor(ms / 60000) % 60)}:${pad(Math.floor(ms / 1000) % 60)}${sep}${pad(ms % 1000, 3)}`;
}

export function startDemo({ handle, setConn, params, store }) {
  const rand = mulberry32(20261202);
  const speed = Math.min(600, Math.max(0.1, parseFloat(params.get('speed')) || 1));
  const mode = params.get('demo_state') || 'running';
  const prefillArg = params.get('demo_prefill');
  const prefillMin = prefillArg ? (parseFloat(prefillArg) > 1 ? parseFloat(prefillArg) : 6) : 0;
  const forced = new Set(
    (params.get('demo_alarm') || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
      .map((s) => (s === '1' ? 'silence' : s)),
  );

  store.clock.rate = speed;

  const cfg = {
    language: 'auto',
    chunk_ms: 560,
    speakers: ['Anna Muster', 'Ben Beispiel'],
    speakers_talk: '', // the talk whose names stand in `speakers`, once one has been picked or started
    show_partials: true,
    theme: 'light',
    final_model: 'none',
    audience_mode: ['story', 'standby', 'synthesis'].includes(params.get('demo_mode')) ? params.get('demo_mode') : 'live',
    synthesis_language: (params.get('demo_slide') || '').split(',').includes('en') ? 'en' : 'de',
    mics: [true, true],
    display_language: ['de', 'en'].includes(params.get('demo_display')) ? params.get('demo_display') : '',
    layout: params.get('demo_layout') === 'split' ? 'split' : 'strip',
    images: true,
    standby_title: params.get('demo_standby') || '',
    next_title: params.get('demo_next') || '',
  };
  if (params.get('demo_partials') === '0') cfg.show_partials = false;

  // ---- simulated story stage (off unless demo_images=1)
  const stageOn = params.has('demo_images') && params.get('demo_images') !== '0';
  const genS = Math.max(1, parseFloat(params.get('demo_gen')) || 14);
  const failEvery = parseInt(params.get('demo_fail'), 10) || 0;
  const summaryLangs = ['de', 'en'].includes(params.get('demo_summary')) ? [params.get('demo_summary')] : params.get('demo_summary') === '0' ? [] : ['de', 'en'];
  const images = new Map(); // n -> image state
  const renderJobs = []; // { n, at (session time), sid }
  let summary = null;
  let narrations = []; // of that summary: { language, voice, voice_name, url, wall }, oldest first
  // its heartbeat (stage_status every 5 s)
  const stageMode = ['ok', 'stale', 'error', 'down', 'starting', 'off'].includes(params.get('demo_stage')) ? params.get('demo_stage') : stageOn ? 'ok' : 'off';
  const stageLast = { prompt_s: null, image_s: null, summary_s: null }; // how long its last jobs took
  let stageHealth = null; // last heartbeat, as the backend keeps it
  let stageHeat = 0.8; // 0..1: how warm the story machine is from its recent work
  let stageHealthAt = 0; // `real` at which it arrived

  // ---- programme (off with demo_programme=0; the picture styles are there either way)
  const extraStyles = (params.get('demo_styles') || '')
    .split(',')
    .map((k) => k.trim())
    .filter((k) => k && !STYLES.some((x) => x.key === k))
    .map((k) => ({ key: k, text: `style "${k}" added by the programme file (demo)` }));
  const programme = { ...(params.get('demo_programme') === '0' ? { event: null, talks: [] } : PROGRAMME), styles: [...STYLES, ...extraStyles] };
  const startStyle = (talk) => (talk && talk.style) || programme.event?.style || DEFAULT_STYLE;
  cfg.style = startStyle(null); // the event's style until a talk starts

  // ---- voice library: two kept voices; every clip is a placeholder tone
  const voices = [];
  const pitches = new Map(); // voice id -> pitch of its tones
  const tones = new Map(); // key -> blob URL
  const tone = (key, seconds, base) => {
    if (!tones.has(key)) tones.set(key, placeholderNarration(seconds, base));
    return tones.get(key);
  };
  let recording = null; // { channel, at (`real`) } while a reading is recorded
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function makeVoice(fields) {
    const id = `v-demo${pad(pitches.size + 1, 4)}`; // never reused, also after a delete
    pitches.set(id, 170 + (pitches.size % 6) * 38);
    const v = {
      id,
      name: 'Unnamed voice',
      status: 'draft',
      origin: 'recording',
      language: 'de',
      seconds: 15,
      speech_s: 13.2,
      level_db: -18.4,
      match: null,
      transcript: '',
      created_wall: isoLocal(Date.now()),
      audio_url: tone(`${id}:ref`, 6, pitches.get(id)),
      samples: { de: null, en: null },
      clone_error: null,
      ...fields,
    };
    voices.push(v);
    return v;
  }

  const sampleOf = (id, lang) => tone(`${id}:${lang}`, 4, pitches.get(id) * (lang === 'en' ? 1.5 : 1.25));
  const voiceCopy = (v) => ({ ...v, samples: { ...v.samples } });
  const recordingNow = () => (recording ? { channel: recording.channel, seconds: r2(real - recording.at) } : null);
  const voicesEvent = () => ({ type: 'voices', voices: voices.map(voiceCopy), recording: recordingNow() });

  /** The story service delivers the two test sentences of a new voice. */
  function deliverSamples(id, afterMs = 3000) {
    ['de', 'en'].forEach((lang, i) => {
      setTimeout(() => {
        const v = voices.find((x) => x.id === id);
        if (!v) return; // deleted in the meantime
        v.samples[lang] = sampleOf(id, lang);
        handle(voicesEvent());
      }, afterMs + i * 1500);
    });
  }

  {
    const both = (v) => Object.assign(v.samples, { de: sampleOf(v.id, 'de'), en: sampleOf(v.id, 'en') });
    both(makeVoice({ name: 'Anna Muster', status: 'ready', seconds: 14.9, speech_s: 13.2, level_db: -18.4, match: 0.97, transcript: READING.de }));
    both(makeVoice({ name: 'Ben Beispiel', status: 'ready', origin: 'upload', language: 'en', seconds: 15, speech_s: 14.1, level_db: -22.6, transcript: `${EN[1]} ${EN[2]} ${EN[3]}` }));
    if (params.get('demo_voices') === 'states') {
      const draft = makeVoice({ name: 'Carla Exempel', seconds: 13.6, speech_s: 12.4, level_db: -20.1, match: 0.94, transcript: READING.de });
      draft.samples.de = sampleOf(draft.id, 'de'); // the English test sentence is still on its way
      makeVoice({ name: 'Dora Muster', status: 'ready', origin: 'upload', seconds: 15, speech_s: 9.8, level_db: -31.5, transcript: DE[1], clone_error: 'voice model: reference clip too noisy' });
      makeVoice({ name: 'Erik Probe', status: 'ready', seconds: 12.2, speech_s: 11, level_db: -19.9, match: 0.91, transcript: READING.de });
    }
  }
  cfg.voice = params.get('demo_voice') === '0' ? '' : voices[0].id;
  const pastSessions = []; // earlier sessions of this page, newest first

  // ---- simulated backend state
  let ready = mode !== 'loading' && !forced.has('error');
  let session = null;
  let running = false;
  let wall0 = Date.now(); // wall time of session start
  let t = 0; // session time
  let real = 0; // real seconds since the simulator started
  let seq = 0;
  let finals = [];
  let minutes = [];
  let bookmarks = [];
  let closedUpTo = -1;
  let cur = null; // segment being "spoken"
  let pendingFinals = [];
  let nextStartAt = 0.6;
  let wordsEmitted = 0;
  let lastAlarms = '';
  let paused = false; // demo_state=disconnected

  const script = { ch: 0, left: BLOCKS[0], block: 0, de: 0, en: 0 };
  const silentFor = [0, 0];
  const clips = [0, 0];
  const env = [-66, -66];
  let overruns = forced.has('overruns') ? 3 : 0;
  const reconnects = forced.has('device') ? 1 : 0;

  function nextItem(avoidCh) {
    if (script.left <= 0 || script.ch === avoidCh) {
      script.ch = script.ch === 0 ? 1 : 0;
      script.block += 1;
      script.left = BLOCKS[script.block % BLOCKS.length];
    }
    script.left -= 1;
    // `tr` stands in for the translation the backend makes: here simply a sentence of the other language
    if (script.ch === 0) return { ch: 0, lang: 'de', text: DE[script.de % DE.length], tr: { en: EN[script.de++ % EN.length] } };
    return { ch: 1, lang: 'en', text: EN[script.en % EN.length], tr: { de: DE[script.en++ % DE.length] } };
  }

  function wall(tt) {
    return isoLocal(wall0 + (tt / speed) * 1000);
  }

  function newSession(title, atWall, talk = null) {
    wall0 = atWall;
    const d = new Date(atWall);
    if (session) pastSessions.unshift(session);
    session = {
      id: `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`,
      title: title || '',
      started_wall: isoLocal(atWall),
      stopped_wall: null,
      talk, // key of the talk of the programme it was started from, or null
    };
    running = true;
    t = 0;
    seq = 0;
    finals = [];
    minutes = [];
    bookmarks = [];
    closedUpTo = -1;
    cur = null;
    pendingFinals = [];
    wordsEmitted = 0;
    nextStartAt = real + 0.8;
    images.clear();
    renderJobs.length = 0;
    summary = null;
    narrations = [];
  }

  // ---- story stage

  function imageState(n, status, extra = {}) {
    const m = minutes.find((x) => x.n === n);
    const first = m && m.text ? m.text.split(/(?<=[.!?])\s/)[0] : '';
    const done = status === 'done';
    const im = {
      session_id: session.id,
      n,
      status,
      url: done ? placeholderPicture(n) : images.get(n)?.url || null,
      caption: done ? first.replace(/[.!?]$/, '').split(' ').slice(0, 6).join(' ') : null,
      gen_s: done ? r2(genS + ((n * 7) % 5) * 0.37) : null,
      prompt: done ? `[placeholder, no model] in the style "${cfg.style}": ${first}` : null,
      model: done ? 'demo-simulator' : null,
      seed: done ? 1000 + n : null,
      detail: status === 'failed' ? 'simulated failure (demo_fail)' : null,
      updated_wall: wall(t),
      ...extra,
    };
    images.set(n, im);
    return im;
  }

  const willFail = (n) => failEvery > 0 && (n + 1) % failEvery === 0;

  function stageOnMinute(n) {
    if (!stageOn) return;
    handle({ type: 'minute_image', ...imageState(n, 'rendering') });
    renderJobs.push({ n, at: t + genS, sid: session.id });
  }

  function stepStage() {
    while (renderJobs.length && (renderJobs[0].at <= t || !running)) {
      const job = renderJobs.shift();
      if (!session || job.sid !== session.id) continue;
      const im = imageState(job.n, willFail(job.n) ? 'failed' : 'done');
      if (im.status === 'done') tookImage(im);
      handle({ type: 'minute_image', ...im });
    }
  }

  function tookImage(im) {
    stageLast.image_s = im.gen_s;
    stageLast.prompt_s = r2(1.7 + ((im.n * 3) % 5) * 0.21);
  }

  /** What the story service would POST to /api/stage/status right now. */
  function stageStatus() {
    const job = renderJobs[0];
    const busy = stageMode !== 'starting' && !!job;
    return {
      state: stageMode === 'error' ? 'error' : stageMode === 'starting' ? 'starting' : busy ? 'busy' : 'idle',
      detail: stageMode === 'error' ? 'image worker: CUDA out of memory' : stageMode === 'starting' ? 'loading the models' : busy ? `minute ${job.n}: picture` : null,
      queue: Math.max(0, renderJobs.length - 1),
      workers: stageMode === 'starting' ? { llm: 'ok', image: 'loading' } : { llm: 'ok', image: stageMode === 'down' || stageMode === 'error' ? 'down' : 'ok' },
      models: [
        { key: 'llm', name: 'qwen38-27b', state: 'ok' },
        { key: 'image', name: 'FLUX 3 Image Klein', state: stageMode === 'starting' ? 'loading' : stageMode === 'down' || stageMode === 'error' ? 'down' : 'ok' },
        { key: 'voice', name: 'Qwen3-TTS-12Hz-1.7B-Base', state: 'ok' },
        { key: 'writer', name: 'gemma4-26b', state: stageMode === 'starting' ? 'loading' : 'ok' },
      ],
      last: { ...stageLast },
      telemetry: stageTelemetry(busy),
      version: '0.1.0',
    };
  }

  /** Load and temperatures of the story machine, under the names of the
   *  `telemetry` event. It runs hotter than this one: drawing a picture takes
   *  the GPU to 50-65 W, and the heat stays for a while afterwards. */
  function stageTelemetry(busy) {
    const r1 = (x) => Math.round(x * 10) / 10;
    stageHeat += busy ? (1 - stageHeat) * 0.5 : -stageHeat * 0.04;
    const top = 64 + 14 * stageHeat + rand();
    const zones = {};
    [0, -5.5, -3, -8, -10.5, -12].forEach((d, i) => {
      zones[`thermal_zone${i}`] = r1(top + d * (0.8 + rand() * 0.1));
    });
    return {
      gpu_temp_c: Math.round(54 + 13 * stageHeat + rand()),
      zone_max_c: Math.max(...Object.values(zones)),
      gpu_power_w: r1(busy ? 50 + rand() * 15 : 11 + rand() * 2),
      gpu_util_pct: Math.round(busy ? 93 + rand() * 6 : rand() * 3),
      gpu_clock_mhz: Math.round(busy ? 2860 + rand() * 60 : 2300 + rand() * 80),
      gpu_clock_max_mhz: 3003,
      mem_total_gb: 121.6,
      mem_available_gb: r1(48.9 - rand() * 0.3),
      load1: Math.round((busy ? 1.3 + rand() * 0.3 : 0.25 + rand() * 0.1) * 100) / 100,
      uptime_s: 2 * 86400 + 4000 + Math.floor(real),
      disk_free_gb: 3050.4,
      zones_c: zones,
    };
  }

  /** A heartbeat arrives at the backend; `ago` seconds ago for the first one. */
  function heartbeat(ago = 0) {
    stageHealth = { ...stageStatus(), received_wall: isoLocal(Date.now() - ago * 1000) };
    stageHealthAt = real - ago;
    return { type: 'stage_status', ...stageHealth };
  }

  function stepHeartbeat() {
    if (stageMode === 'off' || stageMode === 'stale' || real - stageHealthAt < 5) return;
    const ev = heartbeat();
    if (!paused) handle(ev);
  }

  /** The summary payload with the given language versions (German first). */
  function makeSummary(langs, withAudio) {
    const spoken = minutes.filter((m) => m.text);
    const versions = {};
    for (const lang of ['de', 'en'].filter((l) => langs.includes(l))) {
      const src = SUMMARIES[lang];
      const step = Math.max(1, Math.floor(spoken.length / src.captions.length));
      const highlights = [];
      for (let i = 0; i < spoken.length && highlights.length < src.captions.length; i += step) {
        highlights.push({ minute: spoken[i].n, caption: src.captions[highlights.length] });
      }
      versions[lang] = summary?.versions?.[lang] || { language: lang, title: src.title, text: src.text, highlights, updated_wall: isoLocal(Date.now()) };
    }
    const all = Object.values(versions);
    const first = all[0] || null; // repeated at the top level
    // with audio: every version is there in the selected voice (none without a voice)
    if (withAudio) for (const lang of Object.keys(versions)) if (!narrationOf(lang, cfg.voice)) addNarration(lang, cfg.voice);
    const newest = narrations[narrations.length - 1] || null;
    stageLast.summary_s = 38.4;
    summary = {
      session_id: session.id,
      versions,
      title: first ? first.title : null,
      text: first ? first.text : null,
      language: first ? first.language : null,
      highlights: first ? first.highlights : [],
      narrations: narrations.map((n) => ({ ...n })),
      audio_url: newest ? newest.url : null,
      updated_wall: all.length ? all[all.length - 1].updated_wall : null,
      audio_wall: newest ? newest.wall : null,
    };
    return summary;
  }

  /** The summary as it is now, with the narrations there are. */
  const summaryNow = () => makeSummary(Object.keys(summary.versions), false);

  const narrationOf = (lang, voiceId) => narrations.find((n) => n.language === lang && n.voice === voiceId) || null;

  /** The narration of one version in one voice arrives (a placeholder tone). */
  function addNarration(lang, voiceId) {
    const v = voices.find((x) => x.id === voiceId && x.status === 'ready');
    if (!v) return null;
    narrations = narrations.filter((n) => !(n.language === lang && n.voice === voiceId));
    const n = {
      language: lang,
      voice: voiceId,
      voice_name: v.name,
      url: tone(`narration:${session.id}:${lang}:${voiceId}`, 12, pitches.get(voiceId) * (lang === 'en' ? 1.5 : 1)),
      wall: isoLocal(Date.now()),
    };
    narrations.push(n);
    return n;
  }

  /** The story service speaks one version in the voice that is selected when
   *  it starts on it: `narration_status` rendering, then the `summary` with it
   *  (or, with demo_narrate=fail and `mayFail`, a failure). */
  function narrate(lang, startMs, tookMs, mayFail = false) {
    const sid = session.id;
    const mine = () => session && session.id === sid && !running && summary && summary.versions[lang];
    setTimeout(() => {
      const voice = cfg.voice;
      if (!mine() || !voices.some((v) => v.id === voice && v.status === 'ready')) return;
      handle({ type: 'narration_status', session_id: sid, language: lang, voice, status: 'rendering', detail: null });
      setTimeout(() => {
        if (!mine()) return;
        if (mayFail && params.get('demo_narrate') === 'fail') {
          handle({ type: 'narration_status', session_id: sid, language: lang, voice, status: 'failed', detail: 'simulated failure (demo_narrate=fail)' });
        } else if (addNarration(lang, voice)) {
          handle({ type: 'summary', ...summaryNow() });
        }
      }, tookMs);
    }, startMs);
  }

  function stageOnStop() {
    if (!stageOn || !summaryLangs.length) return;
    const sid = session.id;
    const mine = () => session && session.id === sid && !running;
    // one version after the other, then the narration of each in the selected voice
    summaryLangs.forEach((_, i) => {
      setTimeout(() => mine() && handle({ type: 'summary', ...makeSummary(summaryLangs.slice(0, i + 1), false) }), 3000 + i * 2000);
    });
    summaryLangs.forEach((lang, i) => narrate(lang, 2500 + summaryLangs.length * 2000 + i * 2500, 2000));
  }

  function openSegment(item, start) {
    seq += 1;
    return {
      id: `${session.id}-${pad(seq, 5)}`,
      seq,
      ch: item.ch,
      lang: item.lang,
      text: item.text,
      tr: item.tr || {},
      words: item.text.split(' '),
      k: 0,
      start,
      end: start,
      nextWordAt: real,
    };
  }

  function partialOf(seg) {
    return {
      type: 'partial',
      id: seg.id,
      session_id: session.id,
      seq: seg.seq,
      channel: seg.ch,
      speaker: cfg.speakers[seg.ch],
      language: seg.lang,
      start: r2(seg.start),
      t: r2(t),
      text: streamingText(seg.words, seg.k),
    };
  }

  function finalOf(seg, text = seg.text) {
    const n = seg.words.length;
    const span = Math.max(0.2, seg.end - seg.start);
    const tFinal = seg.end + 0.62 + rand() * 0.34;
    return {
      type: 'final',
      id: seg.id,
      session_id: session.id,
      seq: seg.seq,
      channel: seg.ch,
      speaker: cfg.speakers[seg.ch],
      language: seg.lang,
      start: r2(seg.start),
      end: r2(seg.end),
      wall_start: wall(seg.start),
      wall_end: wall(seg.end),
      t_final: r2(tFinal),
      minute: Math.floor(seg.start / 60),
      text,
      translation: seg.tr || {},
      text_streaming: streamingText(seg.words, n),
      is_final: true,
      confidence: null,
      words: seg.words.map((w, i) => ({
        w: w.replace(/[.,:?!«»]/gu, ''),
        start: r2(seg.start + (span * i) / n),
        end: r2(seg.start + (span * (i + 0.8)) / n),
      })),
      source: 'streaming',
    };
  }

  function minuteOf(n) {
    const segs = finals.filter((f) => f.minute === n);
    return {
      session_id: session.id,
      n,
      start: n * 60,
      end: (n + 1) * 60,
      wall_start: wall(n * 60),
      closed_wall: wall(t),
      text: segs.map((f) => f.text).join(' '),
      segment_ids: segs.map((f) => f.id),
      speakers: [...new Set(segs.map((f) => f.speaker))],
      image_url: images.get(n)?.url || null,
      image_status: images.get(n)?.status || null,
    };
  }

  function closeMinutes(upTo) {
    for (let n = closedUpTo + 1; n <= upTo; n += 1) {
      const m = minuteOf(n);
      minutes.push(m);
      closedUpTo = n;
      handle({ type: 'minute_closed', ...m });
      stageOnMinute(n);
    }
  }

  function prefill(T) {
    let tt = 0.8;
    let lastCh = null;
    for (;;) {
      const item = nextItem();
      if (lastCh !== null && item.ch !== lastCh) tt += 1.2;
      lastCh = item.ch;
      const n = item.text.split(' ').length;
      const dur = n / WORDS_PER_S + 0.2;
      const seg = openSegment(item, tt);
      if (tt + dur > T) {
        seg.k = Math.min(n - 1, Math.max(2, Math.round((T - tt) * WORDS_PER_S)));
        cur = seg;
        break;
      }
      seg.end = tt + dur;
      finals.push(finalOf(seg));
      wordsEmitted += n;
      tt += dur + 0.4 + rand() * 0.6;
    }
    t = Math.max(T, cur.start + 0.5);
    for (let n = 0; (n + 1) * 60 + 3 <= t; n += 1) {
      minutes.push({ ...minuteOf(n), closed_wall: wall((n + 1) * 60 + 3.05) });
      closedUpTo = n;
      if (!stageOn) continue;
      const closed = (n + 1) * 60 + 3;
      if (closed + genS <= t) {
        const im = imageState(n, willFail(n) ? 'failed' : 'done', { updated_wall: wall(closed + genS) });
        if (im.status === 'done') tookImage(im);
      } else {
        imageState(n, 'rendering', { updated_wall: wall(closed) });
        renderJobs.push({ n, at: closed + genS, sid: session.id });
      }
      Object.assign(minutes[minutes.length - 1], { image_url: images.get(n).url, image_status: images.get(n).status });
    }
    bookmarks = [
      { id: 1, t: 41.2, wall: wall(41.2), label: '' },
      { id: 2, t: 132.5, wall: wall(132.5), label: 'Demo starts' },
    ].filter((b) => b.t < t);
  }

  // ---- alarms and levels

  function alarmsNow() {
    return {
      silence: [silentFor[0] >= 10, silentFor[1] >= 10],
      clip: [forced.has('clip'), false],
      mono: forced.has('mono'),
      device: forced.has('device') ? 'disconnected' : 'ok',
      overruns,
      backlog: forced.has('backlog'),
    };
  }

  function ch2Off() {
    if (forced.has('silence')) return true;
    if (forced.size) return false;
    const phase = real % 70;
    return phase >= 22 && phase < 46;
  }

  function stepLevels(dt) {
    const deviceGone = forced.has('device');
    const off = [false, ch2Off()];
    const rms = [];
    const peak = [];
    const speech = [];
    for (let ch = 0; ch < 2; ch += 1) {
      if (deviceGone || off[ch]) {
        silentFor[ch] += dt;
        rms.push(-200);
        peak.push(-200);
        speech.push(false);
        continue;
      }
      silentFor[ch] = 0;
      const talking = running && cur && cur.ch === ch && cur.k > 0;
      const otherTalking = running && cur && cur.ch !== ch && cur.k > 0;
      const target = talking ? -27 + 7 * Math.sin(real * 9 + ch) + (rand() - 0.5) * 8 : otherTalking ? -54 + (rand() - 0.5) * 5 : -67 + (rand() - 0.5) * 3;
      env[ch] += (target - env[ch]) * (talking ? 0.6 : 0.4);
      let pk = env[ch] + 9 + rand() * 5;
      if (forced.has('clip') && ch === 0 && talking) {
        env[ch] = Math.max(env[ch], -9 + (rand() - 0.5) * 4);
        pk = rand() < 0.5 ? -0.1 : -2.5;
        if (pk > -0.5) clips[0] += 1 + Math.floor(rand() * 20);
      }
      rms.push(Math.round(env[ch] * 10) / 10);
      peak.push(Math.round(Math.min(0, pk) * 10) / 10);
      speech.push(!!talking && cfg.mics[ch] !== false);
    }
    if (forced.has('mono') && !deviceGone) {
      rms[1] = rms[0];
      peak[1] = peak[0];
      speech[1] = false;
    }
    handle({
      type: 'levels',
      rms,
      peak,
      clips: [...clips],
      silent_for: silentFor.map((s) => Math.round(s * 10) / 10),
      speech,
    });
    const a = alarmsNow();
    const key = JSON.stringify(a);
    if (key !== lastAlarms) {
      lastAlarms = key;
      handle({ type: 'alarms', ...a });
    }
  }

  // ---- speech

  function stepSpeech() {
    if (!cur && real >= nextStartAt) {
      const item = nextItem(ch2Off() ? 1 : null);
      cur = openSegment(item, t);
      cur.nextWordAt = real + 0.25;
    }
    if (cur && real >= cur.nextWordAt) {
      cur.k = Math.min(cur.words.length, cur.k + (rand() < 0.25 ? 2 : 1));
      cur.end = t;
      wordsEmitted += 1;
      handle(partialOf(cur));
      cur.nextWordAt = real + 0.3 * (0.75 + rand() * 0.5);
      if (cur.k >= cur.words.length) {
        pendingFinals.push({ seg: cur, at: real + 0.65 + rand() * 0.2 });
        cur = null;
        const switching = script.left <= 0;
        nextStartAt = real + 0.45 + rand() * 0.6 + (switching ? 1.2 : 0);
      }
    }
    while (pendingFinals.length && pendingFinals[0].at <= real) {
      const { seg } = pendingFinals.shift();
      pushFinal(finalOf(seg));
    }
  }

  function pushFinal(f) {
    finals.push(f);
    handle(f);
    if (f.minute <= closedUpTo) {
      // Late final: its minute was closed at the hard limit already.
      const m = minuteOf(f.minute);
      const i = minutes.findIndex((x) => x.n === f.minute);
      if (i >= 0) minutes[i] = m;
      handle({ type: 'minute_updated', ...m });
    }
  }

  function stepMinutes() {
    const openStartMinute = Math.min(
      cur ? Math.floor(cur.start / 60) : Infinity,
      ...pendingFinals.map((p) => Math.floor(p.seg.start / 60)),
    );
    for (let n = closedUpTo + 1; ; n += 1) {
      const boundary = (n + 1) * 60;
      const due = t >= boundary + 3 && (openStartMinute > n || t >= boundary + 15);
      if (!due) break;
      closeMinutes(n);
    }
  }

  function emitStats() {
    const late = forced.has('backlog');
    handle({
      type: 'stats',
      t: r2(t),
      latency: {
        partial: { median: r2(0.58 + rand() * 0.08), p95: r2(0.88 + rand() * 0.1), n: Math.min(400, wordsEmitted) },
        final: { median: r2(0.72 + rand() * 0.06), p95: r2(1.05 + rand() * 0.15), n: Math.min(100, finals.length) },
      },
      rtf: late ? r2(1.08 + rand() * 0.1) : Math.round((0.045 + rand() * 0.005) * 1000) / 1000,
      backlog_s: late ? r2(2.6 + rand() * 1.4) : r2(0.01 + rand() * 0.03),
      segments: finals.length,
      open_segments: (cur ? 1 : 0) + pendingFinals.length,
    });
  }

  function emitTelemetry() {
    const busy = running ? 1 : 0;
    const zones = {
      thermal_zone0: 58.5 + busy * 6 + rand() * 0.6,
      thermal_zone1: 54.0 + busy * 3 + rand() * 0.6,
      thermal_zone2: 55.5 + busy * 4 + rand() * 0.6,
      thermal_zone3: 52.0 + busy * 3 + rand() * 0.6,
      thermal_zone4: 50.5 + busy * 2 + rand() * 0.6,
      thermal_zone5: 49.0 + busy * 2 + rand() * 0.6,
    };
    for (const k of Object.keys(zones)) zones[k] = Math.round(zones[k] * 10) / 10;
    handle({
      type: 'telemetry',
      wall: isoLocal(Date.now()),
      gpu_clock_mhz: Math.round(2380 + rand() * 60),
      gpu_clock_max_mhz: 3003,
      gpu_power_w: Math.round((9 + busy * 5 + rand()) * 10) / 10,
      gpu_temp_c: Math.round(47 + busy * 4 + rand()),
      gpu_util_pct: Math.round(1 + busy * 8 + rand() * 2),
      zones_c: zones,
      zone_max_c: Math.max(...Object.values(zones)),
      mem_total_gb: 121.6,
      mem_available_gb: Math.round((108.3 - rand() * 0.2) * 10) / 10,
      proc_rss_gb: 6.9,
      disk_free_gb: 3410.2,
      uptime_s: 86400 + Math.floor(real),
      load1: Math.round((0.6 + busy * 0.3 + rand() * 0.1) * 100) / 100,
    });
  }

  // ---- state, hello

  function stateNow() {
    const a = alarmsNow();
    return {
      session: session ? { ...session } : null,
      running,
      t: r2(t),
      ready,
      config: { ...cfg, speakers: [...cfg.speakers] },
      device: {
        status: a.device,
        description: 'hw:CARD=Rx,DEV=0 (48000 Hz, 2 ch, S24_3LE)',
        channels: 2,
        overruns,
        reconnects,
      },
      alarms: a,
      models: {
        streaming: 'nemotron-3.5-asr-streaming-0.6b',
        final: null,
        boosting: true,
        load_s: 28.4,
        // the same in the form the operator's Models panel lists: the model for the finished text loads last
        list: [
          { key: 'streaming', name: 'nemotron-3.5-asr-streaming-0.6b', state: forced.has('error') ? 'down' : ready ? 'ok' : 'loading', detail: forced.has('error') ? 'CUDA out of memory' : null },
          { key: 'final', name: 'canary-1b-v2', state: forced.has('error') ? 'down' : ready ? 'ok' : 'loading', detail: null },
          { key: 'vad', name: 'silero-vad', state: forced.has('error') ? 'down' : ready ? 'ok' : 'loading', detail: null },
        ],
      },
      error: forced.has('error') ? 'CUDA out of memory while loading nemotron-3.5-asr-streaming-0.6b' : null,
    };
  }

  // ---- the slide across the talks of the event (GET /api/synthesis), canned
  function demoSynthesis() {
    const want = (params.get('demo_slide') || '').split(',');
    const base = { id: 'y-20261202-150312', sessions: ['20261202-140000', '20261202-143000'], created_wall: '2026-12-02T15:03:12+01:00',
      updated_wall: '2026-12-02T15:05:01+01:00', step: null, detail: null, hidden: [], narrations: [],
      claims: {
        A1: { statement: 'KI und autonome Systeme senken die Kosten eines Angriffs.', quote: 'Was früher ein Team von Spezialisten brauchte, kann heute ein einzelner Angreifer mit einem Sprachmodell vorbereiten', time: '00:25', exact: true },
        A2: { statement: 'Der Vorteil liegt im Moment eher beim Angreifer.', quote: 'weil er nur eine Lücke finden muss und der Verteidiger alle schliessen muss', time: '00:36', exact: true },
      },
      links: [],
      rejected: [{ id: 'B-1', kind: 'bullet', text: 'Quantencomputer brechen aktuelle Verschlüsselung.', reason: 'aktuelle Verschlüsselung', rewritten: 'Ein genügend grosser Quantencomputer bricht den Schlüsselaustausch und die Signaturen von heute.', kept: true, second_reason: '' },
        { id: 'L-7', kind: 'conclusion', text: 'Angreifer nutzen die Jahre der Umstellung, um mit KI Lücken zu finden.', reason: 'The conclusion does not follow from its grounds: it ties the two talks together (nutzen die Jahre der Umstellung)', rewritten: null, kept: false, second_reason: null },
        { id: 'L-9', kind: 'grounds', text: 'Die Schwäche der Sprachmodelle ist unveränderlich; neue Verfahren ersetzen die alten.', reason: 'unveränderlich', rewritten: 'Die Schwäche der Sprachmodelle behebt kein Update; neue Verfahren ersetzen die alten.', kept: true, second_reason: '' }],
      dropped: 0, timings: { total_s: 104.2 }, notes: [] };
    if (want.includes('none')) return null;
    if (want.includes('pending')) return { ...base, status: 'rendering', step: 'checking every line', language: null, versions: {}, talks: [] };
    const picture = (hue) => stageOn ? 'data:image/svg+xml,' + encodeURIComponent(
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300"><rect width="400" height="300" fill="hsl(${hue} 30% 82%)"/>` +
      `<circle cx="150" cy="170" r="90" fill="hsl(${hue} 45% 55%)"/><rect x="210" y="60" width="130" height="130" fill="hsl(${hue + 40} 50% 35%)"/></svg>`) : null;
    const long = want.includes('long');
    const pad = (text, more) => (long ? `${text} ${more}` : text);
    const talks = [
      { letter: 'A', session_id: base.sessions[0], title: 'AI', speakers: ['Dr. Anna Muster'], words: 4180, image_url: picture(12) },
      { letter: 'B', session_id: base.sessions[1], title: 'Quantum', speakers: ['Dr. Ben Beispiel'], words: 3960, image_url: picture(215) },
    ];
    const de = {
      headline: 'Wer entscheidet, bevor der Schaden sichtbar wird?',
      talks: [
        { talk: 'A', bullets: [
          { id: 'A-1', text: pad('KI senkt die Kosten eines Angriffs: Ein Einzelner schafft, wofür es früher ein Team brauchte.', 'Der Vorteil liegt im Moment eher beim Angreifer.'), sources: ['A1', 'A2'] },
          { id: 'A-2', text: pad('Ein korrekt gebautes Modell lässt sich täuschen, und eine Hintertür in den Trainingsdaten bleibt über Jahre unsichtbar.', 'Man kann sie nicht einfach herausprüfen.'), sources: ['A3', 'A5', 'A6'] },
          { id: 'A-3', text: 'Wo eine Entscheidung nicht rückgängig zu machen ist, entscheidet ein Mensch und trägt die Verantwortung.', sources: ['A11'] },
        ] },
        { talk: 'B', bullets: [
          { id: 'B-1', text: 'Ein genügend grosser Quantencomputer bricht den Schlüsselaustausch und die Signaturen von heute.', sources: ['B2', 'B3'] },
          { id: 'B-2', text: pad('Verschlüsselte Daten werden heute abgegriffen und später entschlüsselt: Der Schaden entsteht jetzt.', 'Für alles, was zehn Jahre vertraulich bleiben muss, ist die Frist abgelaufen.'), sources: ['B5', 'B6'] },
          { id: 'B-3', text: 'Die Umstellung dauert fünf bis zehn Jahre und beginnt mit einem Inventar, nicht mit Kryptografie.', sources: ['B9', 'B10'] },
        ] },
      ],
      // the first three are the slide; the two behind them are a reserve that moves up when one is hidden
      synthesis: [
        { id: 'S-1', grounds: pad('Die Schwäche der Sprachmodelle behebt kein Update; die gefährdete Verschlüsselung wird durch neue Verfahren ersetzt.', 'Die Umstellung dauert fünf bis zehn Jahre.'), text: 'Das eine Risiko endet mit der Umstellung, das andere bleibt.', sources: ['A8', 'B6'] },
        { id: 'S-2', grounds: 'Eine Hintertür im Modell lässt sich nicht herausprüfen, und auch die Sicherheit der neuen Verfahren lässt sich nicht beweisen.', text: pad('In beiden Feldern muss man entscheiden, ohne den Beweis zu haben.', 'Wer auf ihn wartet, entscheidet auch.'), sources: ['A6', 'B7'] },
        { id: 'S-3', grounds: 'Die Hintertür wird heute eingebaut und später benutzt; Daten werden heute abgegriffen und später entschlüsselt.', text: 'Wer auf den sichtbaren Schaden wartet, kommt in beiden Feldern zu spät.', sources: ['A5', 'B5'] },
        { id: 'S-4', grounds: 'Beide verlangen als ersten Schritt ein Inventar: der eingesetzten Modelle hier, der eingesetzten Verfahren dort.', text: 'Es ist dieselbe Bestandsaufnahme: ein Inventar, nicht zwei.', sources: ['A9', 'B9'] },
        { id: 'S-5', grounds: 'Ein Angreifer braucht nur eine Lücke; die Umstellung der Verschlüsselung dauert fünf bis zehn Jahre.', text: 'Der Angriff ist schnell, die Verteidigung an das Tempo der Organisation gebunden.', sources: ['A2', 'B8'] },
      ],
    };
    const en = {
      headline: 'Who decides before the damage shows?',
      talks: [
        { talk: 'A', bullets: [
          { id: 'A-1', text: 'AI lowers the cost of an attack: one person does what used to take a team.', sources: ['A1', 'A2'] },
          { id: 'A-2', text: 'A correctly built model can be fooled, and a backdoor in the training data stays invisible for years.', sources: ['A3', 'A5', 'A6'] },
          { id: 'A-3', text: 'Where a decision cannot be undone, a person decides and carries the responsibility.', sources: ['A11'] },
        ] },
        { talk: 'B', bullets: [
          { id: 'B-1', text: 'A large enough quantum computer breaks today\'s key exchange and signatures.', sources: ['B2', 'B3'] },
          { id: 'B-2', text: 'Encrypted data is captured today and decrypted later: the damage is done now.', sources: ['B5', 'B6'] },
          { id: 'B-3', text: 'The migration takes five to ten years and begins with an inventory, not with cryptography.', sources: ['B9', 'B10'] },
        ] },
      ],
      synthesis: [
        { id: 'S-1', grounds: 'No update repairs the weakness of language models; the encryption at risk is replaced by new schemes.', text: 'One risk ends with the migration, the other stays.', sources: ['A8', 'B6'] },
        { id: 'S-2', grounds: 'A backdoor in a model cannot be tested out, and the security of the new schemes cannot be proven either.', text: 'In both fields one has to decide without having the proof.', sources: ['A6', 'B7'] },
        { id: 'S-3', grounds: 'The backdoor is built in today and used later; data is captured today and decrypted later.', text: 'Whoever waits for visible damage is too late in both fields.', sources: ['A5', 'B5'] },
        { id: 'S-4', grounds: 'Both ask for an inventory as the first step: of the models in use here, of the schemes in use there.', text: 'It is the same stocktaking: one inventory, not two.', sources: ['A9', 'B9'] },
        { id: 'S-5', grounds: 'An attacker needs only one gap; the migration of the encryption takes five to ten years.', text: 'The attack is fast, the defence is tied to the pace of the organisation.', sources: ['A2', 'B8'] },
      ],
    };
    if (want.includes('3')) {
      talks.push({ letter: 'C', session_id: '20261202-150000', title: 'Cloud', speakers: ['Carla Muster'], words: 3100, image_url: picture(130) });
      for (const v of [de, en]) v.talks.push({ talk: 'C', bullets: [1, 2, 3].map((i) => ({ id: `C-${i}`, text: v === de ? 'Wer seine Daten auslagert, lagert die Verantwortung dafür nicht aus.' : 'Outsourcing the data does not outsource the responsibility for it.', sources: [`C${i}`] })) });
    }
    if (want.includes('nohead') || want.includes('bare')) for (const v of [de, en]) v.headline = '';
    if (want.includes('bare')) for (const v of [de, en]) v.synthesis = [];
    return { ...base, status: 'ready', language: 'de', versions: { de, en }, talks };
  }

  let demoSlide = demoSynthesis();

  function hello() {
    lastAlarms = JSON.stringify(alarmsNow());
    handle({
      type: 'hello',
      state: stateNow(),
      segments: finals.slice(-200),
      partials: running && cur && cur.k > 0 ? [partialOf(cur)] : [],
      minutes: minutes.map((m) => ({ ...m, image_url: images.get(m.n)?.url || null, image_status: images.get(m.n)?.status || null })),
      bookmarks: [...bookmarks],
      images: [...images.values()].sort((a, b) => a.n - b.n),
      summary,
      synthesis: demoSlide,
      stage: stageNow(),
      voices: voices.map(voiceCopy),
      recording: recordingNow(),
    });
  }

  /** GET /api/stage/status: the last heartbeat and its age, or null. */
  function stageNow() {
    return stageHealth ? { ...stageHealth, age_s: Math.round((real - stageHealthAt) * 10) / 10 } : null;
  }

  function stopSession() {
    if (cur && cur.k > 0) {
      cur.end = t;
      pendingFinals.push({ seg: cur, at: 0, cut: true });
    }
    cur = null;
    for (const p of pendingFinals) {
      const text = p.cut ? `${streamingText(p.seg.words, p.seg.k)}.` : p.seg.text;
      pushFinal(finalOf(p.seg, text));
    }
    pendingFinals = [];
    closeMinutes(Math.floor(t / 60));
    running = false;
    session.stopped_wall = isoLocal(Date.now());
    handle({ type: 'session', event: 'stopped', session: { ...session } });
    stageOnStop();
  }

  // ---- start-up

  const DEFAULT_TITLE = 'Post-Quanten-Kryptografie: Was jetzt zu tun ist';

  if (forced.has('silence')) silentFor[1] = 14;
  if (forced.has('device')) silentFor[0] = silentFor[1] = 6;

  const DEFAULT_TALK = programme.talks.length ? programme.talks[0].key : null;
  const applyTalkStyle = () => {
    cfg.style = startStyle(programme.talks[0]); // a session from a talk starts in that talk's style
  };

  if (mode === 'running' || mode === 'stopped' || mode === 'disconnected') {
    const lead = prefillMin ? prefillMin * 60 + 24 : 0;
    applyTalkStyle();
    newSession(DEFAULT_TITLE, Date.now() - (lead / speed) * 1000, DEFAULT_TALK);
    if (prefillMin) prefill(lead);
    if (mode === 'stopped') {
      // Finish quietly before the first hello.
      if (cur) seq -= 1;
      cur = null;
      running = false;
      session.stopped_wall = isoLocal(Date.now());
      for (let n = closedUpTo + 1; n <= Math.floor(t / 60); n += 1) {
        minutes.push(minuteOf(n));
        closedUpTo = n;
      }
      if (stageOn) {
        // The talk is over: every picture has arrived, and so has the summary.
        renderJobs.length = 0;
        for (const m of minutes) {
          const im = imageState(m.n, willFail(m.n) ? 'failed' : 'done');
          if (im.status === 'done') tookImage(im);
        }
        if (summaryLangs.length) makeSummary(summaryLangs, true);
      }
    }
  }

  // The story stage has been reporting for a while (or, stale, has stopped doing so).
  if (stageMode !== 'off') heartbeat(stageMode === 'stale' ? 40 : 2);

  hello();
  stepLevels(0);
  emitTelemetry();
  if (running) emitStats();

  if (mode === 'disconnected') {
    paused = true;
    store.attempt = 3;
    setConn('reconnecting');
    setTimeout(() => {
      paused = false;
      hello();
    }, 12000);
  }

  if (mode === 'loading') {
    setTimeout(() => {
      ready = !forced.has('error');
      handle({ type: 'state', state: stateNow() });
    }, 6000);
    setTimeout(() => {
      if (!running && ready) {
        const before = cfg.style;
        applyTalkStyle();
        newSession(DEFAULT_TITLE, Date.now(), DEFAULT_TALK);
        handle({ type: 'session', event: 'started', session: { ...session } });
        if (cfg.style !== before) handle({ type: 'config', config: { ...cfg, speakers: [...cfg.speakers] } });
      }
    }, 10000);
  }

  let lastTick = performance.now();
  let ticks = 0;
  setInterval(() => {
    const now = performance.now();
    const dt = Math.min(0.5, (now - lastTick) / 1000);
    lastTick = now;
    real += dt;
    stepHeartbeat();
    if (paused) return;
    if (running) {
      t += dt * speed;
      stepSpeech();
      stepMinutes();
    }
    stepStage();
    stepLevels(dt);
    ticks += 1;
    if (ticks % 10 === 0) {
      if (running) emitStats();
      emitTelemetry();
    }
  }, 100);

  // Two demo tabs (operator + audience) share display settings, so the
  // "operator controls the projector" path can be tried without a backend.
  let channel = null;
  try {
    channel = new BroadcastChannel('livetx-demo');
    channel.onmessage = (msg) => {
      const data = msg.data || {};
      if (data.type === 'config') {
        Object.assign(cfg, data.config);
        handle({ type: 'config', config: { ...cfg } });
      } else if (data.type === 'summary_play') {
        if (!session) return;
        // this tab has placeholder narrations of its own: the one of that language and voice, else the sender's
        const own = data.language ? narrationOf(data.language, data.voice) : null;
        handle({ type: 'summary_play', action: data.action, session_id: session.id, language: data.language, voice: data.voice, audio_url: own ? own.url : data.audio_url });
      } else if (data.type === 'hide') {
        setHidden(data.n, data.hidden);
      }
    };
  } catch {
    channel = null;
  }

  function setHidden(n, hidden) {
    const im = images.get(n);
    if (!im || !im.url || !['done', 'hidden'].includes(im.status)) return null;
    im.status = hidden ? 'hidden' : 'done';
    handle({ type: 'minute_image', ...im });
    return { type: 'minute_image', ...im };
  }

  if (params.get('demo_play') === '1') {
    setTimeout(() => session && handle({ type: 'summary_play', action: 'play', session_id: session.id }), 2000);
  }

  // ---- REST

  function fail(status, detail) {
    const err = new Error(detail);
    err.status = status;
    return err;
  }

  async function post(path, body) {
    await new Promise((resolve) => setTimeout(resolve, 40));
    if (path === '/api/session/start') {
      // optionally from a talk of the programme: its speaker names and picture style apply, and its title unless one is given
      const talk = body.talk ? programme.talks.find((x) => x.key === String(body.talk)) : null;
      if (body.talk && !talk) throw fail(422, `unknown talk '${body.talk}'`);
      if (!ready) throw fail(409, 'Models are still loading');
      if (running) throw fail(409, 'A session is already running');
      const before = JSON.stringify(cfg);
      // the names sent with the start (what stands in the operator's fields) go before the talk's
      const names = Array.isArray(body.speakers) ? body.speakers.map((n, ch) => String(n).trim() || `Speaker ${ch + 1}`) : talk ? talk.names || talk.speakers : [];
      if (names.length) cfg.speakers = [...names, ...cfg.speakers.slice(names.length)].slice(0, 2);
      if (talk) Object.assign(cfg, { style: startStyle(talk), speakers_talk: talk.key });
      Object.assign(cfg, { audience_mode: 'live', next_title: '' }); // a talk begins: back to the transcript
      const title = (typeof body.title === 'string' ? body.title.trim() : '') || (talk ? talk.title : '');
      newSession(title, Date.now(), talk ? talk.key : null);
      handle({ type: 'session', event: 'started', session: { ...session } });
      if (JSON.stringify(cfg) !== before) {
        const config = { ...cfg, speakers: [...cfg.speakers] };
        handle({ type: 'config', config });
        if (channel) channel.postMessage({ type: 'config', config });
      }
      return { ...session };
    }
    if (path === '/api/session/stop') {
      if (!running) throw fail(409, 'No session is running');
      stopSession();
      return { ...session };
    }
    if (path === '/api/config') {
      const next = {};
      if ('language' in body) {
        if (!['de', 'en', 'auto'].includes(body.language)) throw fail(422, 'language must be de, en or auto');
        next.language = body.language;
      }
      if ('chunk_ms' in body) {
        if (![320, 560, 1120].includes(body.chunk_ms)) throw fail(422, 'chunk_ms must be 320, 560 or 1120');
        next.chunk_ms = body.chunk_ms;
      }
      if ('speakers' in body) {
        if (!Array.isArray(body.speakers) || body.speakers.length !== 2) throw fail(422, 'speakers must be two names');
        next.speakers = body.speakers.map((s) => String(s));
      }
      if ('speakers_talk' in body) {
        if (body.speakers_talk !== '' && !programme.talks.some((x) => x.key === body.speakers_talk)) throw fail(422, 'speakers_talk must be "" or the key of a talk of the programme');
        next.speakers_talk = body.speakers_talk;
      }
      if ('show_partials' in body) next.show_partials = !!body.show_partials;
      if ('theme' in body) {
        if (!['light', 'dark'].includes(body.theme)) throw fail(422, 'theme must be light or dark');
        next.theme = body.theme;
      }
      if ('audience_mode' in body) {
        if (!['live', 'story', 'standby', 'synthesis'].includes(body.audience_mode)) throw fail(422, 'audience_mode must be live, story, standby or synthesis');
        next.audience_mode = body.audience_mode;
      }
      if ('layout' in body) {
        if (!['strip', 'split'].includes(body.layout)) throw fail(422, 'layout must be strip or split');
        next.layout = body.layout;
      }
      if ('images' in body) {
        if (typeof body.images !== 'boolean') throw fail(422, 'images must be true or false');
        next.images = body.images;
      }
      for (const key of ['standby_title', 'next_title']) if (key in body) next[key] = String(body[key]).trim().slice(0, 120);
      if ('style' in body) {
        if (!programme.styles.some((x) => x.key === body.style)) throw fail(422, `style must be one of ${programme.styles.map((x) => x.key).join(', ')}`);
        next.style = body.style;
      }
      if ('voice' in body) {
        const id = String(body.voice || '');
        if (id && !voices.some((v) => v.id === id && v.status === 'ready')) throw fail(422, 'voice must be empty or the id of a ready voice');
        next.voice = id;
      }
      if ('synthesis_language' in body) {
        if (!['de', 'en'].includes(body.synthesis_language)) throw fail(422, 'synthesis_language must be de or en');
        next.synthesis_language = body.synthesis_language;
      }
      if ('display_language' in body) {
        if (!['', 'de', 'en'].includes(body.display_language)) throw fail(422, 'display_language must be "", de or en');
        next.display_language = body.display_language;
      }
      if ('mics' in body) {
        if (!Array.isArray(body.mics) || body.mics.length !== 2 || !body.mics.every((m) => typeof m === 'boolean')) throw fail(422, 'mics must be two of true/false');
        next.mics = [...body.mics];
      }
      Object.assign(cfg, next);
      const config = { ...cfg, speakers: [...cfg.speakers] };
      handle({ type: 'config', config });
      if (channel) channel.postMessage({ type: 'config', config });
      return config;
    }
    if (path === '/api/synthesis/line') {
      const lines = new Set(['H', ...demoSlide.versions.de.talks.flatMap((x) => x.bullets.map((b) => b.id)), ...demoSlide.versions.de.synthesis.map((x) => x.id)]);
      if (demoSlide.status !== 'ready' || !lines.has(body.line)) throw fail(404, `the slide has no line ${body.line}`);
      const hidden = new Set(demoSlide.hidden);
      if (body.hidden === false) hidden.delete(body.line);
      else hidden.add(body.line);
      demoSlide = { ...demoSlide, hidden: [...hidden].sort(), narrations: [], updated_wall: new Date().toISOString() };
      handle({ type: 'synthesis', synthesis: demoSlide });
      return demoSlide;
    }
    if (path === '/api/synthesis/request') {
      const made = demoSynthesis();
      demoSlide = { ...made, status: 'rendering', step: 'reading the talks', versions: {}, talks: [], language: null };
      handle({ type: 'synthesis', synthesis: demoSlide });
      setTimeout(() => {
        demoSlide = { ...made, status: 'ready', updated_wall: new Date().toISOString() };
        handle({ type: 'synthesis', synthesis: demoSlide });
      }, 2500);
      return demoSlide;
    }
    if (path === '/api/synthesis/narrate') {
      const lang = body.language;
      const voiceId = cfg.voice;
      if (demoSlide.status !== 'ready' || !demoSlide.versions[lang]) throw fail(409, `there is no slide in '${lang}' yet`);
      if (!voiceId) throw fail(409, 'no voice is selected for the narration');
      const of = demoSlide.id;
      setTimeout(() => { // the reading arrives after 4 s: a placeholder tone
        const v = voices.find((x) => x.id === voiceId && x.status === 'ready');
        if (!v || demoSlide.id !== of || demoSlide.status !== 'ready') return;
        const n = {
          language: lang,
          voice: voiceId,
          voice_name: v.name,
          marks: [{ part: 'headline', t: 0 }, { part: 'talk:A', t: 2 }, { part: 'talk:B', t: 5 }, { part: 'synthesis', t: 8 }],
          wall: isoLocal(Date.now()),
          url: tone(`synthesis:${of}:${lang}:${voiceId}`, 12, pitches.get(voiceId) * (lang === 'en' ? 1.5 : 1)),
        };
        demoSlide = { ...demoSlide, narrations: [...demoSlide.narrations.filter((x) => !(x.language === lang && x.voice === voiceId)), n] };
        handle({ type: 'synthesis', synthesis: demoSlide });
      }, 4000);
      return { type: 'synthesis_narration_request', id: of, language: lang, voice: voiceId };
    }
    if (path === '/api/synthesis/play') {
      if (!['play', 'stop'].includes(body.action)) throw fail(422, "action must be 'play' or 'stop'");
      let ev = { type: 'synthesis_play', action: body.action, id: demoSlide.id };
      if (body.action === 'play') {
        const n = demoSlide.narrations.find((x) => x.language === body.language && x.voice === cfg.voice);
        if (!n) throw fail(409, `the slide has not been read out in '${body.language}' in the selected voice yet`);
        ev = { ...ev, language: n.language, voice: n.voice, marks: n.marks, audio_url: n.url };
      }
      handle(ev);
      if (channel) channel.postMessage(ev);
      return ev;
    }
    const hide = /^\/api\/minutes\/(\d+)\/image\/hide$/.exec(path);
    if (hide) {
      const hidden = body.hidden === undefined ? true : body.hidden;
      if (typeof hidden !== 'boolean') throw fail(422, 'hidden must be true or false');
      const ev = setHidden(Number(hide[1]), hidden);
      if (!ev) throw fail(404, `no image for minute ${hide[1]}`);
      if (channel) channel.postMessage({ type: 'hide', n: Number(hide[1]), hidden });
      return ev;
    }
    if (path === '/api/summary/play') {
      if (!['play', 'stop'].includes(body.action)) throw fail(422, "action must be 'play' or 'stop'");
      if (!session) throw fail(404, 'no such session');
      let ev = { type: 'summary_play', action: body.action, session_id: session.id };
      if (body.action === 'play') {
        // with a language: that version in the selected voice; without: the newest narration
        const n = body.language ? narrationOf(body.language, cfg.voice) : narrations[narrations.length - 1];
        if (!n) throw fail(409, body.language ? `no ${body.language} narration in the selected voice` : 'no narration for this session yet');
        ev = { ...ev, language: n.language, voice: n.voice, audio_url: n.url };
      }
      handle(ev);
      if (channel) channel.postMessage(ev);
      return ev;
    }
    if (path === '/api/summary/narrate') {
      const lang = body.language;
      if (!session) throw fail(404, 'no such session');
      if (!cfg.voice) throw fail(409, 'no voice is selected');
      if (!(summary && summary.versions[lang])) throw fail(409, `there is no ${lang} summary for this session`);
      const ev = { type: 'narration_request', session_id: session.id, language: lang, voice: cfg.voice };
      handle(ev);
      narrate(lang, 600, 3400, true); // rendering after 0.6 s, there after 4 s
      return ev;
    }
    if (path === '/api/voices/record/start') {
      const ch = Number(body.channel);
      if (!Number.isInteger(ch) || ch < 0 || ch > 1) throw fail(422, 'channel must be 0 or 1');
      if (recording) throw fail(409, 'a recording is already running');
      if (forced.has('device')) throw fail(409, 'the audio device delivers nothing');
      recording = { channel: ch, at: real };
      handle(voicesEvent());
      return { recording: recordingNow() };
    }
    if (path === '/api/voices/record/stop') {
      if (!recording) throw fail(409, 'no recording is running');
      const took = real - recording.at;
      recording = null;
      handle(voicesEvent());
      if (body.consent !== true) throw fail(422, 'consent must be true');
      if (took < 6) throw fail(422, 'fewer than 6 s of speech');
      await sleep(900); // cutting, checking, transcribing
      const lang = ['de', 'en'].includes(body.language) ? body.language : null; // null: free speech
      const seconds = r2(Math.min(15, took - 0.4));
      const v = makeVoice({
        name: String(body.name || '').trim().slice(0, 60) || 'Unnamed voice',
        language: lang || 'de',
        seconds,
        speech_s: r2(seconds * 0.9),
        level_db: -19.3,
        match: lang ? 0.96 : null,
        transcript: lang ? READING[lang] : `${DE[0]} ${DE[1]}`,
      });
      handle(voicesEvent());
      deliverSamples(v.id);
      return voiceCopy(v);
    }
    if (path === '/api/voices/record/cancel') {
      recording = null;
      handle(voicesEvent());
      return { recording: null };
    }
    const keep = /^\/api\/voices\/([^/]+)\/keep$/.exec(path);
    if (keep) {
      const v = voices.find((x) => x.id === decodeURIComponent(keep[1]));
      if (!v) throw fail(404, 'no such voice');
      v.status = 'ready';
      handle(voicesEvent());
      return voiceCopy(v);
    }
    if (path === '/api/bookmark') {
      if (!running) throw fail(409, 'No session is running');
      const b = {
        id: bookmarks.length + 1,
        t: r2(t),
        wall: wall(t),
        label: typeof body.label === 'string' ? body.label.trim() : '',
      };
      bookmarks.push(b);
      handle({ type: 'bookmark', session_id: session.id, ...b });
      return b;
    }
    throw fail(404, `Not found: ${path}`);
  }

  /** PATCH and DELETE of a voice; everything else is a POST. */
  async function request(method, path, body) {
    if (method === 'POST') return post(path, body);
    await sleep(40);
    const m = /^\/api\/voices\/([^/]+)$/.exec(path);
    const del = method === 'DELETE' ? /^\/api\/sessions\/([^/]+)$/.exec(path) : null;
    if (del) {
      const i = pastSessions.findIndex((x) => x.id === decodeURIComponent(del[1]));
      if (session && session.id === decodeURIComponent(del[1])) throw fail(409, 'that session is running or still being closed; stop it first');
      if (i < 0) throw fail(404, 'no such session');
      pastSessions.splice(i, 1);
      return { deleted: del[1], session: session ? session.id : null };
    }
    const v = m ? voices.find((x) => x.id === decodeURIComponent(m[1])) : null;
    if (m && !v) throw fail(404, 'no such voice');
    if (v && method === 'PATCH') {
      const name = String(body.name || '').trim().slice(0, 60);
      if (!name) throw fail(422, 'name must not be empty');
      v.name = name;
      handle(voicesEvent());
      return voiceCopy(v);
    }
    if (v && method === 'DELETE') {
      voices.splice(voices.indexOf(v), 1);
      handle(voicesEvent());
      if (cfg.voice === v.id) {
        // a selected voice is unselected
        cfg.voice = '';
        const config = { ...cfg, speakers: [...cfg.speakers] };
        handle({ type: 'config', config });
        if (channel) channel.postMessage({ type: 'config', config });
      }
      return { deleted: v.id };
    }
    throw fail(404, `Not found: ${method} ${path}`);
  }

  /** POST /api/voices/upload: the file "travels" for a good second, is then
   *  processed and becomes a draft. Nothing of it is read. */
  function upload(path, file, onProgress) {
    let aborted = false;
    const gone = () => Object.assign(new Error('upload cancelled'), { aborted: true });
    const done = (async () => {
      const query = new URL(path, location.href).searchParams;
      const filename = query.get('filename') || (file && file.name) || '';
      for (let i = 1; i <= 10; i += 1) {
        await sleep(130);
        if (aborted) throw gone();
        if (onProgress) onProgress(i / 10);
      }
      await sleep(900); // cutting, checking, transcribing
      if (aborted) throw gone();
      if (query.get('consent') !== '1') throw fail(422, 'consent must be 1');
      const ext = filename.includes('.') ? filename.split('.').pop().toLowerCase() : '';
      if (!VOICE_LIMITS.extensions.includes(ext)) throw fail(415, `a .${ext || '?'} file cannot be used`);
      if (file && file.size < 20000) throw fail(422, 'fewer than 6 s of speech');
      const v = makeVoice({
        name: (query.get('name') || '').trim().slice(0, 60) || 'Unnamed voice',
        origin: 'upload',
        seconds: 15,
        speech_s: 13.9,
        level_db: -21,
        transcript: `${DE[2]} ${DE[3]}`,
      });
      handle(voicesEvent());
      deliverSamples(v.id);
      return voiceCopy(v);
    })();
    done.abort = () => {
      aborted = true;
    };
    return done;
  }

  async function get(path) {
    await new Promise((resolve) => setTimeout(resolve, 40));
    if (path === '/api/voices') return { voices: voices.map(voiceCopy), recording: recordingNow(), reading: { ...READING }, limits: { ...VOICE_LIMITS, extensions: [...VOICE_LIMITS.extensions] } };
    if (path === '/api/programme') return JSON.parse(JSON.stringify(programme));
    if (path === '/api/sessions') return [session, ...pastSessions].filter(Boolean).map((x) => ({ ...x }));
    if (path === '/api/stage/status') return stageNow();
    throw fail(404, `Not found: ${path}`);
  }

  function exportFile(fmt) {
    const name = `${session ? session.id : 'session'}.${fmt}`;
    let text;
    if (fmt === 'json') {
      text = JSON.stringify({ session, segments: finals, minutes, bookmarks }, null, 2);
    } else if (fmt === 'srt') {
      text = finals.map((f, i) => `${i + 1}\n${stamp(f.start, ',')} --> ${stamp(f.end, ',')}\n${f.speaker}: ${f.text}\n`).join('\n');
    } else if (fmt === 'vtt') {
      text = `WEBVTT\n\n${finals.map((f) => `${stamp(f.start, '.')} --> ${stamp(f.end, '.')}\n<v ${f.speaker}>${f.text}\n`).join('\n')}`;
    } else {
      const lines = [`# ${session?.title || 'Session'}`, ''];
      let who = null;
      for (const f of finals) {
        if (f.speaker !== who) {
          who = f.speaker;
          lines.push('', `**${who}** (${clock(f.start)})`, '');
        }
        lines.push(f.text);
      }
      text = lines.join('\n');
    }
    const types = { json: 'application/json', srt: 'application/x-subrip', vtt: 'text/vtt', md: 'text/markdown' };
    return { blob: new Blob([text], { type: `${types[fmt] || 'text/plain'};charset=utf-8` }), filename: name };
  }

  return { post, get, request, upload, exportFile };
}
