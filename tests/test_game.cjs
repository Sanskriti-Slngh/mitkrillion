const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
// A fixed pack (kept in the archive since the bank was emptied on 2026-12-15).
const packPath = ['data/packs-v2/2026-12-13.json', 'data/archive/fresh-start-2026-12-15/packs-v2/2026-12-13.json'].find(f => fs.existsSync(f));
const pack = JSON.parse(fs.readFileSync(packPath, 'utf8'));
function createHarness(named = true, finished = null) {
  let now = new Date('2026-12-13T17:00:00Z').getTime();
  class Clock extends Date { constructor(...args) { super(...(args.length ? args : [now])); } static now() { return now; } }
  const storage = named ? {'mitkrillion-player': JSON.stringify({id: 'test-player-0001', name: 'Tester'})} : {}, elements = {}, posts = [];
  let intervals = new Map(), nextTimer = 0;
  // The fake server's record of this player's game (finished: seven round points already played).
  const game = {rounds: finished ? finished.map(points => ({answer: 'x', points, timedOut: !points})) : [], current: null}, requests = [];
  const view = () => ({ok: true, rounds: game.rounds, total: game.rounds.reduce((a, r) => a + r.points, 0), finished: game.rounds.length >= 7,
    pending: game.rounds.some(r => r.pending) || ((game.current && game.current.checks) || []).some(c => c.state === 'pending'),
    ...(game.current ? {current: {index: game.current.index, prompt: game.current.prompt, secondsLeft: Math.max(0, (game.current.deadline - now) / 1000),
                                  ...(game.current.checks ? {checks: game.current.checks} : {})}} : {})});
  const norm = t => String(t || '').toLowerCase().trim();
  function playRound(body) {
    const q = pack.questions[body.index];
    if (body.index !== game.rounds.length || !game.current) return {...view(), status: 'stale'};
    if (/^Checkme/.test(body.text || '')) {                 // not on the list: checked in the background
      (game.current.checks ||= []).push({text: body.text, state: 'pending'});
      return {...view(), status: 'pending'};
    }
    const row = body.timedOut ? null : q.answers.find(([aliases]) => aliases.some(a => norm(a) === norm(body.text)));
    if (!row && !body.timedOut) {
      const near = q.answers.find(([aliases]) => aliases.some(a => norm(a) + 'x' === norm(body.text)));
      return {...view(), status: 'miss', suggestion: near ? near[0][0] : null};
    }
    game.rounds.push({answer: row ? body.text : '', points: row ? row[1] : 0, timedOut: !row});
    game.current = null;
    return {...view(), status: row ? 'hit' : 'timeout', points: row ? row[1] : 0};
  }
  function element(id) {
    return elements[id] ||= {
      id, textContent: '', value: '', dataset: {}, style: { setProperty(k, v) { this[k] = v; } },
      focus() {}, select() {}, showModal() {}, close() {}, addEventListener() {},
      set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
      querySelectorAll(selector) {
        const attr = selector.match(/data-([a-z]+)/)[1];
        const buttons = [...(this.html || '').matchAll(new RegExp(`data-${attr}="([^"]+)"`, 'g'))].map(m => ({dataset: {[attr]: m[1]}}));
        (this.lastQueries ||= {})[selector] = buttons;
        return buttons;
      }
    };
  }
  const document = {
    getElementById: element, body: element('body'),
    createElement() { return { set textContent(v) { this.html = String(v).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;'); }, get innerHTML() { return this.html; }, set innerHTML(v) { this.html = v; } }; }
  };
  const ctx = {
    document, URL, Intl, Date: Clock, Math, JSON,
    fetch: async (url, options) => {
      requests.push(url);
      const reply = value => ({ok: true, status: 200, json: async () => value});
      if (url === '/api/daily') return reply({date: pack.date, id: pack.id, kind: pack.kind, rounds: 7});
      if (url.startsWith('/api/game')) return reply(view());
      if (url.startsWith('/api/answers')) return game.rounds.length >= 7 ? reply(pack) : {ok: false, status: 403, json: async () => ({ok: false})};
      if (url === '/api/round/start' || url === '/api/round/answer' || url === '/api/round/next') {
        const body = JSON.parse(options.body);
        posts.push({url, body});
        if (url === '/api/round/answer') return reply(playRound(body));
        if (url === '/api/round/next') {                     // move on: the round waits for its checks
          game.rounds.push({answer: '', points: 0, timedOut: true, pending: true, checks: game.current.checks});
          game.current = null;
          return reply({...view(), status: 'moved on', points: 0});
        }
        if (!game.current && body.index === game.rounds.length) game.current = {index: body.index, prompt: pack.questions[body.index].prompt, deadline: now + 28000};
        return reply(view());
      }
      if (url.startsWith('/api/profile')) {
        const body = options && options.body ? JSON.parse(options.body) : null;
        posts.push({url, body, method: options && options.method, auth: options && options.headers && options.headers.Authorization});
        const reply = url === '/api/profile/start' ? {ok: true, message: `We sent a 6-digit code to ${body.email}.`}
          : url === '/api/profile/verify' ? {ok: true, token: 'tok123', profile: null}
          : url === '/api/profile/options' ? {roles: ['undergrad', 'grad'], courses: ['6 (EECS)'], dorms: ['Simmons Hall'], clubs: ['SIPB']}
          : options.method === 'POST' ? {ok: true, message: 'Saved.', profile: Object.assign({socials: {}}, body.profile, {year: Number(body.profile.year)})}
          : options.method === 'DELETE' ? {ok: true, message: 'Deleted. Everything you added is gone.'} : {ok: true, profile: null};
        return {ok: true, status: 200, json: async () => reply};
      }
      if (options && options.method === 'POST') {
        const body = JSON.parse(options.body);
        posts.push({url, body});
        if (url === '/api/suggest') return {ok: true, status: 200, json: async () => ({ok: true, message: 'Suggested.', minUpvotes: 3, suggestions: [
          {id: 's1', text: 'Lobdell <i>', up: 2, down: 0, score: 2, mine: false, vote: 0}, {id: 's2', text: body.text, up: 0, down: 0, score: 0, mine: true, vote: 0}]})};
        if (url === '/api/vote') return {ok: true, status: 200, json: async () => ({ok: true, message: '', minUpvotes: 3, suggestions: [
          {id: 's1', text: 'Lobdell <i>', up: body.vote === 1 ? 3 : 2, down: 0, score: 2, mine: false, vote: body.vote}]})};
        return {ok: true, status: 204};
      }
      if (url.startsWith('/api/suggestions')) return {ok: true, json: async () => ({index: 0, minUpvotes: 3, suggestions: [{id: 's1', text: 'Lobdell <i>', up: 2, down: 0, score: 2, mine: false, vote: 0}]})};
      if (url === '/api/scores') return {ok: true, json: async () => ({date: pack.date, packId: pack.id, count: 6, scores: {60: 3, 200: 2, 700: 1}})};
      if (url.startsWith('/api/leaderboard')) return {ok: true, json: async () => ({date: pack.date, packId: pack.id, players: 12,
        top: [{rank: 1, name: 'Tim <b>', score: 640, you: false, badge: "Course 6-3 · '27",
          profile: {name: 'Tim <b>', role: 'undergrad', course: '6-3', year: 2027, dorm: 'Simmons Hall', clubs: ['SIPB', '<script>'], socials: {github: 'https://github.com/tim', website: 'javascript:alert(1)'}}}, {rank: 2, name: 'Ellen', score: 610, you: false}],
        you: {rank: 9, name: 'Tester', score: 60, you: true}})};
      throw new Error('unexpected request ' + url);
    },
    localStorage: {getItem: k => storage[k], setItem: (k,v) => { storage[k] = v; }},
    setInterval: fn => { const id = ++nextTimer; intervals.set(id, fn); return id; },
    clearInterval: id => intervals.delete(id),
    setTimeout: () => 0, clearTimeout: () => {},   // the "Checking that answer…" note: the fake server answers at once
    navigator: {clipboard: {writeText: async () => {}}},
    location: {href: 'http://localhost/'}, window: {prompt() {}}
  };
  return { element, storage, ctx, posts, game, requests, advance(ms) { now += ms; for (const fn of [...intervals.values()]) fn(); } };
}
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); };
async function runGame(perfect) {
  const h = createHarness(), {element, advance} = h;
  vm.runInNewContext(fs.readFileSync('app.js','utf8'), h.ctx);
  await settle();
  assert(element('gameCard').innerHTML.includes('MIT-SOURCED EDITION'));
  assert.equal(element('body').style['--campus-zoom'], '1.000');
  assert(!h.requests.some(u => u.startsWith('/api/answers')));             // no answers before playing
  element('startButton').onclick(); await settle();
  assert(element('gameCard').innerHTML.includes('<h1>' + pack.questions[0].prompt.replaceAll('&', '&amp;').replaceAll('<', '&lt;')));  // the prompt arrives with its round
  advance(3001);
  const firstAnswer = pack.questions[0].answers.find(a => a[1] === (perfect ? 100 : 10))[0][0];
  if (!perfect) {
    element('answer').value = firstAnswer + 'x';
    element('answerForm').onsubmit({preventDefault(){}}); await settle();
    assert(element('answerMessage').textContent.includes('Did you mean'));
    assert.equal(element('answer').value, firstAnswer);
    assert.equal(JSON.parse(h.storage['mitkrillion-v3']).results.length, 0);
  }
  let total = 0;
  for (let i = 0; i < 7; i++) {
    const before = element('body').style['--campus-zoom'];
    if (!perfect && i === 6) { advance(25001); await settle(); }
    else {
      const answer = pack.questions[i].answers.find(a => a[1] === (perfect ? 100 : 10));
      total += answer[1];
      element('answer').value = answer[0][0];
      element('answerForm').onsubmit({preventDefault(){}}); await settle();
    }
    const progress = total / 700;
    assert.equal(element('body').dataset.tier, perfect ? 'brass' : i === 6 ? 'none' : 'gir');
    assert.equal(element('body').style['--travel-duration'], perfect ? '1800ms' : i === 6 ? '1100ms' : '2550ms');
    assert.equal(element('body').style['--campus-zoom'], (1 + progress * 1.65).toFixed(3));
    assert.equal(element('body').style['--beaver-path-y'], `${(625 - progress * 145).toFixed(1)}px`);
    if (!perfect && i === 6) {
      assert(element('gameCard').innerHTML.includes('NO GROUND GAINED'));
      assert.equal(element('body').style['--campus-zoom'], before);
    } else assert(element('gameCard').innerHTML.includes('WALKING TOWARD THE DOME'));
    advance(2701);
    assert(element('gameCard').innerHTML.includes('PTS'));
    assert(element('gameCard').innerHTML.includes('tier-meter'));
    element('nextButton').onclick(); await settle();
    if (i < 6) advance(3001);
  }
  assert(element('gameCard').innerHTML.includes('MIT-SOURCED ANSWERS'));
  assert.equal(JSON.parse(h.storage['mitkrillion-v3']).results.length, 7);
  await settle();
  // The server scored every round; the browser never sends a score.
  assert.equal(h.game.rounds.reduce((a, r) => a + r.points, 0), total);
  assert(!h.posts.some(p => p.url === '/api/score'));
  const answers = h.posts.filter(p => p.url === '/api/round/answer');
  // Others: 60, 60 (ties count half), 200, 200, 700.
  assert(element('rankPanel').innerHTML.includes(perfect ? 'BETTER THAN 100% OF PLAYERS' : 'BETTER THAN 20% OF PLAYERS'));
  assert(!element('rankPanel').innerHTML.includes('PLAYED'));  // no player count until 20 real games
  assert(element('rankPanel').innerHTML.includes('>YOU<'));
  assert.equal(answers.at(-1).body.playerId, 'test-player-0001');
  assert.equal(answers.at(-1).body.name, 'Tester');
  assert(h.requests.some(u => u.startsWith('/api/answers')));             // the answer lists, after the game
  const board = element('boardList').innerHTML;
  assert.equal(element('sideBoard').hidden, false);
  assert(element('yourRank').innerHTML.includes('#9') && !element('yourRank').innerHTML.includes('rank-beaver'));
  assert(board.includes('Tim &lt;b&gt;') && !board.includes('<b>'));        // names are escaped
  assert(board.includes('<em class="board-info">Course 6-3 · \'27</em>') && !board.includes('Simmons'));  // course and year only; dorm in the popup
  assert(!board.includes('Tester'));
  assert(board.includes('data-player="0"') && !board.includes('data-player="1"'));
  assert(!board.includes('SIPB'));                                           // clubs only in the profile popup   // only players with a profile open one
  element('boardList').lastQueries['[data-player]'][0].onclick();
  const shown = element('playerCard').innerHTML;
  assert(shown.includes('Undergrad · Course 6-3 · Class of 2027 · Simmons Hall') && shown.includes('#1 TODAY · 640 / 700'));
  assert(shown.includes('&lt;script&gt;') && !shown.includes('<script>'));        // clubs are escaped
  assert(shown.includes('href="https://github.com/tim"') && !shown.includes('javascript:'));                                        // only the top players; #9 shows on the results page

  if (perfect) {
    assert.equal(total, 700);
    assert.equal(element('body').style['--campus-zoom'], '2.650');
    assert.equal(element('journeyLabel').textContent, 'THE GREAT DOME STEPS');
    assert.equal(element('body').style['--crowd-opacity'], '1.000');
  } else {
    assert.equal(total, 60);
    assert.notEqual(element('journeyLabel').textContent, 'THE GREAT DOME STEPS');
    assert.equal(element('body').style['--crowd-opacity'], '0.000');
    element('answerList').lastQueries['[data-round]'][0].onclick();
    assert(element('answerList').innerHTML.includes('View answer source'));
    element('answerList').lastQueries['[data-filter]'].find(b => b.dataset.filter === 'brass').onclick();
    assert(element('answerList').innerHTML.includes('BRASS RAT 1'));
    // The + after BRASS RAT: other players' suggestions, voting, and adding one.
    assert(element('answerList').innerHTML.includes('data-suggest="0"'));
    element('answerList').lastQueries['[data-suggest]'][0].onclick();
    for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve));
    let panel = element('suggestPanel').innerHTML;
    assert(panel.includes('Lobdell &lt;i&gt;') && panel.includes('2/3 ▲'));
    element('suggestInput').value = 'Banana Lounge';
    await element('suggestForm').onsubmit({preventDefault() {}});
    const suggested = h.posts.find(p => p.url === '/api/suggest');
    assert.deepEqual([suggested.body.index, suggested.body.text, suggested.body.playerId], [0, 'Banana Lounge', 'test-player-0001']);
    panel = element('suggestPanel').innerHTML;
    assert(panel.includes('Banana Lounge <small>(YOURS)</small>') && panel.includes('Suggested.'));
    element('suggestPanel').lastQueries['[data-vote]'].find(b => b.dataset.vote === 's1:1').onclick();
    for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve));
    assert.equal(h.posts.filter(p => p.url === '/api/vote').at(-1).body.vote, 1);
    assert(element('suggestPanel').innerHTML.includes('3/3 ▲'));
    element('suggestPanel').lastQueries['[data-vote]'].find(b => b.dataset.vote === 's1:1').onclick();  // again: clears
    for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve));
    assert.equal(h.posts.filter(p => p.url === '/api/vote').at(-1).body.vote, 0);
    // Add yourself: email, code, profile, then delete.
    const settle = async () => { for (let i = 0; i < 4; i++) await new Promise(resolve => setImmediate(resolve)); };
    await settle();
    assert(element('profilePanel').innerHTML.includes('you@mit.edu'));
    element('profileEmail').value = 'tim@mit.edu';
    await element('emailForm').onsubmit({preventDefault() {}}); await settle();
    assert(element('profilePanel').innerHTML.includes('We sent a 6-digit code to tim@mit.edu.'));
    element('profileCode').value = '123456';
    await element('codeForm').onsubmit({preventDefault() {}}); await settle();
    assert.equal(JSON.parse(h.storage['mitkrillion-player']).token, 'tok123');
    assert(element('profilePanel').innerHTML.includes('I agree that MIT Krillion keeps'));
    assert(element('profilePanel').innerHTML.includes('<option value="Simmons Hall">'));
    for (const [id, v] of [['pfName', 'Tim'], ['pfRole', 'undergrad'], ['pfYear', '2027'], ['pfCourse', '6-3'], ['pfDorm', 'Simmons Hall'],
                           ['pf_linkedin', ''], ['pf_instagram', ''], ['pf_github', ''], ['pf_website', '']]) element(id).value = v;
    element('pfClub').value = 'SIPB'; element('addClub').onclick();
    element('pfShowSocials').checked = false; element('pfAnswer').checked = false; element('pfConsent').checked = true;
    await element('profileForm').onsubmit({preventDefault() {}}); await settle();
    const saved = h.posts.filter(p => p.url === '/api/profile' && p.method === 'POST').at(-1);
    assert.deepEqual([saved.body.profile.clubs, saved.body.profile.consent, saved.auth], [['SIPB'], true, 'Bearer tok123']);
    assert(element('profilePanel').innerHTML.includes('Course 6-3 · Class of 2027 · Simmons Hall'));
    assert(element('profilePanel').innerHTML.includes('SHOW MY DORM AND CLUBS'));        // a profile from before the new consent
    element('deleteProfile').onclick(); await settle();
    assert(element('profilePanel').innerHTML.includes('CONFIRM: DELETE EVERYTHING'));
    await element('deleteProfile').onclick(); await settle();
    assert(h.posts.some(p => p.method === 'DELETE'));
    assert.equal(JSON.parse(h.storage['mitkrillion-player']).token, undefined);
    assert(element('profilePanel').innerHTML.includes('Deleted. Everything you added is gone.'));
  }
}
async function checkEachRank() {
  for (const [points, key, duration, label] of [[10, 'gir', '2550ms', 'FROSH'], [30, 'pset', '2350ms', 'SOPHOMORE'], [60, 'ihtfp', '2150ms', 'JUNIOR'], [85, 'hack', '1950ms', 'SENIOR'], [100, 'brass', '1800ms', 'BRASS RAT']]) {
    const h = createHarness(), {element, advance} = h;
    vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
    await settle();
    element('startButton').onclick(); await settle(); advance(3001);
    element('answer').value = pack.questions[0].answers.find(answer => answer[1] === points)[0][0];
    element('answerForm').onsubmit({preventDefault(){}}); await settle();
    assert.equal(element('body').dataset.tier, key);
    assert.equal(element('body').style['--travel-duration'], duration);
    assert(element('gameCard').innerHTML.includes(label));
    assert.equal(element('body').style['--campus-zoom'], (1 + points / 700 * 1.65).toFixed(3));
    advance(Number.parseInt(duration) + 1);
    assert(element('gameCard').innerHTML.includes(`tier-${key}`));
    assert.equal((element('gameCard').innerHTML.match(/class="lit"/g) || []).length, [10, 30, 60, 85, 100].indexOf(points) + 1);
  }
}
async function staleSavedGameGivesWayToServer() {
  const h = createHarness(), {element} = h;
  h.storage['mitkrillion-v3'] = JSON.stringify({day: pack.date, packId: 'replaced-pack', status: 'finished', results: Array(7).fill({answer: '', points: 0}), endAt: null});
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  await settle();
  assert(element('gameCard').innerHTML.includes('MIT-SOURCED EDITION'));  // a fresh game on today's real pack
  assert.equal(JSON.parse(h.storage['mitkrillion-v3']).packId, pack.id);
}
async function noServerNoGame() {
  const h = createHarness(), {element} = h;
  h.ctx.fetch = async () => { throw new Error('offline'); };
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  await settle();
  assert(element('gameCard').innerHTML.includes('CAN’T REACH THE GAME SERVER'));
}
async function firstVisitAsksForAName() {
  const h = createHarness(false), {element} = h;
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(element('nameDock').hidden, false);                         // the name form by the water
  assert(element('gameCard').innerHTML.includes('ENTER YOUR NAME BELOW'));
  assert(!element('gameCard').innerHTML.includes('id="startButton"'));
  assert.equal(element('sideBoard').hidden, false);
  assert(element('boardList').innerHTML.includes('Ellen'));                // the board shows before playing
  element('playerName').value = '  Tim   the Beaver<> ';
  element('nameDock').onsubmit({preventDefault() {}});
  assert.equal(element('nameDock').hidden, true);
  assert(element('gameCard').innerHTML.includes('PLAYING AS <strong>Tim the Beaver</strong>'));
  const saved = JSON.parse(h.storage['mitkrillion-player']);
  assert.equal(saved.name, 'Tim the Beaver');
  assert.match(saved.id, /^[A-Za-z0-9-]{8,64}$/);
}
async function boardNeverShowsAnError() {
  const h = createHarness(), {element} = h;
  h.ctx.fetch = async url => { if (url === '/api/daily') return {ok: true, json: async () => ({date: pack.date, id: pack.id, kind: pack.kind, rounds: 7})}; throw new Error('offline'); };
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve));
  const board = element('boardList').innerHTML;
  assert(board.includes('Anonymous Beaver') && (board.match(/<li/g) || []).length === 5);
  assert(!/unavailable/i.test(board + element('gameCard').innerHTML));
}
async function serverRemembersTheGame() {
  // This browser forgot everything; the server's record shows the finished game and its rank.
  // A player with a profile finds it folded at the bottom.
  const h = createHarness(true, Array(7).fill(10)), {element} = h;
  h.storage['mitkrillion-player'] = JSON.stringify({id: 'test-player-0001', name: 'Tester', token: 'tok123'});
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  await settle();
  assert(!h.posts.some(p => p.url === '/api/score' || p.url === '/api/round/answer'));
  assert(element('yourRank').innerHTML.includes('#9'));
  const page = element('gameCard').innerHTML;
  assert(page.includes('70<small> / 700</small>'));
  assert(page.indexOf('profile-fold') > page.indexOf('SHARE YOUR SCORE') && !page.includes('ADD YOURSELF'));
  assert(page.includes('id="scoreMethod" hidden'));                        // the scoring note waits behind "?"
  element('scoreMethod').hidden = true;
  element('methodHelp').setAttribute = () => {}; element('methodHelp').classList = {toggle() {}};
  element('methodHelp').onclick();
  assert.equal(element('scoreMethod').hidden, false);
}
async function firstPlaceGetsConfetti() {
  const h = createHarness(true, Array(7).fill(100)), {element} = h;
  const fetch = h.ctx.fetch, added = [];
  h.ctx.fetch = async (url, options) => url.startsWith('/api/leaderboard')
    ? {ok: true, json: async () => ({date: pack.date, packId: pack.id, players: 3, top: [{rank: 1, name: 'Tester', score: 700, you: true}], you: {rank: 1, name: 'Tester', score: 700, you: true}})}
    : fetch(url, options);
  element('body').appendChild = node => added.push(node);
  h.ctx.setTimeout = () => {};
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve));
  const rank = element('yourRank').innerHTML;
  assert(rank.includes('<strong>#1</strong>') && rank.includes('rank-beaver') && !rank.includes('TODAY'));
  assert.equal(element('rankBeaver').className, 'rank-beaver seated');      // without animation support it just sits
  assert.equal(added.length, 1);
  assert.equal((added[0].innerHTML.match(/<i /g) || []).length, 90);
}
async function topFiveGetsAThumbsUp() {
  const h = createHarness(true, Array(7).fill(60)), {element} = h;
  const fetch = h.ctx.fetch, added = [];
  h.ctx.fetch = async (url, options) => url.startsWith('/api/leaderboard')
    ? {ok: true, json: async () => ({date: pack.date, packId: pack.id, players: 9, top: [{rank: 1, name: 'Ellen', score: 700, you: false}], you: {rank: 3, name: 'Tester', score: 420, you: true}})}
    : fetch(url, options);
  element('body').appendChild = node => added.push(node);
  h.ctx.setTimeout = () => {};
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(element('yourRank').innerHTML, '<strong>#3</strong>');
  assert.equal(added.length, 1);
  assert.equal(added[0].className, 'beaver-crawler');
  assert(added[0].innerHTML.includes('beaver-thumbs.svg'));
}
async function backgroundChecksAndSound() {
  const h = createHarness(), {element, advance, game} = h;
  const sounds = [];
  h.ctx.window.Sound = new Proxy({}, {get: (target, name) => name in target ? target[name] : name === 'mode' ? () => 'all' : (...args) => sounds.push([name, ...args])});
  const heard = name => sounds.filter(s => s[0] === name);
  vm.runInNewContext(fs.readFileSync('app.js', 'utf8'), h.ctx);
  await settle();
  element('startButton').onclick(); await settle();
  assert.deepEqual(heard('music').at(-1), ['music', true]);               // light music during the rounds
  advance(3001); await settle();
  element('answer').value = 'Checkme Roxys';
  element('answerForm').onsubmit({preventDefault(){}}); await settle();
  assert(element('checksLine').innerHTML.includes('“Checkme Roxys” checking'));
  assert.equal(element('moveOn').hidden, false);                          // the player may move on
  assert.equal(element('answer').value, '');                              // and keeps typing
  assert.equal(heard('pending').length, 1);
  element('answer').value = 'zzz';
  element('answerForm').onsubmit({preventDefault(){}}); await settle();
  assert.equal(heard('wrong').length, 1);
  // The server accepts the check while the round is open: the round ends with its points.
  game.rounds.push({answer: 'Roxy’s', points: 60, timedOut: false, judged: true, checks: [{text: 'Checkme Roxys', state: 'accepted'}]});
  game.current = null;
  advance(500); await settle();                                           // during a round: asked every half second
  assert.deepEqual(heard('correct').at(-1), ['correct', 60]);
  assert.equal(element('body').dataset.tier, 'ihtfp');
  advance(3000); await settle();                                          // the walk ends: feedback
  element('nextButton').onclick(); await settle();
  advance(3001); await settle();
  element('answer').value = 'Checkme Zork';
  element('answerForm').onsubmit({preventDefault(){}}); await settle();
  element('moveOn').onclick(); await settle();
  assert(h.posts.some(p => p.url === '/api/round/next'));
  advance(2000); await settle();                                          // walked on: the round is still being checked
  assert(element('gameCard').innerHTML.includes('CHECKING YOUR ANSWER'));
  game.rounds[1] = {answer: 'Zork Hall', points: 30, timedOut: false, judged: true, checks: [{text: 'Checkme Zork', state: 'accepted'}]};
  for (let i = 0; i < 3; i++) { advance(500); await settle(); }          // the check came back: the feedback updates (asked every 1.5 s off-round)
  assert(element('gameCard').innerHTML.includes('+30 PTS') && !element('gameCard').innerHTML.includes('CHECKING YOUR ANSWER'));
}
(async () => {
  await backgroundChecksAndSound();
  await topFiveGetsAThumbsUp();
  await firstPlaceGetsConfetti();
  await serverRemembersTheGame();
  await boardNeverShowsAnError();
  await noServerNoGame();
  await firstVisitAsksForAName();
  await staleSavedGameGivesWayToServer();
  await runGame(false);
  await runGame(true);
  await checkEachRank();
  console.log('Background checks passed: pending answers, move on, results that update, and every sound.');
  console.log('Game flow passed: add yourself (verify, save, delete), suggestions and votes, name entry, leaderboards, all ranks, travel speeds, proximity, timeout, perfect-score crowd, results and ranking.');
})().catch(error => { console.error(error); process.exitCode = 1; });
