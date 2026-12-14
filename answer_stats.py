"""Record what players answer, so rarity can come from real play and lists can grow.

* `data/stats/answers.json`  - per answer id: how many finished plays offered it, and how many picked it.
* `data/stats/misses.jsonl`  - answers players typed that were not on the list (for review).
* `data/community/aliases.json` - reviewed extra spellings, keyed by answer id (see review_answers.py).
* `data/stats/scores/YYYY-MM-DD.json` - how many players finished the day's pack with each total score.
* `data/stats/leaderboard/YYYY-MM-DD.json` - the day's leaderboard: the display name a player chose, their
  score, and a random player id their browser made up (no account, email or IP address).

Answer logs store no player identifiers: only the day, the question id and the typed text.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import tempfile
import threading

ROOT = Path(__file__).resolve().parent
STATS = ROOT / 'data' / 'stats'
COMMUNITY = ROOT / 'data' / 'community'
LOCK = threading.Lock()
MAX_INPUT = 100


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as tmp:
        json.dump(value, tmp, ensure_ascii=False, indent=1, sort_keys=True)
        name = tmp.name
    os.replace(name, path)


def load_stats(stats_dir=None):
    return _read_json(Path(stats_dir or STATS) / 'answers.json', {})


def load_aliases(community_dir=None):
    return _read_json(Path(community_dir or COMMUNITY) / 'aliases.json', {})


def answer_key(answer):
    aliases, _, meta = answer
    from families import normalize
    return (meta or {}).get('id') or 'name:' + normalize(aliases[0])


def record(pack, index, kind, answer=None, text='', stats_dir=None):
    """kind 'result': a finished play (answer is the matched display alias, or None on timeout).
    kind 'miss': a typed answer that was not on the list."""
    stats_dir = Path(stats_dir or STATS)
    question = pack['questions'][index]
    text = str(text or '')[:MAX_INPUT].strip()
    with LOCK:
        if kind == 'result':
            stats = load_stats(stats_dir)
            matched = None
            for a in question['answers']:
                key = answer_key(a)
                row = stats.setdefault(key, {'offered': 0, 'picked': 0})
                row['offered'] += 1
                if answer is not None and a[0][0] == answer:
                    row['picked'] += 1
                    matched = key
            _write_json(stats_dir / 'answers.json', stats)
            return matched
        if kind == 'miss' and text:
            stats_dir.mkdir(parents=True, exist_ok=True)
            line = {'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'date': pack['date'],
                    'question': question.get('id') or question['category'], 'prompt': question['prompt'], 'text': text}
            with (stats_dir / 'misses.jsonl').open('a', encoding='utf-8') as f:
                f.write(json.dumps(line, ensure_ascii=False) + '\n')
            return None
    raise ValueError('Unknown record kind')


ROUND_POINTS = {0, 10, 30, 60, 85, 100}


PLAYER_ID = re.compile(r'^[A-Za-z0-9-]{8,64}$')
DEFAULT_NAME = 'Anonymous Beaver'


def clean_name(name):
    """Display names: letters, numbers, spaces and a little punctuation, at most 20 characters."""
    name = re.sub(r"[^\w .'’\-]", '', str(name or ''), flags=re.UNICODE)
    name = ' '.join(name.split())[:20].strip()
    return name or DEFAULT_NAME


def record_score(pack, rounds, stats_dir=None, player_id=None, name=None):
    """One finished game: its seven round points (each a real tier value). Returns the total.
    With a player id, each player counts once a day and joins the leaderboard under their name."""
    if not isinstance(rounds, list) or len(rounds) != len(pack['questions']) or \
            not all(isinstance(r, int) and not isinstance(r, bool) and r in ROUND_POINTS for r in rounds):
        raise ValueError('Invalid round points')
    if player_id is not None and not (isinstance(player_id, str) and PLAYER_ID.match(player_id)):
        raise ValueError('Invalid player id')
    total = sum(rounds)
    stats_dir = Path(stats_dir or STATS)
    path = stats_dir / 'scores' / f"{pack['date']}.json"
    with LOCK:
        if player_id:
            board_path = stats_dir / 'leaderboard' / f"{pack['date']}.json"
            board = _read_json(board_path, {})
            players = board.setdefault(pack['id'], {})
            if player_id in players:  # one game per player per day: the first one counts
                return players[player_id]['score']
            players[player_id] = {'name': clean_name(name), 'score': total,
                                  'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}
            _write_json(board_path, board)
        data = _read_json(path, {})
        counts = data.setdefault(pack['id'], {})
        counts[str(total)] = counts.get(str(total), 0) + 1
        _write_json(path, data)
    return total


# Before real scores exist, the curve starts from an expected distribution for the pack itself:
# in each round a player misses (0 points) some of the time, and otherwise names answers in
# proportion to how common they are (Zipf over the most-common-first order, or measured player
# rates where enough players have answered). This weighs as much as PRIOR_PLAYERS real games,
# so real scores take over quickly.
PRIOR_PLAYERS = 30
MISS_RATE = 0.15
MIN_PLAYS = 25
_PRIORS = {}


def expected_scores(pack, stats=None):
    """{total: probability} for a typical player of this pack."""
    if pack['id'] in _PRIORS:
        return _PRIORS[pack['id']]
    stats = load_stats() if stats is None else stats
    totals = {0: 1.0}
    for question in pack['questions']:
        weights = []
        for rank, answer in enumerate(question['answers'], 1):
            row = stats.get(answer_key(answer), {})
            measured = row.get('picked', 0) / row['offered'] if row.get('offered', 0) >= MIN_PLAYS else None
            weights.append((answer[1], measured if measured is not None else 1 / rank))
        whole = sum(w for _, w in weights) or 1
        round_points = {0: MISS_RATE}
        for points, w in weights:
            round_points[points] = round_points.get(points, 0) + (1 - MISS_RATE) * w / whole
        combined = {}
        for total, p_total in totals.items():
            for points, p_points in round_points.items():
                combined[total + points] = combined.get(total + points, 0) + p_total * p_points
        totals = combined
    _PRIORS[pack['id']] = totals
    return totals


def score_distribution(pack, stats_dir=None):
    """Today's score curve: real finished games ('count' of them) blended with the expected curve."""
    data = _read_json(Path(stats_dir or STATS) / 'scores' / f"{pack['date']}.json", {})
    real = {int(k): v for k, v in data.get(pack['id'], {}).items()}
    blended = {score: weight * PRIOR_PLAYERS for score, weight in expected_scores(pack, load_stats(stats_dir)).items()}
    for score, count in real.items():
        blended[score] = blended.get(score, 0) + count
    return {'date': pack['date'], 'packId': pack['id'], 'count': sum(real.values()),
            'scores': {score: round(weight, 4) for score, weight in sorted(blended.items()) if weight >= 1e-4}}


