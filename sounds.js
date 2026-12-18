// Sound for MIT Krillion: short retro effects and light background music, all made in the browser with the Web
// Audio API (no audio files). Browsers allow sound only after the player clicks or types, so nothing plays before.
// Music and effects are on by default; the music plays on every screen from the first click or key.
// The sound button cycles: music and effects -> effects only -> off (remembered on this device).
(() => {
  const KEY = 'mitkrillion.sound.v2';                     // v2: music on by default everywhere
  const MODES = ['all', 'effects', 'off'];
  let mode = MODES.includes(localStorage.getItem(KEY)) ? localStorage.getItem(KEY) : 'all';
  let ctx = null, master = null, fx = null, musicBus = null;
  let musicWanted = false, musicTimer = null, nextBeat = 0, beat = 0;

  function audio() {
    if (ctx) return ctx;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    ctx = new AC();
    master = ctx.createGain(); master.gain.value = 0.9; master.connect(ctx.destination);
    fx = ctx.createGain(); fx.gain.value = 0.55; fx.connect(master);
    musicBus = ctx.createGain(); musicBus.gain.value = 0.0; musicBus.connect(master);
    return ctx;
  }
  function unlock() {
    const c = audio();
    if (c && c.state === 'suspended') c.resume();
    const hint = document.getElementById && document.getElementById('musicHint');
    if (hint) hint.hidden = true;                                   // the "music starts when you click" note goes
  }
  const freq = n => 440 * Math.pow(2, (n - 69) / 12);         // MIDI note -> Hz

  // One note: wave, MIDI note, start (seconds from now), length, volume, into a bus; optional pitch slide.
  function note(bus, type, midi, at, length, volume, slideTo) {
    const c = audio(); if (!c) return;
    const t = c.currentTime + at;
    const osc = c.createOscillator(), gain = c.createGain();
    osc.type = type;
    osc.frequency.setValueAtTime(freq(midi), t);
    if (slideTo) osc.frequency.exponentialRampToValueAtTime(freq(slideTo), t + length);
    gain.gain.setValueAtTime(0.0001, t);
    gain.gain.exponentialRampToValueAtTime(volume, t + 0.012);
    gain.gain.exponentialRampToValueAtTime(0.0001, t + length);
    osc.connect(gain); gain.connect(bus);
    osc.start(t); osc.stop(t + length + 0.05);
  }
  function noise(at, length, volume) {                       // a short burst, for confetti
    const c = audio(); if (!c) return;
    const buffer = c.createBuffer(1, Math.floor(c.sampleRate * length), c.sampleRate);
    const data = buffer.getChannelData(0);
    for (let i = 0; i < data.length; i++) data[i] = (Math.random() * 2 - 1) * (1 - i / data.length);
    const src = c.createBufferSource(), gain = c.createGain(), filter = c.createBiquadFilter();
    filter.type = 'highpass'; filter.frequency.value = 3000;
    src.buffer = buffer; gain.gain.value = volume;
    src.connect(filter); filter.connect(gain); gain.connect(fx);
    src.start(c.currentTime + at);
  }
  const effects = () => mode !== 'off' && audio();
  // While an effect plays, the music steps back.
  function duck(seconds) {
    if (!ctx || !musicWanted) return;
    const t = ctx.currentTime;
    musicBus.gain.cancelScheduledValues(t);
    musicBus.gain.setTargetAtTime(0.35, t, 0.03);
    musicBus.gain.setTargetAtTime(1, t + seconds, 0.3);
  }

  // ---- effects ---------------------------------------------------------------------------------------------------
  const Sound = {
    unlock,
    // A right answer: the rarer the tier, the longer and brighter the run (Brass Rat adds sparkles).
    correct(points) {
      if (!effects()) return;
      const steps = points >= 100 ? 6 : points >= 85 ? 5 : points >= 60 ? 4 : points >= 30 ? 3 : 2;
      const run = [72, 76, 79, 84, 88, 91];                  // C major, climbing
      run.slice(0, steps).forEach((n, i) => note(fx, 'square', n, i * 0.075, 0.16, 0.16));
      note(fx, 'triangle', run[steps - 1] - 12, steps * 0.075, 0.45, 0.22);
      if (points >= 100) [96, 100, 103, 108].forEach((n, i) => note(fx, 'sine', n, 0.5 + i * 0.06, 0.25, 0.08));
      duck(0.8);
    },
    // Not right: a soft low "bonk", never harsh.
    wrong() {
      if (!effects()) return;
      note(fx, 'square', 52, 0, 0.12, 0.10, 47);
      note(fx, 'triangle', 45, 0.1, 0.22, 0.18, 40);
      duck(0.4);
    },
    // Sent to be checked: a quiet two-note blip.
    pending() {
      if (!effects()) return;
      note(fx, 'sine', 81, 0, 0.08, 0.08);
      note(fx, 'sine', 88, 0.07, 0.10, 0.07);
    },
    // A check came back wrong while the player was busy: quieter than a miss.
    softWrong() {
      if (!effects()) return;
      note(fx, 'triangle', 57, 0, 0.14, 0.08, 52);
    },
    // The clock ran out with nothing.
    timeout() {
      if (!effects()) return;
      [67, 64, 60].forEach((n, i) => note(fx, 'triangle', n, i * 0.16, 0.22, 0.16));
      duck(0.6);
    },
    // The last five seconds.
    tick(seconds) {
      if (!effects()) return;
      note(fx, 'sine', seconds <= 2 ? 88 : 84, 0, 0.05, 0.05);
    },
    // The results screen: a fanfare that grows with the score.
    celebrate(total) {
      if (!effects()) return;
      const big = total >= 450;
      const line = big ? [60, 64, 67, 72, 76, 79, 84] : [60, 64, 67, 72];
      line.forEach((n, i) => note(fx, 'square', n, i * 0.09, 0.18, 0.12));
      const end = line.length * 0.09;
      [72, 76, 79].forEach(n => note(fx, 'triangle', n, end, 0.9, 0.12));
      note(fx, 'triangle', 48, end, 0.9, 0.2);
      duck(1.6);
    },
    // Number one today: a longer fanfare with confetti pops.
    first() {
      if (!effects()) return;
      [72, 72, 72, 76, 79, 84].forEach((n, i) => note(fx, 'square', n, 0.4 + i * (i < 3 ? 0.11 : 0.09), 0.18, 0.13));
      [84, 88, 91, 96].forEach(n => note(fx, 'triangle', n, 1.05, 1.2, 0.09));
      note(fx, 'triangle', 48, 1.05, 1.2, 0.22);
      [0.95, 1.1, 1.3, 1.5].forEach(t => noise(t, 0.25, 0.12));
      duck(2.5);
    },
    // Top five: a small cheer.
    cheer() {
      if (!effects()) return;
      [79, 84, 88].forEach((n, i) => note(fx, 'square', n, 0.3 + i * 0.08, 0.14, 0.1));
      noise(0.55, 0.2, 0.08);
    },

    // ---- music ---------------------------------------------------------------------------------------------------
    // A light loop: C - Am - F - G, a soft bass on the beat and a gentle arpeggio, quietly in the background.
    music(on) {
      musicWanted = Boolean(on) && mode === 'all';
      if (!musicWanted) {
        if (ctx) musicBus.gain.setTargetAtTime(0.0, ctx.currentTime, 0.25);
        if (musicTimer) { clearInterval(musicTimer); musicTimer = null; }
        return;
      }
      const c = audio(); if (!c || musicTimer) return;
      musicBus.gain.setTargetAtTime(1, c.currentTime, 0.5);
      nextBeat = c.currentTime + 0.1;
      musicTimer = setInterval(schedule, 50);
    },
    mode: () => mode,
    // True once the browser lets the page make sound (after the first click or key).
    running: () => Boolean(ctx && ctx.state === 'running'),
    cycle() {
      mode = MODES[(MODES.indexOf(mode) + 1) % MODES.length];
      try { localStorage.setItem(KEY, mode); } catch {}
      const wanted = musicWanted || (mode === 'all' && Sound.inGame);
      Sound.music(wanted && mode === 'all');
      if (mode !== 'off') { unlock(); Sound.pending(); }
      return mode;
    },
    inGame: false,
  };

  const CHORDS = [[48, 60, 64, 67, 72], [45, 57, 60, 64, 69], [41, 53, 57, 60, 65], [43, 55, 59, 62, 67]];
  const MUSIC_VOLUME = 0.09, EIGHTH = 60 / 92 / 2;             // 92 beats a minute; loud enough for laptop speakers
  const ARP = [1, 2, 3, 4, 3, 2, 3, 1];
  function schedule() {
    if (!ctx || !musicWanted) return;
    while (nextBeat < ctx.currentTime + 0.25) {
      const bar = Math.floor(beat / 8) % CHORDS.length, step = beat % 8, chord = CHORDS[bar];
      const at = nextBeat - ctx.currentTime;
      // The bass sits an octave up (laptop speakers barely play below ~100 Hz); the arpeggio is a triangle, which
      // carries on small speakers where a pure sine wave fades out.
      if (step % 4 === 0) note(musicBus, 'triangle', chord[0] + (step === 4 ? 12 : 0), at, EIGHTH * 3, MUSIC_VOLUME * 1.6);
      note(musicBus, 'triangle', chord[ARP[step]] + 12, at, EIGHTH * 0.9, MUSIC_VOLUME);
      if (step === 0 && bar % 2 === 0) note(musicBus, 'sine', chord[4] + 12, at, EIGHTH * 6, MUSIC_VOLUME * 0.6);
      nextBeat += EIGHTH;
      beat++;
    }
  }
  // Quiet when the tab is hidden; back when it returns.
  document.addEventListener('visibilitychange', () => {
    if (!ctx) return;
    if (document.hidden) ctx.suspend(); else if (mode !== 'off') ctx.resume();
  });
  // The first click or key anywhere allows sound.
  ['pointerdown', 'keydown'].forEach(type => document.addEventListener(type, unlock, { once: true, capture: true }));
  window.Sound = Sound;
})();
