(async () => {
  const card = document.getElementById('gameCard');
  const dialog = document.getElementById('howDialog');
  const hud = document.getElementById('hud');
  const storageKey = 'mitkrillion-v3';
  const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
  const date = new Date(`${today}T12:00:00Z`);
  const dayNumber = Math.floor(date.getTime() / 86400000);
  const displayDate = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric' }).format(date);
  let state;
  try { state = JSON.parse(localStorage.getItem(storageKey)); } catch { state = null; }
  // The player's display name and a random id, remembered across days (no account).
  const playerKey = 'mitkrillion-player';
  let player;
  try { player = JSON.parse(localStorage.getItem(playerKey)); } catch { player = null; }
  if (!player || typeof player.id !== 'string' || !/^[A-Za-z0-9-]{8,64}$/.test(player.id)) {
    const id = (typeof crypto !== 'undefined' && crypto.randomUUID) ? crypto.randomUUID()
      : Array.from({ length: 4 }, () => Math.random().toString(36).slice(2, 10)).join('-');
    player = { id, name: player && player.name || '' };
  }
  function savePlayer() { try { localStorage.setItem(playerKey, JSON.stringify(player)); } catch {} }
  function cleanName(value) { return value.replace(/[^\p{L}\p{N} .'’_-]/gu, '').replace(/\s+/g, ' ').trim().slice(0, 20); }
  savePlayer();
  function validPack(candidate) { return candidate && candidate.date === today && typeof candidate.id === 'string' && candidate.rounds === 7; }
  // The server keeps the prompts and answers: the page gets each prompt when its round starts, the
  // server checks each answer and keeps the score, and the answer lists arrive after the game.
  let pack = null;
  card.innerHTML = '<div class="loading-pack">PREPARING TODAY’S CHALLENGE…</div>';
  try {
    const response = await fetch('/api/daily', { cache: 'no-store' });
    const candidate = response.ok ? await response.json() : null;
    pack = validPack(candidate) ? candidate : null;
  } catch { /* shown below */ }
  if (!pack) {
    card.innerHTML = '<div class="loading-pack">CAN’T REACH THE GAME SERVER RIGHT NOW.<br><button class="help-link" id="retryLoad">TRY AGAIN</button></div>';
    document.getElementById('retryLoad').onclick = () => location.reload();
    return;
  }
  let questions = Array.from({ length: pack.rounds }, () => null);  // the full questions arrive after the game
  let answersLoaded = false;
  if (!state || state.day !== today || state.packId !== pack.id || !Array.isArray(state.results)) {
    state = { day: today, packId: pack.id, status: 'ready', results: [], endAt: null, prompt: null };
  }
  try { localStorage.setItem(storageKey, JSON.stringify(state)); } catch {}
  function post(body) {
    return { method: 'POST', headers: { 'Content-Type': 'application/json' },
             body: JSON.stringify(Object.assign({ date: today, packId: pack.id, playerId: player.id }, body)) };
  }
  // A round as the browser keeps it: pending while an answer typed in it is still being checked on the server.
  function toResult(r) { return { answer: r.answer, points: r.points, timedOut: r.timedOut, pending: Boolean(r.pending), checks: r.checks || [] }; }
  // The server's record of this player's game wins over what this browser remembered.
  function adopt(view) {
    state.checks = (view.current && view.current.checks) || [];
    state.results = view.rounds.map(toResult);
    if (view.finished) {
      if (!['traveling', 'feedback'].includes(state.status) || state.results.length < 7) state.status = 'finished';
    } else if (view.current) {
      state.prompt = view.current.prompt;
      state.roundEnd = Date.now() + view.current.secondsLeft * 1000;
      state.status = Date.now() < state.roundEnd - 25000 ? 'preview' : 'playing';
      state.endAt = state.status === 'preview' ? state.roundEnd - 25000 : state.roundEnd;
    } else if (!state.results.length) state.status = 'ready';
    else if (!['traveling', 'feedback'].includes(state.status)) state.status = 'feedback';
    save();
  }
  async function syncGame() {
    try {
      const view = await (await fetch('/api/game?player=' + encodeURIComponent(player.id), { cache: 'no-store' })).json();
      if (view && view.ok && Array.isArray(view.rounds)) adopt(view);
    } catch { /* keep what this browser remembered */ }
  }
  await syncGame();
  let ticker;
  let filter = 'all';
  let suggesting = false;  // the open round shows player suggestions instead of the answer list
  let openRound = -1;
  function save() { try { localStorage.setItem(storageKey, JSON.stringify(state)); } catch {} }
  function escapeHtml(value) { const node = document.createElement('span'); node.textContent = String(value); return node.innerHTML; }
  const trustedHosts = ['en.wikipedia.org', 'mitadmissions.org', 'mit.edu', 'www.wikidata.org', 'query.wikidata.org'];
  function safeLink(value) { try { const url = new URL(value); return url.protocol === 'https:' && (trustedHosts.includes(url.hostname) || url.hostname.endsWith('.mit.edu')) ? url.href.replace(/&/g, '&amp;').replace(/"/g, '&quot;') : ''; } catch { return ''; } }
  // Distance tracks points; a timeout adds no distance.
  function travelFor(result) { return result.points * 4; }
  function travelDuration(points) {
    return points >= 100 ? 1800 : points >= 85 ? 1950 : points >= 60 ? 2150 : points >= 30 ? 2350 : points > 0 ? 2550 : 1100;
  }
  // Tiers climb from the most common answers (fewest points) to the rarest (the Brass Rat).
  // Rename tiers here only; the keys are used for colours in styles.css.
  const TIERS = [
    {min: 100, name: 'BRASS RAT', key: 'brass', text: 'The rarest answer on the list. One for the history books.'},
    {min: 85, name: 'SENIOR', key: 'hack', text: 'A deep cut. Very few people find that one.'},
    {min: 60, name: 'JUNIOR', key: 'ihtfp', text: 'Off the beaten path. Nice work.'},
    {min: 30, name: 'SOPHOMORE', key: 'pset', text: 'A step past the obvious.'},
    {min: 1, name: 'FROSH', key: 'gir', text: 'One of the most common answers.'},
  ];
  function tier(points) {
    return TIERS.find(t => points >= t.min) || {name:'TIME’S UP', key:'none', text:'The clock beat you to it.'};
  }
  function updateHud() {
    const total = state.results.reduce((sum, r) => sum + r.points, 0);
    const current = state.results.at(-1);
    const showingAnswer = state.status === 'traveling' || state.status === 'feedback';
    document.body.dataset.tier = showingAnswer && current ? tier(current.points).key : 'none';
    document.body.style.setProperty('--travel-duration', `${travelDuration(current?.points || 0)}ms`);
    hud.hidden = state.status === 'ready' || state.status === 'finished';
    const traveled = state.results.reduce((sum, result) => sum + travelFor(result), 0);
    document.getElementById('hudPoints').textContent = traveled.toLocaleString();
    const progress = Math.min(Math.max(total / 700, 0), 1);
    document.body.style.setProperty('--campus-zoom', (1 + progress * 1.65).toFixed(3));
    document.body.style.setProperty('--beaver-path-y', `${(625 - progress * 145).toFixed(1)}px`);
    document.body.style.setProperty('--beaver-path-scale', (1 - progress * 0.72).toFixed(3));
    document.body.style.setProperty('--crowd-opacity', Math.min(1, Math.max(0, (progress - 0.35) / 0.45)).toFixed(3));
    const places = ['THE PATH TO KILLIAN COURT', 'ENTERING KILLIAN COURT', 'ACROSS THE LAWN', 'CLOSER TO THE DOME', 'THE COURT AHEAD', 'NEARING THE STEPS', 'ALMOST AT THE STEPS', 'THE GREAT DOME STEPS'];
    document.getElementById('journeyLabel').textContent = places[Math.min(Math.floor(progress * 7), 7)];
    document.getElementById('hudScore').textContent = total;
    document.getElementById('hudPrompt').textContent = `PROMPT ${Math.min(state.results.length + ((state.status === 'feedback' || state.status === 'traveling') ? 0 : 1), 7)} OF 7`;
    document.getElementById('hudDots').innerHTML = questions.map((_, i) => `<span class="${i < state.results.length ? 'done' : i === state.results.length ? 'current' : ''}"></span>`).join('');
    document.body.dataset.stage = state.status;
    document.body.style.setProperty('--progress', String(Math.min(total / 700, 1)));
  }
  let busy = false;
  function showProblem(message, retry) {
    clearInterval(ticker);
    card.innerHTML = `<div class="loading-pack">${escapeHtml(message || 'Can’t reach the game server right now.')}<br><button class="help-link" id="retryButton">TRY AGAIN</button></div>`;
    document.getElementById('retryButton').onclick = retry;
  }
  async function startQuestion() {
    if (busy) return;
    busy = true;
    let reply = null;
    try { reply = await (await fetch('/api/round/start', post({ index: state.results.length }))).json(); } catch { /* below */ }
    busy = false;
    if (reply && reply.ok) { adopt(reply); render(); return; }
    if (reply) { await syncGame(); if (state.status !== 'ready' && state.status !== 'feedback') { render(); return; } }
    showProblem(reply && reply.message, () => { render(); startQuestion(); });
  }
  // Sound (sounds.js): effects for each answer, light music during the rounds, a fanfare at the end.
  const sound = window.Sound || { correct() {}, wrong() {}, pending() {}, softWrong() {}, timeout() {}, tick() {}, celebrate() {}, first() {}, cheer() {}, music() {}, mode: () => 'off', cycle: () => 'off' };
  const soundButton = document.getElementById('soundButton');
  function showSoundMode() {
    if (!soundButton) return;
    const m = sound.mode();
    soundButton.textContent = m === 'all' ? '♫' : m === 'effects' ? '♪' : '✕';
    if (soundButton.classList) soundButton.classList.toggle('off', m === 'off');
    if (soundButton.setAttribute) soundButton.setAttribute('aria-label', m === 'all' ? 'Sound: music and effects on (tap to change)' : m === 'effects' ? 'Sound: effects only (tap to change)' : 'Sound off (tap to change)');
  }
  if (soundButton) soundButton.onclick = () => { sound.cycle(); showSoundMode(); };
  showSoundMode();
  function startClock() { state.status = 'playing'; state.endAt = state.roundEnd; save(); render(); }
  // Every answer gets a reply at once: on the list, known, or "pending" (checked on the server in the background while
  // the clock keeps running; the player can keep guessing or move on). moveOn ends the round now.
  async function submit(answer, timedOut = false, moveOn = false) {
    if (state.status !== 'playing' || busy) return;
    busy = true;
    const say = text => { const line = document.getElementById('answerMessage'); if (line) line.textContent = text; };
    let reply = null;
    try { reply = await (await fetch(moveOn ? '/api/round/next' : '/api/round/answer', post({ index: state.results.length, text: answer.trim().slice(0, 100), timedOut, name: player.name }))).json(); }
    catch { /* below */ }
    busy = false;
    if (!reply) { say(timedOut ? 'Can’t reach the game server. Retrying…' : 'Can’t reach the game server. Submit again.'); return; }
    if (!reply.ok) { say(reply.message || 'Something went wrong. Try again.'); return; }
    if (reply.status === 'pending') sound.pending();
    else if (reply.status === 'miss') sound.wrong();
    if (reply.status === 'miss' || reply.status === 'pending') {
      state.checks = (reply.current && reply.current.checks) || state.checks || [];
      showChecks();
      const input = document.getElementById('answer');
      if (reply.status === 'pending') { input.value = ''; input.focus(); watch(); }
      if (reply.suggestion) {
        input.value = reply.suggestion;
        say(`Did you mean “${reply.suggestion}”? Submit again to confirm, or edit.`);
      } else if (reply.status === 'miss') { say(reply.hint || 'We couldn’t confirm that answer. Try another one.'); input.select(); }
      else say('');
      return;
    }
    clearInterval(ticker);
    if (reply.status === 'stale') { adopt(reply); render(); return; }
    state.checks = [];
    state.results = reply.rounds.map(toResult);
    const won = state.results.at(-1);
    if (won && won.points) sound.correct(won.points); else if (!(won && won.pending)) sound.timeout();
    state.prompt = null;
    state.status = 'traveling'; state.endAt = Date.now() + travelDuration(state.results.at(-1).points); save(); render();
    if (reply.pending) watch();
  }
  // What happened to the answers typed this round that were not on the list, shown quietly under the input.
  function showChecks() {
    const line = document.getElementById('checksLine');
    const button = document.getElementById('moveOn');
    const checks = state.checks || [];
    if (line) line.innerHTML = checks.map(c => `<span class="check-${c.state}">${c.state === 'pending' ? '⋯' : c.state === 'accepted' || c.state === 'hit' ? '✓' : c.state === 'unresolved' ? '?' : '✗'} “${escapeHtml(c.text)}”${c.state === 'pending' ? ' checking' : c.state === 'unresolved' ? ' couldn’t be checked' : ''}</span>`).join(' ');
    if (button) button.hidden = !checks.some(c => c.state === 'pending');
  }
  // While any answer is being checked, ask the server: every half second during a round (a check that comes back
  // right ends the round, so it should show at once), every 1.5 seconds on the other screens.
  let watcher = null, watchTicks = 0, asking = false;
  function watch() {
    if (watcher) return;
    watcher = setInterval(async () => {
      watchTicks++;
      if (asking || (state.status !== 'playing' && watchTicks % 3)) return;
      asking = true;
      let view = null;
      try { view = await (await fetch('/api/game?player=' + encodeURIComponent(player.id), { cache: 'no-store' })).json(); } catch { asking = false; return; }
      asking = false;
      if (!view || !view.ok || !Array.isArray(view.rounds)) return;
      const before = JSON.stringify(state.results);
      const roundEnded = view.rounds.length > state.results.length && state.status === 'playing';
      const wasRejected = (state.checks || []).filter(c => c.state === 'rejected').length;
      const totalBefore = state.results.reduce((sum, r) => sum + r.points, 0);
      state.results = view.rounds.map(toResult);
      state.checks = (view.current && view.current.checks) || [];
      if (!view.pending) { clearInterval(watcher); watcher = null; }
      if (roundEnded) {                         // an answer typed this round was just accepted: the round ends
        sound.correct(state.results.at(-1).points);
        clearInterval(ticker); state.prompt = null; state.checks = [];
        state.status = 'traveling'; state.endAt = Date.now() + travelDuration(state.results.at(-1).points); save(); render();
        return;
      }
      save();
      if (state.status === 'playing' && (state.checks || []).filter(c => c.state === 'rejected').length > wasRejected) sound.softWrong();
      if (state.results.reduce((sum, r) => sum + r.points, 0) > totalBefore && state.status !== 'playing') sound.correct(10);
      if (state.status === 'playing') showChecks();
      else if (JSON.stringify(state.results) !== before && (state.status === 'feedback' || state.status === 'finished')) render();
    }, 500);
  }
  const nameDock = document.getElementById('nameDock');
  nameDock.onsubmit = event => {
    event.preventDefault();
    const name = cleanName(document.getElementById('playerName').value);
    if (name) { player.name = name; savePlayer(); render(); }
  };
  function render() {
    clearInterval(ticker); updateHud();
    sound.inGame = true;                       // music on every screen (it starts with the first click)
    sound.music(true);
    nameDock.hidden = !(state.status === 'ready' && !player.name);
    document.getElementById('sideBoard').hidden = !(state.status === 'ready' || state.status === 'finished');
    const total = state.results.reduce((sum, result) => sum + result.points, 0);
    if (state.status === 'ready') {
      const named = Boolean(player.name);
      card.innerHTML = `<div class="title-screen"><div class="game-title">MIT KRILLION</div><div class="subtitle">THE DAILY CHALLENGE</div><p>7 prompts · 25 seconds each · rarer answers score more</p>${named
        ? `<p class="player-line">PLAYING AS <strong>${escapeHtml(player.name)}</strong> <button class="help-link inline-link" id="changeName">CHANGE</button></p><button class="primary-button start-button" id="startButton">BEGIN THE CHALLENGE →</button>`
        : '<p class="player-line">ENTER YOUR NAME BELOW TO BEGIN ↓</p>'}<button class="help-link" id="introHelp">HOW TO PLAY</button>${sound.mode() === 'all' && !(sound.running && sound.running()) ? '<p class="music-hint" id="musicHint">♫ Music starts when you click or type</p>' : ''}<div class="edition">${displayDate.toUpperCase()} · ${pack.kind === 'mit-sourced' ? 'MIT-SOURCED EDITION' : 'STARTER EDITION'}</div></div>`;
      if (named) {
        document.getElementById('startButton').onclick = startQuestion;
        document.getElementById('changeName').onclick = () => { player.name = ''; savePlayer(); render(); };
      }
      document.getElementById('introHelp').onclick = () => dialog.showModal();
      loadLeaderboard();
    } else if (state.status === 'preview' || state.status === 'playing') {
      if (Date.now() >= state.endAt) { if (state.status === 'preview') startClock(); else submit('', true); return; }
      const playing = state.status === 'playing';
      card.innerHTML = `<div class="question-screen"><div class="prompt-card"><div class="prompt-number">PROMPT ${state.results.length + 1} OF 7</div><h1>${escapeHtml(state.prompt || '')}</h1><p class="hint">▼ &nbsp; rarer answers score more &nbsp; ▼</p></div>${playing ? `<div class="answer-dock"><p class="answer-message" id="answerMessage" role="status"></p><form id="answerForm"><div class="timer" id="timer">25</div><div class="input-wrap"><label class="sr-only" for="answer">Your answer</label><input id="answer" placeholder="type one answer..." autocomplete="off" maxlength="100" required><div class="timer-track"><span id="timerBar"></span></div></div><button class="dive-button" type="submit">SUBMIT</button></form><p class="answer-checks" id="checksLine" aria-live="polite"></p><button class="help-link move-on" id="moveOn" type="button" hidden>MOVE ON → (answers being checked still count)</button></div>` : `<div class="preview-note">get ready · the clock starts in <span id="previewTimer">3</span></div>`}</div>`;
      if (playing) {
        const input = document.getElementById('answer'); input.focus();
        input.addEventListener('input', () => { document.getElementById('answerMessage').textContent = ''; });
        document.getElementById('answerForm').onsubmit = event => { event.preventDefault(); if (Date.now() >= state.endAt) submit('', true); else if (input.value.trim()) submit(input.value); };
        document.getElementById('moveOn').onclick = () => submit('', false, true);
        showChecks();
        if ((state.checks || []).some(c => c.state === 'pending')) watch();
      }
      let lastTick = null;
      const tick = () => {
        const seconds = Math.max(0, Math.ceil((state.endAt - Date.now()) / 1000));
        if (playing && seconds <= 5 && seconds > 0 && seconds !== lastTick) { lastTick = seconds; sound.tick(seconds); }
        if (playing) { document.getElementById('timer').textContent = seconds; document.getElementById('timerBar').style.width = `${Math.max(0, (state.endAt - Date.now()) / 25000 * 100)}%`; }
        else document.getElementById('previewTimer').textContent = seconds;
        if (!seconds) { if (playing) submit('', true); else startClock(); }
      };
      ticker = setInterval(tick, 250);
    } else if (state.status === 'traveling') {
      if (Date.now() >= state.endAt) { state.status = 'feedback'; state.endAt = null; save(); render(); return; }
      const result = state.results.at(-1); const rank = tier(result.points);
      card.innerHTML = `<div class="travel-message travel-${rank.key}"><span class="travel-rank">${rank.name}</span><strong>${result.points ? 'WALKING TOWARD THE DOME →' : 'NO GROUND GAINED THIS ROUND'}</strong>${result.points ? `<span>+${result.points} PTS · +${travelFor(result)} STEPS</span>` : ''}</div>`;
      ticker = setInterval(() => { if (Date.now() >= state.endAt) { clearInterval(ticker); state.status = 'feedback'; state.endAt = null; save(); render(); } }, 100);
    } else if (state.status === 'feedback') {
      const result = state.results.at(-1); const rank = tier(result.points);
      const level = ({none: 0, gir: 1, pset: 2, ihtfp: 3, hack: 4, brass: 5})[rank.key];
      const symbol = ({none: '○', gir: '●', pset: '◆', ihtfp: '✳', hack: '⌘', brass: '✦'})[rank.key];
      const checking = result.pending ? `<p class="checking-note">${result.points ? 'Provisional: an earlier answer' : 'Your answer'} is still being checked. Points update when it’s done; keep going.</p>` : '';
      card.innerHTML = `<div class="feedback-screen tier-${rank.key}"><div class="feedback-kicker">${result.pending ? 'CHECKING YOUR ANSWER' : result.points ? 'ANSWER RANK' : 'ROUND COMPLETE'}</div><div class="tier-symbol">${symbol}</div><h1>${rank.name}</h1><div class="tier-meter" aria-label="${level} of 5 rarity levels">${Array.from({length: 5}, (_, i) => `<i class="${i < level ? 'lit' : ''}"></i>`).join('')}</div><div class="feedback-answer">${result.timedOut ? (result.pending ? (result.checks || []).filter(c => c.state === 'pending').map(c => `“${escapeHtml(c.text)}” ⋯`).join(' ') : '—') : `“${escapeHtml(result.answer)}”`}</div><div class="points">+${result.points} PTS <span class="steps-earned">· ${travelFor(result)} STEPS</span></div><p>${result.pending ? '' : rank.text}</p>${checking}<button class="primary-button next-button" id="nextButton">${state.results.length === 7 ? 'SEE RESULTS' : 'CONTINUE →'}</button></div>`;
      document.getElementById('nextButton').onclick = () => { if (state.results.length === 7) { state.status = 'finished'; save(); render(); } else startQuestion(); };
    } else {
      renderResults(total);
    }
  }
  let fanfared = false;
  function renderResults(total) {
    if (!fanfared) { fanfared = true; sound.celebrate(total); }
    const colors = {brass:'#ffcb5b',hack:'#a77eff',ihtfp:'#ff5a79',pset:'#4bd9f3',gir:'#a4b7d2',none:'#4b5d78'};
    card.innerHTML = `<div class="result-screen"><div class="results-header"><span class="results-logo">MIT KRILLION</span><span>CHALLENGE COMPLETE · ${displayDate.toUpperCase()}</span><button class="method-help" id="methodHelp" aria-label="How scoring works" aria-expanded="false">?</button></div><div class="result-score-row"><div class="result-total">${total}<small> / 700</small></div>${state.results.some(r => r.pending) ? '<p class="checking-note" id="provisionalNote">Provisional: some answers are still being checked. The score updates on its own.</p>' : ''}<div class="your-rank" id="yourRank"></div></div><div class="results-caption">YOUR SCORE · ${pack.kind === 'mit-sourced' ? 'MIT-SOURCED ANSWERS' : 'STARTER ANSWER BANK'}</div><p class="score-method" id="scoreMethod" hidden>${pack.kind === 'mit-sourced' ? 'The most common answers score least. Commonness comes from how often MIT students write about each answer and, as people play, from players’ answers; open a round to see the measure behind each answer.' : 'Starter answers use editorial estimates; the live sources were unavailable.'}</p><div class="result-section-title">THE CROWD <span>HOW TODAY’S PLAYERS SCORED</span></div><div class="rank-panel" id="rankPanel"><p class="rank-note">Loading today’s scores…</p></div><div class="result-section-title">THE LOG <span>7 PROMPTS · RARER = MORE POINTS</span></div><div class="score-chart">${state.results.map((r, i) => { const rank=tier(r.points); return `<div class="chart-column"><div class="chart-line" style="height:${Math.max(r.points, 3)}%;--tier-color:${colors[rank.key]}"><span>◆</span></div><small>${i+1}</small></div>`; }).join('')}</div>${player.token ? '' : profileSection()}<div class="result-section-title">THE ANSWERS <span>TAP A ROUND TO EXPLORE</span></div><div class="answer-list" id="answerList"></div><button class="primary-button share-button" id="shareButton">SHARE YOUR SCORE ↗</button><p class="edition">NEW CHALLENGE AT MIDNIGHT ET</p>${player.token ? profileSection(true) : ''}</div>`;
    const help = document.getElementById('methodHelp');
    help.onclick = () => { const note = document.getElementById('scoreMethod'); note.hidden = !note.hidden; help.setAttribute('aria-expanded', String(!note.hidden)); help.classList.toggle('active', !note.hidden); };
    if (answersLoaded) renderAnswerList();
    else {
      document.getElementById('answerList').innerHTML = '<p class="rank-note">Loading the answers…</p>';
      loadAnswers().then(() => { if (document.getElementById('answerList')) renderAnswerList(); });
    }
    loadRanking(total);
    renderProfile();
    document.getElementById('shareButton').onclick = async () => {
      const squares = state.results.map(r => r.points >= 100 ? '🟨' : r.points >= 85 ? '🟪' : r.points >= 60 ? '🟥' : r.points >= 30 ? '🟦' : r.points ? '⬜' : '◼️').join('');
      const shareText = `MIT Krillion · ${today}\n${total}/700\n${squares}\n${location.href.split('#')[0]}`;
      try { await navigator.clipboard.writeText(shareText); document.getElementById('shareButton').textContent = 'COPIED ✓'; } catch { if (navigator.share) { try { await navigator.share({ text: shareText }); } catch {} } else { window.prompt('Copy your score:', shareText); } }
    };
  }
  // Players who already added themselves find their profile folded up at the bottom of the page.
  function profileSection(folded) {
    const panel = '<div class="profile-panel" id="profilePanel"></div>';
    return folded
      ? `<details class="profile-fold"><summary>YOUR PROFILE <span>EDIT OR DELETE</span></summary>${panel}</details>`
      : `<div class="result-section-title">ADD YOURSELF <span>OPTIONAL · VERIFIED WITH YOUR MIT EMAIL</span></div>${panel}`;
  }
  // Where this score sits among everyone who finished today's pack. Scores are sent once, without identity.
  async function loadAnswers() {
    try {
      const full = await (await fetch('/api/answers?player=' + encodeURIComponent(player.id), { cache: 'no-store' })).json();
      if (full && full.id === pack.id && Array.isArray(full.questions)) { questions = full.questions; answersLoaded = true; }
    } catch { /* the list says so */ }
    if (!answersLoaded && document.getElementById('answerList')) document.getElementById('answerList').innerHTML = '<p class="rank-note">Could not load the answers. Reload to try again.</p>';
  }
  async function loadRanking(total) {
    const panel = () => document.getElementById('rankPanel');
    loadLeaderboard(total);
    try {
      const data = await (await fetch('/api/scores', { cache: 'no-store' })).json();
      if (panel()) panel().innerHTML = rankChart(data && data.packId === pack.id ? data.scores : {}, total, data && data.count);
    } catch {
      if (panel()) panel().innerHTML = rankChart({}, total, 0);
    }
  }
  // Today's leaderboard in the side panel, with this player's row and rank. It never shows an error:
  // without the server it shows the anonymous board alone.
  const ANONYMOUS_BOARD = [['Anonymous Beaver', 330], ['Anonymous Engineer', 295], ['Anonymous Hacker', 270], ['Anonymous Frosh', 245], ['Anonymous Tool', 225]];
  function offlineBoard(total) {
    const rows = ANONYMOUS_BOARD.map(([name, score]) => ({ name, score, you: false }));
    if (total != null) rows.push({ name: player.name || 'You', score: total, you: true });
    rows.sort((a, b) => b.score - a.score || (a.you ? 1 : 0) - (b.you ? 1 : 0));
    rows.forEach((row, i) => { row.rank = i && row.score === rows[i - 1].score ? rows[i - 1].rank : i + 1; });
    return { top: rows.slice(0, 5), you: rows.find(r => r.you) || null, players: rows.length };
  }
  // Tap a name on the leaderboard to see what that player chose to share when they added themselves.
  const ROLE_NAMES = { undergrad: 'Undergrad', grad: 'Grad student', alum: 'Alum', staff: 'Staff', faculty: 'Faculty' };
  const SOCIAL_NAMES = { linkedin: 'LinkedIn', instagram: 'Instagram', github: 'GitHub', website: 'Website' };
  let boardProfiles = [];
  function socialLink(value) {
    try { const url = new URL(value); return url.protocol === 'https:' ? url.href.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '%3C') : ''; } catch { return ''; }
  }
  function openPlayer(row) {
    const p = row.profile, box = document.getElementById('playerDialog');
    if (!p || !box) return;
    const facts = [ROLE_NAMES[p.role], p.course && `Course ${p.course}`, p.year && `Class of ${p.year}`, p.dorm].filter(Boolean);
    const links = Object.entries(p.socials || {}).map(([k, v]) => [SOCIAL_NAMES[k] || k, socialLink(v)]).filter(([, href]) => href);
    document.getElementById('playerCard').innerHTML = `<h2>${escapeHtml(p.name || row.name)}</h2>`
      + `<p class="player-rank">#${row.rank} TODAY · ${row.score} / 700</p>`
      + (facts.length ? `<p class="player-facts">${facts.map(escapeHtml).join(' · ')}</p>` : '')
      + ((p.clubs || []).length ? `<div class="player-label">CLUBS</div><ul class="player-clubs">${p.clubs.map(c => `<li>${escapeHtml(c)}</li>`).join('')}</ul>` : '')
      + (links.length ? `<div class="player-label">LINKS</div><p class="player-links">${links.map(([label, href]) => `<a href="${href}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)} ↗</a>`).join('')}</p>` : '');
    box.showModal();
  }
  async function loadLeaderboard(total) {
    let data = null;
    try {
      const reply = await (await fetch('/api/leaderboard?player=' + encodeURIComponent(player.id), { cache: 'no-store' })).json();
      if (reply && reply.packId === pack.id && Array.isArray(reply.top)) data = reply;
    } catch { /* fall back quietly */ }
    data = data || offlineBoard(state.status === 'finished' ? total : null);
    const rows = data.top.slice(0, 10);  // only the top players; your own rank shows on the results page
    const list = document.getElementById('boardList');
    boardProfiles = rows;
    if (list) {
      list.innerHTML = rows.map((r, i) => {
        const name = `${escapeHtml(r.name)}${r.you ? ' <small>(YOU)</small>' : ''}${r.badge ? `<em class="board-info">${escapeHtml(r.badge)}</em>` : ''}`;
        return `<li class="${r.you ? 'board-you' : ''}"><span class="board-rank">${r.rank}</span>${r.profile
          ? `<button class="board-name board-link" data-player="${i}" aria-label="See ${escapeHtml(r.name)}’s profile">${name}</button>`
          : `<span class="board-name">${name}</span>`}<span class="board-score"${r.provisional ? ' title="Provisional: answers still being checked"' : ''}>${r.score}${r.provisional ? '*' : ''}</span></li>`;
      }).join('');
      list.querySelectorAll('[data-player]').forEach(button => button.onclick = () => openPlayer(boardProfiles[Number(button.dataset.player)]));
    }
    const rank = document.getElementById('yourRank');
    if (rank && data.you) showRank(rank, data.you.rank);
  }
  // Your place today, by your score. #1: a beaver crawls in, throws confetti and sits down next to the
  // number. #2–5: a beaver crawls in, gives a thumbs up and crawls away. Each plays once per visit.
  let celebrated = false, beaverSeated = false;
  // Preview on your own machine only: http://localhost:8000/?rank=2 shows the #2 celebration.
  const previewRank = /^(localhost|127\.0\.0\.1)$/.test(location.hostname || '') && Number(((location.search || '').match(/[?&]rank=(\d+)/) || [])[1]);
  function showRank(element, place) {
    if (previewRank > 0) place = previewRank;
    element.setAttribute && element.setAttribute('aria-label', `You are number ${place} today`);
    const seated = beaverSeated ? ' seated' : '';
    element.innerHTML = `${place === 1 ? `<img class="rank-beaver${seated}" id="rankBeaver" src="assets/beaver.svg" alt="">` : ''}<strong>#${place}</strong>`;
    if (celebrated || place > 5) return;
    celebrated = true;
    if (place === 1) firstPlace(); else thumbsUp();
  }
  function reducedMotion() { return typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches; }
  function thumbsUp() {
    sound.cheer();
    if (reducedMotion() || !document.body.appendChild) return;
    const crawler = document.createElement('div');
    crawler.className = 'beaver-crawler';
    crawler.setAttribute && crawler.setAttribute('aria-hidden', 'true');
    crawler.innerHTML = '<img class="crawl" src="assets/beaver.svg" alt=""><img class="thumbs" src="assets/beaver-thumbs.svg" alt="">';
    document.body.appendChild(crawler);
    setTimeout(() => crawler.remove(), 5000);
  }
  function firstPlace() {
    sound.first();
    const seat = document.getElementById('rankBeaver');
    const sit = () => { beaverSeated = true; const now = document.getElementById('rankBeaver'); if (now) now.className = 'rank-beaver seated'; };
    const spot = seat.getBoundingClientRect && seat.getBoundingClientRect();
    if (!spot || !spot.width || reducedMotion() || !document.body.appendChild) { sit(); confetti(); return; }
    // The crawler runs along the score line from off screen to the seat beside the number.
    const runner = document.createElement('div');
    runner.className = 'beaver-runner';
    runner.setAttribute('aria-hidden', 'true');
    runner.style.cssText = `top:${spot.top}px;left:${spot.left}px;width:${spot.width}px;height:${spot.height}px`;
    runner.innerHTML = '<img class="crawl" src="assets/beaver.svg" alt=""><img class="throw" src="assets/beaver-thumbs.svg" alt="">';
    document.body.appendChild(runner);
    const crawl = runner.animate([{ transform: `translateX(${-(spot.left + spot.width + 40)}px)` }, { transform: 'translateX(0)' }],
                                 { duration: 1900, easing: 'cubic-bezier(.3,.1,.4,1)', fill: 'forwards' });
    crawl.onfinish = () => {
      runner.classList.add('throwing');                                  // paw up: spotlight, and the confetti flies
      spotlight(spot);
      confetti(spot.left + spot.width * 0.85, spot.top + spot.height * 0.15);
      setTimeout(() => { runner.remove(); sit(); }, 750);
    };
  }
  // Darkens the page except a pool of light around the beaver and the rank, with a beam from above.
  function spotlight(spot) {
    const rank = document.getElementById('yourRank');
    const box = rank && rank.getBoundingClientRect ? rank.getBoundingClientRect() : spot;
    const left = Math.min(spot.left, box.left), right = Math.max(spot.left + spot.width, box.right);
    const top = Math.min(spot.top, box.top), bottom = Math.max(spot.top + spot.height, box.bottom);
    const light = document.createElement('div');
    light.className = 'spotlight';
    light.setAttribute('aria-hidden', 'true');
    light.style.cssText = `--x:${((left + right) / 2).toFixed(0)}px;--y:${((top + bottom) / 2).toFixed(0)}px;--rx:${((right - left) / 2 + 46).toFixed(0)}px;--ry:${((bottom - top) / 2 + 40).toFixed(0)}px`;
    document.body.appendChild(light);
    setTimeout(() => light.remove(), 3200);
  }
  // Confetti: thrown up from a point (x, y) and falling, or, without one, raining from the top.
  function confetti(x, y) {
    if (reducedMotion()) return;
    const colors = ['#ffe8b5', '#ff4b88', '#45d6f1', '#a77eff', '#ffffff', '#ff8a5b'];
    const thrown = typeof x === 'number';
    const layer = document.createElement('div');
    layer.className = 'rank-confetti';
    layer.setAttribute && layer.setAttribute('aria-hidden', 'true');
    layer.innerHTML = Array.from({ length: 90 }, (_, i) => {
      const size = 6 + Math.round(Math.random() * 6), spin = 360 + Math.random() * 720;
      const look = `width:${size}px;height:${Math.round(size * 1.6)}px;background:${colors[i % colors.length]};--spin:${spin.toFixed(0)}deg`;
      if (thrown) {
        const angle = (-90 + (Math.random() - 0.5) * 140) * Math.PI / 180, speed = 120 + Math.random() * 260;
        const dx = Math.cos(angle) * speed, up = Math.sin(angle) * speed;
        return `<i class="thrown" style="left:${x.toFixed(0)}px;top:${y.toFixed(0)}px;${look};animation-delay:${(Math.random() * 0.15).toFixed(2)}s;animation-duration:${(2.2 + Math.random() * 1.4).toFixed(2)}s;--dx:${dx.toFixed(0)}px;--up:${up.toFixed(0)}px;--dx2:${(dx * 1.6).toFixed(0)}px"></i>`;
      }
      const left = Math.random() * 100, drift = (Math.random() - 0.5) * 220;
      return `<i style="left:${left.toFixed(1)}%;${look};animation-delay:${(Math.random() * 0.9).toFixed(2)}s;animation-duration:${(2.4 + Math.random() * 1.8).toFixed(2)}s;--drift:${drift.toFixed(0)}px"></i>`;
    }).join('');
    if (!document.body.appendChild) return;
    document.body.appendChild(layer);
    setTimeout(() => layer.remove(), 5000);
  }
  // ---- Add yourself: verified with an @mit.edu email; everything optional and deletable ----
  let profileStep = 'intro', profileEmail = '', profileMessage = '', profileData = null, profileOptions = null, deleting = false;
  async function profileCall(path, method = 'GET', body) {
    const headers = { 'Content-Type': 'application/json' };
    if (player.token) headers.Authorization = 'Bearer ' + player.token;
    const response = await fetch(path, { method, headers, cache: 'no-store', body: body ? JSON.stringify(body) : undefined });
    return response.json();
  }
  async function renderProfile() {
    const panel = document.getElementById('profilePanel');
    if (!panel || pack.kind !== 'mit-sourced') { if (panel) panel.innerHTML = '<p class="rank-note">Adding yourself works with the live daily pack.</p>'; return; }
    if (player.token && profileStep === 'intro') {
      try {
        const reply = await profileCall('/api/profile');
        if (reply.ok) { profileData = reply.profile; profileStep = profileData ? 'saved' : 'form'; }
        else { delete player.token; savePlayer(); }
      } catch { /* show the intro */ }
    }
    if ((profileStep === 'form') && !profileOptions) {
      try { profileOptions = await (await fetch('/api/profile/options', { cache: 'no-store' })).json(); } catch { profileOptions = {}; }
    }
    const message = profileMessage ? `<p class="suggest-message" role="status">${escapeHtml(profileMessage)}</p>` : '';
    const p = profileData || { name: player.name, clubs: [], socials: {} };
    if (profileStep === 'intro') {
      panel.innerHTML = `<p class="suggest-intro">Put your course, class year and dorm next to your name on the leaderboard, and help Course 6 beat Course 18. Your clubs help improve the answer lists. Nothing is taken from other sites; you choose what to add, and you can delete it any time. <a href="privacy.html" target="_blank" rel="noopener">Privacy</a></p><form class="suggest-form" id="emailForm"><input id="profileEmail" type="email" autocomplete="email" placeholder="you@mit.edu" required><button type="submit">SEND CODE</button></form>${message}`;
      document.getElementById('emailForm').onsubmit = async event => {
        event.preventDefault();
        profileEmail = document.getElementById('profileEmail').value.trim();
        try { const reply = await profileCall('/api/profile/start', 'POST', { email: profileEmail }); profileMessage = reply.message; if (reply.ok) profileStep = 'code'; }
        catch { profileMessage = 'Could not send the code. Try again in a moment.'; }
        renderProfile();
      };
    } else if (profileStep === 'code') {
      panel.innerHTML = `<form class="suggest-form" id="codeForm"><input id="profileCode" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="6-digit code" required><button type="submit">VERIFY</button></form>${message}<button class="help-link inline-link" id="restartEmail">USE A DIFFERENT EMAIL</button>`;
      document.getElementById('restartEmail').onclick = () => { profileStep = 'intro'; profileMessage = ''; renderProfile(); };
      document.getElementById('codeForm').onsubmit = async event => {
        event.preventDefault();
        try {
          const reply = await profileCall('/api/profile/verify', 'POST', { email: profileEmail, code: document.getElementById('profileCode').value, playerId: player.id });
          profileMessage = reply.ok ? '' : reply.message;
          if (reply.ok) { player.token = reply.token; savePlayer(); profileData = reply.profile; profileStep = profileData ? 'saved' : 'form'; }
        } catch { profileMessage = 'Could not check the code. Try again in a moment.'; }
        renderProfile();
      };
    } else if (profileStep === 'form') {
      const o = profileOptions || {};
      const list = (id, values) => `<datalist id="${id}">${(values || []).map(v => `<option value="${escapeHtml(v)}"></option>`).join('')}</datalist>`;
      const clubs = (p.clubs || []).slice();
      panel.innerHTML = `<form class="profile-form" id="profileForm">
        <label>NAME ON THE LEADERBOARD<input id="pfName" maxlength="20" value="${escapeHtml(p.name || player.name || '')}" required></label>
        <div class="profile-row"><label>I AM<select id="pfRole">${(o.roles || ['undergrad', 'grad', 'alum', 'staff', 'faculty', 'other']).map(r => `<option ${p.role === r ? 'selected' : ''}>${r}</option>`).join('')}</select></label>
        <label>CLASS YEAR<input id="pfYear" inputmode="numeric" maxlength="4" placeholder="2027" value="${p.year || ''}"></label></div>
        <label>COURSE<input id="pfCourse" list="courseList" maxlength="40" placeholder="6-3" value="${escapeHtml(p.course || '')}"></label>${list('courseList', o.courses)}
        <label>DORM OR LIVING GROUP<input id="pfDorm" list="dormList" maxlength="60" value="${escapeHtml(p.dorm || '')}"></label>${list('dormList', o.dorms)}
        <label>CLUBS<span class="club-row"><input id="pfClub" list="clubList" maxlength="60" placeholder="add a club"><button type="button" id="addClub">ADD</button></span></label>${list('clubList', o.clubs)}
        <div class="club-chips" id="clubChips"></div>
        <details class="profile-socials"><summary>SOCIAL LINKS (OPTIONAL)</summary>
          ${['linkedin', 'instagram', 'github', 'website'].map(k => `<label>${k.toUpperCase()}<input id="pf_${k}" maxlength="200" value="${escapeHtml((p.socials || {})[k] || '')}"></label>`).join('')}
          <label class="check"><input type="checkbox" id="pfShowSocials" ${p.showSocials ? 'checked' : ''}> Show my links on my profile</label></details>
        <label class="check"><input type="checkbox" id="pfAnswer" ${p.canBeAnswer ? 'checked' : ''}> I’m happy to be an answer in a future question about my clubs, dorm, course or class year (for example “Name a member of the Logarhythms”)</label>
        <label class="check consent"><input type="checkbox" id="pfConsent" required> I agree that MIT Krillion keeps what I enter here and shows my name, course, year, dorm and clubs to anyone who taps my name on the leaderboard (my links only if I tick “show” above), and uses club counts to improve answer lists. I can edit or delete it any time.</label>
        <button class="primary-button" type="submit">SAVE</button></form>${message}`;
      const chips = () => {
        document.getElementById('clubChips').innerHTML = clubs.map((c, i) => `<span>${escapeHtml(c)}<button type="button" data-chip="${i}" aria-label="Remove ${escapeHtml(c)}">×</button></span>`).join('');
        document.getElementById('clubChips').querySelectorAll('[data-chip]').forEach(b => b.onclick = () => { clubs.splice(Number(b.dataset.chip), 1); chips(); });
      };
      chips();
      document.getElementById('addClub').onclick = () => { const input = document.getElementById('pfClub'); const club = input.value.trim(); if (club && !clubs.includes(club) && clubs.length < 20) { clubs.push(club); chips(); } input.value = ''; };
      document.getElementById('profileForm').onsubmit = async event => {
        event.preventDefault();
        const value = id => document.getElementById(id).value;
        const profile = { name: value('pfName'), role: value('pfRole'), year: value('pfYear'), course: value('pfCourse'), dorm: value('pfDorm'), clubs,
          socials: Object.fromEntries(['linkedin', 'instagram', 'github', 'website'].map(k => [k, value('pf_' + k)])),
          showSocials: document.getElementById('pfShowSocials').checked, canBeAnswer: document.getElementById('pfAnswer').checked,
          consent: document.getElementById('pfConsent').checked };
        try {
          const reply = await profileCall('/api/profile', 'POST', { profile, playerId: player.id });
          profileMessage = reply.message || '';
          if (reply.ok) { profileData = reply.profile; profileStep = 'saved'; player.name = reply.profile.name; savePlayer(); loadLeaderboard(); }
        } catch { profileMessage = 'Could not save. Try again in a moment.'; }
        renderProfile();
      };
    } else {
      const bits = [p.course && `Course ${p.course}`, p.year && `Class of ${p.year}`, p.dorm].filter(Boolean).map(escapeHtml).join(' · ');
      panel.innerHTML = `<p class="suggest-intro">You’re on MIT Krillion as <strong>${escapeHtml(p.name || '')}</strong>${bits ? ` · ${bits}` : ''}${(p.clubs || []).length ? `<br>Clubs: ${p.clubs.map(escapeHtml).join(', ')}` : ''}</p>${(p.consentVersion || 1) < 2 ? `<p class="suggest-intro">Your dorm and clubs are hidden from other players: you added yourself before profiles could be opened from the leaderboard. <button class="help-link inline-link" id="showMore">SHOW MY DORM AND CLUBS</button></p>` : ''}<div class="profile-actions"><button class="filter" id="editProfile">EDIT</button><button class="filter delete" id="deleteProfile">${deleting ? 'CONFIRM: DELETE EVERYTHING' : 'DELETE MY DATA'}</button></div>${message}`;
      document.getElementById('editProfile').onclick = () => { profileStep = 'form'; profileMessage = ''; deleting = false; renderProfile(); };
      const showMore = document.getElementById('showMore');
      if (showMore) showMore.onclick = async () => {
        if (!window.confirm('Show your name, course, year, dorm and clubs to anyone who taps your name on the leaderboard? (Links only if you ticked “show”.) You can edit or delete any time.')) return;
        try {
          const reply = await profileCall('/api/profile', 'POST', { profile: Object.assign({}, p, { consent: true }), playerId: player.id });
          profileMessage = reply.message || '';
          if (reply.ok) { profileData = reply.profile; loadLeaderboard(); }
        } catch { profileMessage = 'Could not save. Try again in a moment.'; }
        renderProfile();
      };
      document.getElementById('deleteProfile').onclick = async () => {
        if (!deleting) { deleting = true; renderProfile(); return; }
        try {
          const reply = await profileCall('/api/profile', 'DELETE');
          profileMessage = reply.message || '';
          if (reply.ok) { delete player.token; savePlayer(); profileData = null; profileStep = 'intro'; deleting = false; loadLeaderboard(); }
        } catch { profileMessage = 'Could not delete right now. Try again in a moment.'; }
        renderProfile();
      };
    }
  }
  function rankChart(scores, total, finished) {
    const rows = Object.entries(scores || {}).map(([score, count]) => [Number(score), Number(count)]).filter(([score, count]) => count > 0 && score >= 0);
    const counted = finished > 0;  // the server already holds this game
    if (!counted) rows.push([total, 1]);
    const players = rows.reduce((sum, [, count]) => sum + count, 0);
    const others = players - 1;
    const below = rows.reduce((sum, [score, count]) => sum + (score < total ? count : 0), 0);
    const tied = Math.max(rows.reduce((sum, [score, count]) => sum + (score === total ? count : 0), 0) - 1, 0);
    const percent = others > 0 ? Math.min(100, Math.round(100 * (below + tied / 2) / others)) : null;
    // A smoothed curve of everyone's totals (wider smoothing while few have played).
    const width = 700, height = 150, left = 10, top = 12;
    const spread = players < 10 ? 45 : players < 50 ? 32 : 22;
    const xs = Array.from({ length: 141 }, (_, i) => i * 5);
    const ys = xs.map(x => rows.reduce((sum, [score, count]) => sum + count * Math.exp(-((x - score) ** 2) / (2 * spread * spread)), 0));
    const peak = Math.max(...ys) || 1;
    const px = x => left + x / 700 * width, py = y => top + height - y / peak * height;
    const line = xs.map((x, i) => `${i ? 'L' : 'M'}${px(x).toFixed(1)},${py(ys[i]).toFixed(1)}`).join(' ');
    const area = `${line} L${px(700)},${top + height} L${px(0)},${top + height} Z`;
    const at = Math.min(Math.max(total, 0), 700);
    const youY = py(ys[Math.round(at / 5)]);
    const ticks = [0, 100, 200, 300, 400, 500, 600, 700].filter(t => Math.abs(t - at) > 30);
    const svg = `<svg class="rank-chart" viewBox="0 0 720 196" role="img" aria-label="Distribution of today's scores, with yours marked at ${total}">
      <defs><linearGradient id="crowdFill" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="#45d6f1" stop-opacity=".38"/><stop offset="1" stop-color="#45d6f1" stop-opacity=".02"/></linearGradient></defs>
      <path d="${area}" fill="url(#crowdFill)"/><path d="${line}" class="crowd-line"/>
      <line x1="${left}" x2="${left + width}" y1="${top + height}" y2="${top + height}" class="crowd-axis"/>
      ${ticks.map(t => `<line x1="${px(t)}" x2="${px(t)}" y1="${top + height}" y2="${top + height + 5}" class="crowd-axis"/><text x="${px(t)}" y="${top + height + 22}" class="crowd-tick">${t}</text>`).join('')}
      <line x1="${px(at)}" x2="${px(at)}" y1="${youY}" y2="${top + height}" class="crowd-you-line"/><circle cx="${px(at)}" cy="${youY}" r="5" class="crowd-you-dot"/>
      <text x="${px(at)}" y="${top + height + 22}" class="crowd-you">YOU</text></svg>`;
    const caption = percent === null ? 'CHECK BACK SOON TO SEE HOW YOU RANK'
      : finished >= 20 ? `BETTER THAN ${percent}% OF TODAY’S PLAYERS · ${Number(finished).toLocaleString()} PLAYED`
      : `BETTER THAN ${percent}% OF PLAYERS`;
    return `${svg}<p class="rank-caption">${caption}</p>`;
  }
  function renderAnswerList() {
    const list = document.getElementById('answerList');
    if (!answersLoaded) return;
    list.innerHTML = questions.map((q, i) => {
      const result = state.results[i]; const rank = tier(result.points); const expanded = openRound === i;
      const filters = [{key:'all',name:'ALL'}, ...TIERS.map(t => ({key: t.key, name: t.name}))];
      const options = q.answers.filter(([,points]) => filter === 'all' || tier(points).key === filter);
      return `<div class="answer-round"><button class="round-toggle" data-round="${i}" aria-expanded="${expanded}"><span class="round-index">${i+1}</span><span class="round-info"><span class="round-prompt">${escapeHtml(q.prompt)}</span><span class="round-answer tier-${rank.key}">${result.answer ? escapeHtml(result.answer) : '—'}</span></span><span class="round-points tier-${rank.key}">${result.points} &nbsp; ${expanded ? '−' : '+'}</span></button>${expanded ? `<div class="round-details"><div class="filter-row">${filters.map(f => `<button data-filter="${f.key}" class="filter tier-${f.key} ${!suggesting && filter === f.key ? 'active' : ''}">${f.name} ${f.key === 'all' ? q.answers.length : q.answers.filter(([,points])=>tier(points).key === f.key).length}</button>`).join('')}${pack.kind === 'mit-sourced' ? `<button data-suggest="${i}" class="filter suggest-toggle ${suggesting ? 'active' : ''}" aria-label="Suggest a missing answer or vote on suggestions" title="Suggest a missing answer">+</button>` : ''}</div>${suggesting ? '<div class="suggest-panel" id="suggestPanel"><p class="rank-note">Loading suggestions…</p></div>' : `<div class="answer-options">${options.length ? options.map(([aliases,points,meta]) => `<div><span class="tier-${tier(points).key}">◆</span><span>${meta && safeLink(meta.url) ? `<a href="${safeLink(meta.url)}" target="_blank" rel="noopener">${escapeHtml(aliases[0])} ↗</a>` : escapeHtml(aliases[0])}${meta ? `<small>${meta.detail ? escapeHtml(meta.detail) : meta.method === 'catalog-baseline' ? `${escapeHtml(meta.title || '')} · provisional catalog-order estimate` : meta.method === 'editorial' ? 'Editorial familiarity estimate' : meta.views == null ? 'Familiarity data unavailable' : `${Number(meta.views).toLocaleString()} Wikipedia views over 60 days`}</small>` : ''}</span><strong class="tier-${tier(points).key}">+${points}</strong></div>`).join('') : '<p>No answers in this tier for this prompt.</p>'}</div>`}<p class="curated-note">${q.scoring ? escapeHtml(q.scoring) : 'Scores are curated estimates, not live player counts.'} ${q.source && safeLink(q.source.url) ? `<a href="${safeLink(q.source.url)}" target="_blank" rel="noopener">View answer source ↗</a>` : ''}</p>${(q.alsoAccepted || []).length ? `<p class="curated-note also-accepted">Also accepted today (checked by the answer judge): ${q.alsoAccepted.map(([name, points]) => `<span class="tier-${tier(points).key}">${escapeHtml(name)} +${points}</span>`).join(', ')}</p>` : ''}${q.coverage ? `<p class="curated-note">${escapeHtml(q.coverage)}</p>` : ''}</div>` : ''}</div>`;
    }).join('');
    list.querySelectorAll('[data-round]').forEach(button => button.onclick = () => { const i = Number(button.dataset.round); openRound = openRound === i ? -1 : i; filter = 'all'; suggesting = false; renderAnswerList(); });
    list.querySelectorAll('[data-filter]').forEach(button => button.onclick = () => { filter = button.dataset.filter; suggesting = false; renderAnswerList(); });
    list.querySelectorAll('[data-suggest]').forEach(button => button.onclick = () => { suggesting = !suggesting; renderAnswerList(); });
    if (suggesting && openRound >= 0) loadSuggestions(openRound);
  }
  // Player suggestions for a question: suggest a missing answer, vote on others' (after finishing).
  async function communityCall(url, body) {
    const response = await fetch(url, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign({ date: today, packId: pack.id, playerId: player.id }, body)) } : { cache: 'no-store' });
    return response.json();
  }
  async function loadSuggestions(index, message = '') {
    let data;
    try { data = await communityCall(`/api/suggestions?index=${index}&player=${encodeURIComponent(player.id)}`); }
    catch { data = { suggestions: [], minUpvotes: 3 }; }
    renderSuggestions(index, data, message);
  }
  function renderSuggestions(index, data, message) {
    const panel = document.getElementById('suggestPanel');
    if (!panel || openRound !== index || !suggesting) return;
    const rows = data.suggestions || [];
    const need = data.minUpvotes || 3;
    panel.innerHTML = `<p class="suggest-intro">Missing an answer? Suggest it, or vote on what other players suggested. Answers with ${need} upvotes join the list at the end of the day.</p>`
      + `<form class="suggest-form" id="suggestForm"><input id="suggestInput" maxlength="60" autocomplete="off" placeholder="suggest an answer" required><button type="submit">ADD +</button></form>`
      + `<p class="suggest-message" id="suggestMessage" role="status">${escapeHtml(message || '')}</p>`
      + `<ul class="suggest-list">${rows.length ? rows.map(r => `<li><span class="suggest-text">${escapeHtml(r.text)}${r.mine ? ' <small>(YOURS)</small>' : ''}</span><span class="suggest-count" title="${r.up} up · ${r.down} down">${r.up}/${need} ▲${r.down ? ` · ${r.down} ▼` : ''}</span><button class="vote ${r.vote === 1 ? 'on' : ''}" data-vote="${r.id}:1" ${r.mine ? 'disabled' : ''} aria-label="Upvote ${escapeHtml(r.text)}">▲</button><button class="vote down ${r.vote === -1 ? 'on' : ''}" data-vote="${r.id}:-1" ${r.mine ? 'disabled' : ''} aria-label="Downvote ${escapeHtml(r.text)}">▼</button></li>`).join('') : '<li class="suggest-empty">No suggestions yet. Be the first.</li>'}</ul>`;
    document.getElementById('suggestForm').onsubmit = async event => {
      event.preventDefault();
      const text = document.getElementById('suggestInput').value.trim();
      if (!text) return;
      try { const reply = await communityCall('/api/suggest', { index, text }); renderSuggestions(index, reply.suggestions ? reply : data, reply.message); }
      catch { renderSuggestions(index, data, 'Could not save that. Try again in a moment.'); }
    };
    panel.querySelectorAll('[data-vote]').forEach(button => button.onclick = async () => {
      const [id, value] = button.dataset.vote.split(':');
      const row = rows.find(r => r.id === id);
      const vote = row && row.vote === Number(value) ? 0 : Number(value);  // clicking your vote again clears it
      try { const reply = await communityCall('/api/vote', { index, id, vote }); renderSuggestions(index, reply.suggestions ? reply : data, reply.message); }
      catch { renderSuggestions(index, data, 'Could not save that vote. Try again in a moment.'); }
    });
  }
  document.getElementById('howButton').onclick = () => dialog.showModal();
  document.getElementById('closeDialog').onclick = () => dialog.close();
  document.getElementById('closePlayer').onclick = () => document.getElementById('playerDialog').close();
  document.getElementById('gotIt').onclick = () => dialog.close();
  dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  render();
  if (state.results.some(r => r.pending) || (state.checks || []).some(c => c.state === 'pending')) watch();   // checks still running after a reload
})();
