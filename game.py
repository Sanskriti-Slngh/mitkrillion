"""Server-side play. The server keeps today's answers, shows each prompt only when its round starts,
checks every typed answer, times every round and adds up the score, so the leaderboard holds only
games that were actually played. The browser sees the answer lists only after the game ends.

A game is stored per player id in data/stats/games/DATE.json:
  {pack id: {player id: {"rounds": [{"answer", "points", "timedOut", "pending", "tries"}],
                         "round": {"index", "started", "tries"} or null, "misses": n, "name"}}}
Answers not on the list are checked in the background (judging.py): play never waits for a model or the web.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
import time
import unicodedata
from pathlib import Path

import answer_stats
import judge

ROUND_SECONDS = 25
PREVIEW_SECONDS = 3       # "get ready": the prompt shows 3 seconds before the clock starts
GRACE_SECONDS = 4         # network delay
MAX_MISSES_PER_ROUND = 40
MAX_TEXT = 100
LOCK = threading.Lock()
_clock = time.perf_counter      # for the judge's response-time metrics (unaffected by tests that fake time.time)


class GameError(ValueError):
    """A request that does not fit the game's state; the message is shown to the player."""

    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


# ---- answer matching (the same rules the browser used to apply) -------------------------
def normalize(value):
    value = unicodedata.normalize('NFKD', str(value or '').lower())
    value = re.sub(r"[’']", '', value)
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9+πφ]+', ' ', value).strip())