# Until five real players have finished, the board's empty top-five slots hold anonymous players with
# scores from the day's expected curve, so it is never empty. Real players push them out.
BOARD_SIZE = 5
ANONYMOUS = ['Anonymous Beaver', 'Anonymous Engineer', 'Anonymous Hacker', 'Anonymous Frosh', 'Anonymous Tool',
             'Anonymous Pset Hero', 'Anonymous Tim', 'Anonymous Course 6', 'Anonymous Grad', 'Anonymous Rower']
ANONYMOUS_QUANTILES = [0.97, 0.92, 0.86, 0.78, 0.68]


def anonymous_players(pack, count, taken=()):
    """Filler players for the top five; their names never repeat a real player's name."""
    ordered = sorted(expected_scores(pack).items())

    def quantile(q):
        cumulative = 0.0
        for score, p in ordered:
            cumulative += p
            if cumulative >= q:
                return score
        return ordered[-1][0]
    names = [n for n in ANONYMOUS if n not in set(taken)]
    return [(f'anon-{n}', {'name': names[n], 'score': quantile(q), 'at': f'{pack["date"]}T00:00:0{n}'})
            for n, q in enumerate(ANONYMOUS_QUANTILES[:count])]


def real_scores(pack, stats_dir=None):
    """[(player id, score)] of real players today."""
    board = _read_json(Path(stats_dir or STATS) / 'leaderboard' / f"{pack['date']}.json", {}).get(pack['id'], {})
    return [(pid, row['score']) for pid, row in board.items()]


def leaderboard(pack, player_id=None, limit=10, stats_dir=None, badges=None, cards=None):
    """Today's leaderboard: the top `limit` players (ties share a rank, earlier finishers listed first),
    plus the asking player's own row and rank wherever it is."""
    board = _read_json(Path(stats_dir or STATS) / 'leaderboard' / f"{pack['date']}.json", {}).get(pack['id'], {})
    rows = list(board.items())
    if len(rows) < BOARD_SIZE:
        rows += anonymous_players(pack, BOARD_SIZE - len(rows), taken={row['name'] for _, row in rows})
    rows.sort(key=lambda kv: (-kv[1]['score'], kv[1].get('at', '')))
    ranked, rank = [], 0
    for position, (pid, row) in enumerate(rows, 1):
        if position == 1 or row['score'] != rows[position - 2][1]['score']:
            rank = position
        ranked.append({'rank': rank, 'name': row['name'], 'score': row['score'], 'you': pid == player_id,
                       **({'badge': badges[pid]} if badges and badges.get(pid) else {}),
                       **({'profile': cards[pid]} if cards and cards.get(pid) else {})})
    you = next((r for r in ranked if r['you']), None)
    return {'date': pack['date'], 'packId': pack['id'], 'players': len(ranked), 'top': ranked[:limit], 'you': you}


def has_finished(pack, player_id, stats_dir=None):
    """True once this player's game for today's pack is on the leaderboard."""
    board = _read_json(Path(stats_dir or STATS) / 'leaderboard' / f"{pack['date']}.json", {})
    return isinstance(player_id, str) and player_id in board.get(pack['id'], {})
