"""Record what players answer, so rarity can come from real play and lists can grow.

* `data/stats/answers.json`  - per answer id: how many finished plays offered it, and how many picked it.
* `data/stats/misses.jsonl`  - answers players typed that were not on the list (for review).
* `data/stats/judged-answers.jsonl` - answers the judge accepted (a new verified answer, or a typo of a listed
  one): question id, answer id, answer type, points, tier and response time. New ones also get their own id in
  answers.json, so their rarity is measured like any listed answer's.
* `data/stats/questions.json` - per question id: finished rounds, listed answers, new verified answers and
  timeouts, which shows how incomplete each generated answer list is.
* `data/community/aliases.json` - reviewed extra spellings, keyed by answer id (see review_answers.py).
* `data/stats/scores/YYYY-MM-DD.json` - how many players finished the day's pack with each total score.
* `data/stats/leaderboard/YYYY-MM-DD.json` - the day's leaderboard: the display name a player chose, their
  score, and a random player id their browser made up (no account, email or IP address).

Answer logs store no player identifiers: only the day, the question id and the typed text.
"""
from __future__ import annotations

import datetime as dt
import collections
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


def judged_key(question, name):
    """The answer id of an answer the judge accepted that was not on the list."""
    from families import normalize
    return f'judged:{question.get("id") or question.get("category", "")}:{normalize(name)}'


def load_questions(stats_dir=None):
    return _read_json(Path(stats_dir or STATS) / 'questions.json', {})


def record(pack, index, kind, answer=None, text='', stats_dir=None, judged=None, points=None, seconds=None):
    """kind 'result': a finished play (answer is the matched display alias, or None on timeout; judged is the
    judge's verdict kind, "new" or "listed", when the judge accepted it). kind 'miss': a typed answer that was
    not on the list."""
    stats_dir = Path(stats_dir or STATS)
    question = pack['questions'][index]
    qid = question.get('id') or question.get('category', '')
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
            if answer is not None and matched is None and judged == 'new':
                matched = judged_key(question, answer)       # not on the list: counted under its own id
                row = stats.setdefault(matched, {'offered': 0, 'picked': 0, 'judged': True, 'name': answer, 'question': qid})
                row['picked'] += 1
            _write_json(stats_dir / 'answers.json', stats)
            tally = load_questions(stats_dir)
            q = tally.setdefault(qid, {'results': 0, 'listed': 0, 'new_verified': 0, 'timeouts': 0})
            q['results'] += 1
            q['timeouts' if answer is None else 'new_verified' if judged == 'new' else 'listed'] += 1
            _write_json(stats_dir / 'questions.json', tally)
            if judged and answer is not None:
                line = {'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'date': pack['date'],
                        'question_id': qid, 'entity_id': matched, 'name': answer,
                        'answer_type': 'new_verified' if judged == 'new' else 'listed_by_judge',
                        'points': points, 'response_time': None if seconds is None else round(seconds, 2)}
                stats_dir.mkdir(parents=True, exist_ok=True)
                with (stats_dir / 'judged-answers.jsonl').open('a', encoding='utf-8') as f:
                    f.write(json.dumps(line, ensure_ascii=False) + '\n')
            return matched
        if kind == 'miss' and text:
            stats_dir.mkdir(parents=True, exist_ok=True)
            line = {'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'date': pack['date'],
                    'question': question.get('id') or question['category'], 'prompt': question['prompt'], 'text': text}
            with (stats_dir / 'misses.jsonl').open('a', encoding='utf-8') as f:
                f.write(json.dumps(line, ensure_ascii=False) + '\n')
            return None
    raise ValueError('Unknown record kind')



# ---- how fast and how cheaply typed answers are decided --------------------------------------------------------
# Paths: "list" (matched the answer list), "saved" (the same answer was judged before in this pack), "exact" (an exact
# check: MBTA lines, places), "cached" (a verdict decided earlier, often by the nightly pre-check), "local" (the
# judge on our own evidence), "web" (the judge needed a web search), "liquid" (the previous judge), "unavailable"
# (the judge failed), "not judged" (too short, or past the judge's limit for the round).
NO_API = ('list', 'saved', 'exact', 'cached', 'junk', 'underspecified', 'not judged')
TARGETS = {'without_api': 0.90, 'web': 0.02, 'median_ms': 100, 'dollars': 0.50}


def judge_event(pack, path, seconds, stats_dir=None, kind='ack', **stages):
    """Record one typed answer (kind "ack": how it was decided at submit time, "queued" if sent to a background check,
    and how long the reply took) or one background check (kind "verify": its path and how long it took)."""
    target = Path(stats_dir or STATS) / 'judge-metrics' / f"{pack['date']}.jsonl"
    with LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('a', encoding='utf-8') as f:
            f.write(json.dumps(dict({'kind': kind, 'path': path, 'ms': round(seconds * 1000)}, **stages)) + '\n')


