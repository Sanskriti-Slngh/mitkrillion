"""Server-side play. The server keeps today's answers, shows each prompt only when its round starts,
checks every typed answer, times every round and adds up the score, so the leaderboard holds only
games that were actually played. The browser sees the answer lists only after the game ends.

A game is stored per player id in data/stats/games/DATE.json:
  {pack id: {player id: {"rounds": [{"answer", "points", "timedOut"}], "round": {"index", "started"} or null,
                         "misses": n}}}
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


def _expire(pack, game, now, stats_dir):
    """A round whose clock ran out (plus grace) counts as a timeout."""
    current = game.get('round')
    if current and now > _deadline(game) + GRACE_SECONDS:
        game['rounds'].append({'answer': '', 'points': 0, 'timedOut': True})
        game['round'], game['misses'] = None, 0
        answer_stats.record(pack, current['index'], 'result', answer=None, stats_dir=stats_dir)


def _view(pack, game, now):
    rounds = game['rounds']
    view = {'rounds': rounds, 'total': sum(r['points'] for r in rounds), 'finished': len(rounds) >= len(pack['questions'])}
    if game.get('round') and not view['finished']:
        view['current'] = dict(prompt(pack, game['round']['index']), secondsLeft=max(0, round(_deadline(game) - now, 1)))
    return view


def state(pack, player_id, stats_dir=None, now=None):
    """This player's game so far (an empty game if they have not started)."""
    _check_player(player_id)
    now = now or time.time()
    with LOCK:
        data = _load(pack, stats_dir)
        game = data.get(pack['id'], {}).get(player_id, {'rounds': [], 'round': None})
        _expire(pack, game, now, stats_dir)
        return _view(pack, game, now)


def started_today(pack, player_id, stats_dir=None):
    return player_id in _load(pack, stats_dir).get(pack['id'], {})


def start_round(pack, player_id, index, stats_dir=None, now=None):
    """Show the prompt for round `index` and start its clock. Asking again returns the same clock."""
    _check_player(player_id)
    now = now or time.time()
    with LOCK:
        data = _load(pack, stats_dir)
        game = data.setdefault(pack['id'], {}).setdefault(player_id, {'rounds': [], 'round': None, 'misses': 0})
        _expire(pack, game, now, stats_dir)
        done = len(game['rounds'])
        if done >= len(pack['questions']):
            raise GameError('You already played today. Come back tomorrow!')
        if index != done:
            _save(pack, data, stats_dir)
            raise GameError('Your game moved on in another tab. Reload to continue.')
        if not game.get('round'):
            game['round'], game['misses'] = {'index': index, 'started': now}, 0
        _save(pack, data, stats_dir)
        return _view(pack, game, now)


def answer(pack, player_id, index, text, name=None, timed_out=False, stats_dir=None, now=None, src=None):
    """Check one typed answer for the current round.
    Returns {"status": "hit" | "miss" | "timeout", ...} plus the game view; on the last round the score
    joins today's leaderboard. An answer not on the list goes to the judge (judge.py), outside the lock."""
    _check_player(player_id)
    now = now or time.time()
    text = str(text or '')[:MAX_TEXT].strip()
    judged = None
    if text and not timed_out and judge.enabled():
        with LOCK:
            game = _load(pack, stats_dir).get(pack['id'], {}).get(player_id) or {}
            current = game.get('round') or {}
            ask = (current.get('index') == index and len(game.get('rounds', [])) == index and index < len(pack['questions'])
                   and match(pack['questions'][index], text) is None and len(text) >= 3
                   and judge.judges(pack['questions'][index]))
            if ask:
                data = _load(pack, stats_dir)
                current = data[pack['id']][player_id]['round']
                ask = current.get('judged', 0) < judge.PER_ROUND
                if ask:
                    current['judged'] = current.get('judged', 0) + 1
                    _save(pack, data, stats_dir)
        if ask:
            judged = judge.decide(pack, index, text, src=src, stats_dir=stats_dir)
    with LOCK:
        data = _load(pack, stats_dir)
        game = data.get(pack['id'], {}).get(player_id)
        if not game:
            raise GameError('Reload the page to start again.')
        _expire(pack, game, now, stats_dir)
        done = len(game['rounds'])
        if done >= len(pack['questions']):
            _save(pack, data, stats_dir)
            raise GameError('You already played today. Come back tomorrow!')
        if index != done or not game.get('round') or game['round']['index'] != index:
            _save(pack, data, stats_dir)   # the round may have just timed out
            return dict(_view(pack, game, now), status='timeout' if index < len(game['rounds']) else 'stale')
        question = pack['questions'][index]
        row = None if timed_out else match(question, text)
        if row is None and judged and judged.get('row'):
            row = judged['row']
        if row is None and not timed_out and text:
            game['misses'] = game.get('misses', 0) + 1
            if game['misses'] > MAX_MISSES_PER_ROUND:
                raise GameError('That is a lot of guesses. Pick one answer!', 429)
            answer_stats.record(pack, index, 'miss', text=text, stats_dir=stats_dir)
            _save(pack, data, stats_dir)
            return dict(_view(pack, game, now), status='miss', suggestion=suggest(question, text))
        if row is None and not timed_out and not text:
            raise GameError('Type an answer first.', 400)
        game['rounds'].append({'answer': text if row else '', 'points': row[1] if row else 0, 'timedOut': row is None,
                               **({'judged': judged['kind']} if row and judged and judged.get('row') is row else {})})
        seconds = max(0.0, now - game['round']['started'] - PREVIEW_SECONDS)   # from when the answer box opened
        game['round'], game['misses'] = None, 0
        by_judge = judged['kind'] if row and judged and judged.get('row') is row else None
        answer_stats.record(pack, index, 'result', answer=row[0][0] if row else None, stats_dir=stats_dir, judged=by_judge,
                            points=row[1] if row else 0, seconds=seconds)
        view = _view(pack, game, now)
        _save(pack, data, stats_dir)
        if view['finished']:
            answer_stats.record_score(pack, [r['points'] for r in game['rounds']], stats_dir, player_id=player_id, name=name)
        return dict(view, status='hit' if row else 'timeout', points=row[1] if row else 0,
                    matched=row[0][0] if row else None, **({'judged': True} if row and judged and judged.get('row') is row else {}))


def finished(pack, player_id, stats_dir=None):
    try:
        return state(pack, player_id, stats_dir)['finished']
    except GameError:
        return False