def edit_distance(a, b):
    """Edit distance with adjacent swaps ("teh" -> "the" is one edit)."""
    rows = [[i if j == 0 else j if i == 0 else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            rows[i][j] = min(rows[i - 1][j] + 1, rows[i][j - 1] + 1, rows[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                rows[i][j] = min(rows[i][j], rows[i - 2][j - 2] + 1)
    return rows[len(a)][len(b)]


def same_answer(text, alias):
    """Exact alias, or a full name for an alias written with initials: "erik demaine" = "e d demaine"."""
    if text == alias:
        return True
    a, b = alias.split(' '), text.split(' ')
    if len(a) < 2 or len(a) != len(b) or a[-1] != b[-1]:
        return False
    return all(len(part) == 1 and b[i][:1] == part for i, part in enumerate(a[:-1])) and any(len(p) > 1 for p in b[:-1])


def match(question, text):
    """The answer row the text names, or None."""
    text = normalize(text)
    if not text:
        return None
    return next((row for row in question['answers'] if any(same_answer(text, normalize(a)) for a in row[0])), None)


STOP_WORDS = {'the', 'and', 'mit', 'for', 'from', 'with', 'hack', 'hacks', 'group', 'club', 'society'}


def suggest(question, text):
    """A close spelling of exactly one answer, or a distinctive word or phrase that fits exactly one."""
    text = normalize(text)
    if len(text) < 4:
        return None
    limit = 1 if len(text) <= 5 else 2 if len(text) <= 9 else 3
    best, matches = None, []
    for index, row in enumerate(question['answers']):
        distance = min(edit_distance(text, normalize(a)) for a in row[0])
        if best is None or distance < best:
            best, matches = distance, [index]
        elif distance == best:
            matches.append(index)
    if best and best <= limit and len(matches) == 1:
        return question['answers'][matches[0]][0][0]
    if not any(len(w) >= 3 and w not in STOP_WORDS for w in text.split(' ')):
        return None
    phrase = f' {text} '
    hits = [row for row in question['answers'] if any(phrase in f' {normalize(a)} ' for a in row[0])]
    return hits[0][0][0] if len(hits) == 1 else None


# ---- what the browser may see ----------------------------------------------------------------
def public_pack(pack):
    """Before and during play: no prompts and no answers, only how many rounds there are."""
    return {'date': pack['date'], 'id': pack['id'], 'kind': pack.get('kind', 'mit-sourced'), 'rounds': len(pack['questions'])}


def prompt(pack, index):
    q = pack['questions'][index]
    return {'index': index, 'prompt': q['prompt'], 'category': q.get('category', '')}


# ---- stored games ----------------------------------------------------------------------------
def _path(pack, stats_dir):
    return Path(stats_dir or answer_stats.STATS) / 'games' / f"{pack['date']}.json"


def _load(pack, stats_dir):
    try:
        return json.loads(_path(pack, stats_dir).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _save(pack, data, stats_dir):
    path = _path(pack, stats_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temp.replace(path)


def _check_player(player_id):
    if not (isinstance(player_id, str) and answer_stats.PLAYER_ID.match(player_id)):
        raise GameError('Reload the page to start again.', 400)


def _deadline(game):
    return game['round']['started'] + PREVIEW_SECONDS + ROUND_SECONDS


# ---- rounds and their tries ----------------------------------------------------------------------------------
# A round keeps every typed answer that was not simply a miss as a "try": {"text", "at" (server time), "state",
# "answer", "points", "judged", "key"}. state: "hit" (on the list, or judged right at once), "pending" (being checked
# in the background, judging.py), "accepted" / "rejected" (checked), "unresolved" (the check kept failing: no points,
# but not called wrong). A round scores its earliest valid try by server time, whatever order the checks finish in.

def _best(tries):
    """(the try that scores, or None; whether an earlier try is still being checked)."""
    pending = False
    for t in sorted(tries, key=lambda t: t['at']):
        if t['state'] in ('hit', 'accepted'):
            return t, pending
        if t['state'] == 'pending':
            pending = True
    return None, pending


def _apply(entry, best, pending):
    entry.update(answer=best['answer'] if best else '', points=best['points'] if best else 0, timedOut=best is None,
                 pending=pending)
    entry.pop('judged', None)
    if best and best.get('judged'):
        entry['judged'] = best['judged']


def _record_result(pack, index, entry, started, stats_dir):
    best, _ = _best(entry.get('tries', []))
    answer_stats.record(pack, index, 'result', answer=best['answer'] if best else None, stats_dir=stats_dir,
                        judged=best.get('judged') if best else None, points=entry['points'],
                        seconds=max(0.0, best['at'] - started - PREVIEW_SECONDS) if best else None)
    entry['recorded'] = True


def _close(pack, game, stats_dir):
    """End the current round: it scores its earliest valid try so far (provisional while an earlier one is checked)."""
    current = game['round']
    tries = current.get('tries', [])
    best, pending = _best(tries)
    entry = {'tries': tries, 'started': current['started']}
    _apply(entry, best, pending)
    game['rounds'].append(entry)
    game['round'], game['misses'] = None, 0
    if not pending:
        _record_result(pack, current['index'], entry, current['started'], stats_dir)


def _expire(pack, game, now, stats_dir):
    """A round whose clock ran out (plus grace) ends: its tries still count, by when they were typed."""
    if game.get('round') and now > _deadline(game) + GRACE_SECONDS:
        _close(pack, game, stats_dir)


def _from_check(question, verdict):
    """(state, answer, points, judged) for a finished background check."""
    if verdict and verdict.get('kind') in ('new', 'listed'):
        row = judge._row(question, verdict)
        return 'accepted', row[0][0], row[1], verdict['kind']
    return 'rejected', None, 0, None


def _settle_game(pack, game, stats_dir):
    """Apply finished background checks to this game's tries. Returns True if anything changed."""
    import judging
    changed = False
    rounds = list(enumerate(game.get('rounds', [])))
    current = game.get('round')
    for index, holder in rounds + ([(current['index'], current)] if current else []):
        for t in holder.get('tries', []):
            if t['state'] != 'pending':
                continue
            out = judging.outcome(t['key'])
            if out is None:
                continue
            if out['status'] == 'failed':
                t['state'] = 'unresolved'
            else:
                t['state'], t['answer'], t['points'], t['judged'] = _from_check(pack['questions'][index], out['verdict'])
            changed = True
    for index, entry in rounds:
        if entry.get('tries') and (entry.get('pending') or not entry.get('recorded')):
            best, pending = _best(entry['tries'])
            _apply(entry, best, pending)
            if not pending and not entry.get('recorded'):
                _record_result(pack, index, entry, entry.get('started', 0), stats_dir)
                changed = True
    if current and _best(current.get('tries', []))[0]:   # a check came back right during the round: it ends
        _close(pack, game, stats_dir)
        changed = True
    return changed


def _scoreboard(pack, game, player_id, stats_dir):
    """A finished game joins (or updates) the leaderboard; provisional while a check is still running."""
    if len(game['rounds']) >= len(pack['questions']):
        answer_stats.update_score(pack, [r['points'] for r in game['rounds']], stats_dir, player_id=player_id,
                                  name=game.get('name'), provisional=any(r.get('pending') for r in game['rounds']))


def _public_round(r):
    out = {'answer': r['answer'], 'points': r['points'], 'timedOut': r['timedOut']}
    if r.get('judged'):
        out['judged'] = True
    if r.get('pending'):
        out['pending'] = True
    checks = [{'text': t['text'], 'state': t['state']} for t in r.get('tries', []) if t['state'] != 'hit']
    if checks:
        out['checks'] = checks
    return out


def _view(pack, game, now):
    rounds = [_public_round(r) for r in game['rounds']]
    view = {'rounds': rounds, 'total': sum(r['points'] for r in rounds), 'finished': len(rounds) >= len(pack['questions']),
            'pending': any(r.get('pending') for r in rounds)}
    if game.get('round') and not view['finished']:
        checks = [{'text': t['text'], 'state': t['state']} for t in game['round'].get('tries', [])]
        view['current'] = dict(prompt(pack, game['round']['index']), secondsLeft=max(0, round(_deadline(game) - now, 1)),
                               **({'checks': checks} if checks else {}))
        view['pending'] = view['pending'] or any(c['state'] == 'pending' for c in checks)
    return view


def state(pack, player_id, stats_dir=None, now=None):
    """This player's game so far (an empty game if they have not started), with finished checks applied."""
    _check_player(player_id)
    now = now or time.time()
    with LOCK:
        data = _load(pack, stats_dir)
        game = data.get(pack['id'], {}).get(player_id, {'rounds': [], 'round': None})
        if player_id in data.get(pack['id'], {}):
            before = json.dumps(game, sort_keys=True)
            _settle_game(pack, game, stats_dir)
            _expire(pack, game, now, stats_dir)
            if json.dumps(game, sort_keys=True) != before:
                _save(pack, data, stats_dir)
                _scoreboard(pack, game, player_id, stats_dir)
        return _view(pack, game, now)


def settle(pack, player_id, stats_dir=None):
    """Apply finished background checks to one player's game (judging.py calls this when a check ends)."""
    with LOCK:
        data = _load(pack, stats_dir)
        game = data.get(pack['id'], {}).get(player_id)
        if game and _settle_game(pack, game, stats_dir):
            _save(pack, data, stats_dir)
            _scoreboard(pack, game, player_id, stats_dir)


def started_today(pack, player_id, stats_dir=None):
    return player_id in _load(pack, stats_dir).get(pack['id'], {})


def start_round(pack, player_id, index, stats_dir=None, now=None):
    """Show the prompt for round `index` and start its clock. Asking again returns the same clock."""
    _check_player(player_id)
    now = now or time.time()
    with LOCK:
        data = _load(pack, stats_dir)
        game = data.setdefault(pack['id'], {}).setdefault(player_id, {'rounds': [], 'round': None, 'misses': 0})
        _settle_game(pack, game, stats_dir)
        _expire(pack, game, now, stats_dir)
        done = len(game['rounds'])
        if done >= len(pack['questions']):
            _save(pack, data, stats_dir)
            raise GameError('You already played today. Come back tomorrow!')
        if index != done:
            _save(pack, data, stats_dir)
            raise GameError('Your game moved on in another tab. Reload to continue.')
        if not game.get('round'):
            game['round'], game['misses'] = {'index': index, 'started': now, 'tries': []}, 0
        _save(pack, data, stats_dir)
        return _view(pack, game, now)


def _active(pack, data, player_id, index, now, stats_dir):
    """(game, None) when round `index` is open for answers; else (game, reply) with the reply to send."""
    game = data.get(pack['id'], {}).get(player_id)
    if not game:
        raise GameError('Reload the page to start again.')
    _settle_game(pack, game, stats_dir)
    _expire(pack, game, now, stats_dir)
    done = len(game['rounds'])
    if done >= len(pack['questions']) and index >= done:
        raise GameError('You already played today. Come back tomorrow!')
    if index != done or not game.get('round') or game['round']['index'] != index:
        return game, dict(_view(pack, game, now), status='timeout' if index < len(game['rounds']) else 'stale')
    game['round'].setdefault('tries', [])
    return game, None


def _end(pack, data, game, player_id, now, stats_dir, status, **extra):
    _save(pack, data, stats_dir)
    _scoreboard(pack, game, player_id, stats_dir)
    return dict(_view(pack, game, now), status=status, **extra)


def answer(pack, player_id, index, text, name=None, timed_out=False, stats_dir=None, now=None, src=None):
    """Check one typed answer for the current round, without ever waiting for a model or the web.
    Returns {"status": "hit" | "miss" | "pending" | "timeout" | "stale", ...} plus the game view.
    * on the list, or judged before without any request (judge.quick): "hit" (the round ends) or "miss";
    * otherwise "pending": checked in the background (judging.py) while the clock keeps running and the player keeps
      guessing or moves on. The round scores its earliest valid answer by server time; the score is provisional
      until every earlier check is done, and the leaderboard is updated when it is.
    On the last round the score joins today's leaderboard (provisional while checks run)."""
    import judging
    _check_player(player_id)
    now = now or time.time()
    text = str(text or '')[:MAX_TEXT].strip()
    entered = _clock()
    with LOCK:
        data = _load(pack, stats_dir)
        game, reply = _active(pack, data, player_id, index, now, stats_dir)
        if name:
            game['name'] = answer_stats.clean_name(name)
        if reply:
            return _end(pack, data, game, player_id, now, stats_dir, reply.pop('status'), **reply)
        question = pack['questions'][index]
        if timed_out:
            _close(pack, game, stats_dir)
            return _end(pack, data, game, player_id, now, stats_dir, 'timeout', points=game['rounds'][-1]['points'])
        if not text:
            raise GameError('Type an answer first.', 400)
        row = match(question, text)
        if row is not None:
            game['round']['tries'].append({'text': text, 'at': now, 'state': 'hit', 'answer': row[0][0], 'points': row[1]})
            answer_stats.judge_event(pack, 'list', _clock() - entered, stats_dir)
            _close(pack, game, stats_dir)
            entry = game['rounds'][-1]
            return _end(pack, data, game, player_id, now, stats_dir, 'hit', points=entry['points'], matched=entry['answer'],
                        **({'provisional': True} if entry.get('pending') else {}))
        same = next((t for t in game['round']['tries'] if judge.normalize(t['text']) == judge.normalize(text)), None)
        if same and same['state'] in ('pending', 'rejected', 'unresolved'):
            _save(pack, data, stats_dir)
            return dict(_view(pack, game, now), status='pending' if same['state'] == 'pending' else 'miss',
                        suggestion=suggest(question, text))
    checkable = judge.enabled() and judge.judges(question) and len(text) >= 3
    verdict = judge.quick(pack, index, text, stats_dir) if checkable else None   # local files only: milliseconds
    with LOCK:
        data = _load(pack, stats_dir)
        game, reply = _active(pack, data, player_id, index, now, stats_dir)
        if name:
            game['name'] = answer_stats.clean_name(name)
        if reply:
            return _end(pack, data, game, player_id, now, stats_dir, reply.pop('status'), **reply)
        if verdict and verdict.get('row'):
            row = verdict['row']
            game['round']['tries'].append({'text': text, 'at': now, 'state': 'hit', 'answer': row[0][0], 'points': row[1],
                                           'judged': verdict['kind']})
            answer_stats.judge_event(pack, verdict.get('path', 'saved'), _clock() - entered, stats_dir)
            _close(pack, game, stats_dir)
            entry = game['rounds'][-1]
            return _end(pack, data, game, player_id, now, stats_dir, 'hit', points=entry['points'], matched=entry['answer'],
                        judged=True, **({'provisional': True} if entry.get('pending') else {}))
        waiting = checkable and verdict is None
        if waiting and (judging.pending_count(pack, player_id, index) >= judging.PENDING_PER_ROUND
                        or judging.pending_count(pack, player_id) >= judging.PENDING_PER_DAY):
            waiting = False                    # past the limits: a plain miss, not checked
        game['misses'] = game.get('misses', 0) + 1
        if game['misses'] > MAX_MISSES_PER_ROUND:
            raise GameError('That is a lot of guesses. Pick one answer!', 429)
        if waiting:
            key = judging.enqueue(pack, index, text, player_id, now, stats_dir)
            game['round']['tries'].append({'text': text, 'at': now, 'state': 'pending', 'key': key})
            answer_stats.judge_event(pack, 'queued', _clock() - entered, stats_dir)
            if judging.outcome(key) is not None:      # another player's check of this answer already finished
                _settle_game(pack, game, stats_dir)
                if not game.get('round'):
                    entry = game['rounds'][-1]
                    return _end(pack, data, game, player_id, now, stats_dir, 'hit', points=entry['points'],
                                matched=entry['answer'], judged=True)
            _save(pack, data, stats_dir)
            return dict(_view(pack, game, now), status='pending', suggestion=suggest(question, text))
        if verdict and not verdict.get('preflight'):   # judged wrong before: a miss, remembered for this round
            game['round']['tries'].append({'text': text, 'at': now, 'state': 'rejected'})
        answer_stats.record(pack, index, 'miss', text=text, stats_dir=stats_dir)
        answer_stats.judge_event(pack, verdict.get('path', 'saved') if verdict else 'not judged', _clock() - entered, stats_dir,
                                 **({'preflight_ms': verdict['preflight_ms']} if verdict and 'preflight_ms' in verdict else {}))
        _save(pack, data, stats_dir)
        hint = verdict.get('reason') if verdict and verdict.get('path') == 'underspecified' else None
        return dict(_view(pack, game, now), status='miss', suggestion=suggest(question, text), **({'hint': hint} if hint else {}))


def move_on(pack, player_id, index, stats_dir=None, now=None):
    """End the current round now (the player moves on while answers are still being checked): it scores its earliest
    valid answer once the checks finish."""
    _check_player(player_id)
    now = now or time.time()
    with LOCK:
        data = _load(pack, stats_dir)
        game, reply = _active(pack, data, player_id, index, now, stats_dir)
        if reply:
            return _end(pack, data, game, player_id, now, stats_dir, reply.pop('status'), **reply)
        _close(pack, game, stats_dir)
        return _end(pack, data, game, player_id, now, stats_dir, 'moved on', points=game['rounds'][-1]['points'])


def finished(pack, player_id, stats_dir=None):
    try:
        return state(pack, player_id, stats_dir)['finished']
    except GameError:
        return False