def judge_metrics(day, stats_dir=None):
    """One day's answer-deciding numbers, or None if nobody answered: {"answers", "paths" (how answers were decided at
    submit time), "without_api" (share settled with no model call), "queued" (share sent to a background check),
    "web" (share whose check needed the web), "median_ms" / "p95_ms" (submit acknowledgment), "verify_median_ms" /
    "verify_p95_ms" (background checks), "dollars" (judge + pre-checks, from the OpenAI ledger)}."""
    import propose_questions as pq
    try:
        rows = [json.loads(line) for line in (Path(stats_dir or STATS) / 'judge-metrics' / f'{day}.jsonl')
                .read_text(encoding='utf-8').splitlines() if line.strip()]
    except (OSError, ValueError):
        return None
    acks = [r for r in rows if r.get('kind', 'ack') == 'ack']
    checks = [r for r in rows if r.get('kind') == 'verify']
    if not acks:
        return None
    paths = collections.Counter(r['path'] for r in acks)
    checked = collections.Counter(r['path'] for r in checks)
    pct = lambda ms, q: ms[min(len(ms) - 1, int(len(ms) * q))] if ms else 0
    ms, vms = sorted(r['ms'] for r in acks), sorted(r['ms'] for r in checks)
    return {'answers': len(acks), 'paths': dict(paths.most_common()), 'checks': dict(checked.most_common()),
            'without_api': sum(paths[p] for p in NO_API) / len(acks), 'queued': paths['queued'] / len(acks),
            'web': (paths['web'] + checked['web']) / len(acks),
            'median_ms': pct(ms, 0.5), 'p95_ms': pct(ms, 0.95), 'verify_median_ms': pct(vms, 0.5), 'verify_p95_ms': pct(vms, 0.95),
            'dollars': round(pq.spent_on('judge', day) + pq.spent_on('precheck', day), 4),
            'search_dollars': _search_dollars(day), 'search_month': _search_month(day)}


def _search_dollars(day):
    try:
        import verifier
        return round(verifier.provider_spent('tavily', day)[1], 4)
    except Exception:  # noqa: BLE001
        return 0.0


def _search_month(day):
    try:
        import verifier
        return verifier.provider_month('tavily', day[:7])
    except Exception:  # noqa: BLE001
        return 0

ROUND_POINTS = {0, 10, 30, 60, 85, 100}


PLAYER_ID = re.compile(r'^[A-Za-z0-9-]{8,64}$')
DEFAULT_NAME = 'Anonymous Beaver'


def clean_name(name):
    """Display names: letters, numbers, spaces and a little punctuation, at most 20 characters."""
    name = re.sub(r"[^\w .'’\-]", '', str(name or ''), flags=re.UNICODE)
    name = ' '.join(name.split())[:20].strip()
    return name or DEFAULT_NAME


def update_score(pack, rounds, stats_dir=None, player_id=None, name=None, provisional=False):
    """A finished game on the leaderboard, put there by the server as its rounds settle: the first call adds it, later
    calls change its score when a background check changed a round (the score histogram moves with it).
    provisional: some answer is still being checked (the board marks it)."""
    if not isinstance(rounds, list) or len(rounds) != len(pack['questions']) or \
            not all(isinstance(r, int) and not isinstance(r, bool) and r in ROUND_POINTS for r in rounds):
        raise ValueError('Invalid round points')
    if not (isinstance(player_id, str) and PLAYER_ID.match(player_id)):
        raise ValueError('Invalid player id')
    total = sum(rounds)
    stats_dir = Path(stats_dir or STATS)
    with LOCK:
        board_path = stats_dir / 'leaderboard' / f"{pack['date']}.json"
        board = _read_json(board_path, {})
        players = board.setdefault(pack['id'], {})
        old = players.get(player_id)
        if old and old['score'] == total and bool(old.get('provisional')) == provisional:
            return total
        players[player_id] = {'name': old['name'] if old else clean_name(name), 'score': total,
                              'at': old['at'] if old else dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                              **({'provisional': True} if provisional else {})}
        _write_json(board_path, board)
        path = stats_dir / 'scores' / f"{pack['date']}.json"
        data = _read_json(path, {})
        counts = data.setdefault(pack['id'], {})
        if old and old['score'] != total and counts.get(str(old['score']), 0) > 0:
            counts[str(old['score'])] -= 1
            if not counts[str(old['score'])]:
                del counts[str(old['score'])]
        if not old or old['score'] != total:
            counts[str(total)] = counts.get(str(total), 0) + 1
        _write_json(path, data)
    return total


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
                       **({'provisional': True} if row.get('provisional') else {}),
                       **({'badge': badges[pid]} if badges and badges.get(pid) else {}),
                       **({'profile': cards[pid]} if cards and cards.get(pid) else {})})
    you = next((r for r in ranked if r['you']), None)
    return {'date': pack['date'], 'packId': pack['id'], 'players': len(ranked), 'top': ranked[:limit], 'you': you}


def has_finished(pack, player_id, stats_dir=None):
    """True once this player's game for today's pack is on the leaderboard."""
    board = _read_json(Path(stats_dir or STATS) / 'leaderboard' / f"{pack['date']}.json", {})
    return isinstance(player_id, str) and player_id in board.get(pack['id'], {})


def incompleteness(stats_dir=None, min_results=1):
    """Per question id: the share of correct answers that were not on its list (new verified / all correct),
    with the counts. A high share means the generated answer list missed much of what players know."""
    out = {}
    for qid, q in load_questions(stats_dir).items():
        correct = q['listed'] + q['new_verified']
        if q['results'] >= min_results and correct:
            out[qid] = dict(q, missing_share=round(q['new_verified'] / correct, 3))
    return out
