#!/usr/bin/env python3
"""Editorial quality gate: an LLM reviews each question before it can be published.

A question can be correct and still be a poor game question ("Name a Course 2 class with “Design”
in its title" depends on catalog wording; "Name an MIT hack on Kresge Oval" is too obscure for most
players). Each question is scored once, and the verdict is cached in data/proposals/quality.json:

| Dimension      | Weight | Question asked                                             |
|----------------|--------|------------------------------------------------------------|
| accessibility  | 30     | Could an ordinary MIT student answer within 25 seconds?    |
| correctness    | 25     | Do the listed answers all truly satisfy the question?      |
| entertainment  | 20     | Would students enjoy answering and comparing results?      |
| specificity    | 15     | Does going to MIT give a real advantage?                   |
| diversity      | 10     | Are there enough genuinely distinct answers?               |

A question publishes only with a total of at least MIN_SCORE and no factual error. The LLM only
judges; it never writes questions or answers. Without an LLM (no key, or the day's limit reached),
questions not yet reviewed are allowed, so the game never stalls. An editor can overrule any verdict.

    python3 quality.py --show              # every review, lowest play score first
    python3 quality.py --allow SPEC_ID     # publish it anyway
    python3 quality.py --block SPEC_ID     # never publish it
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / 'data' / 'proposals' / 'quality.json'
WEIGHTS = {'accessibility': 30, 'correctness': 25, 'entertainment': 20, 'specificity': 15, 'diversity': 10}
MIN_SCORE = 80        # the full weighted total, shown for reference
MIN_PLAY = 60         # what decides: the total without correctness (see verdict)
BROKEN = 2            # correctness at or below this, with a factual error: the answer list is broken
SHOWN_ANSWERS = 30
LOCK = threading.Lock()

EDITOR = ('You are the editor of MIT Krillion, a daily trivia game for MIT students: each question is a prompt like '
          '"Name an MIT dorm", players have 25 seconds to type one answer, and rarer answers score more. You judge whether '
          'a question is a good, fair game question. Reply with JSON only.')
RUBRIC = ('Score each question from 0 to 10 on:\n'
          '- accessibility: could an ordinary MIT student (any major, any year) name a valid answer within 25 seconds? '
          'Obscure history, exact catalog wording, or one narrow place or year score low.\n'
          '- correctness: do ALL the listed answers truly satisfy the question as worded? Misleading wording scores low '
          '(for example "professor" when the answers are everyone who teaches a class).\n'
          '- entertainment: would students enjoy answering and comparing results?\n'
          '- specificity: does attending MIT give a real advantage?\n'
          '- diversity: are there enough genuinely distinct answers (not near-duplicates)?\n'
          'Set factual_error to true if any listed answer clearly does not satisfy the question (for example an active '
          'group listed as a former one). Give a short reason.')


def _load():
    try:
        return json.loads(CACHE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _save(data):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    temp = CACHE.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    temp.replace(CACHE)


def total(scores):
    """Weighted total out of 100 from 0-10 scores."""
    return round(sum(WEIGHTS[k] * max(0, min(10, float(scores.get(k, 0)))) / 10 for k in WEIGHTS))


def play(scores):
    """Weighted total out of 100 without correctness: is it a good question to play?"""
    weights = {k: v for k, v in WEIGHTS.items() if k != 'correctness'}
    return round(sum(weights[k] * max(0, min(10, float(scores.get(k, 0)))) / 10 for k in weights) / sum(weights.values()) * 100)


def verdict(spec, data=None):
    """True (publish), False (never), or None (not reviewed yet). A review of an older wording does not count.

    The model judges well whether a question is fun and answerable, but its facts are unreliable (it has
    called Richard Feynman a non-alumnus and missed recent Nobel prizes). So play quality decides; a factual
    flag only blocks a question whose answers it rates almost entirely wrong, and otherwise goes to the
    editor in the daily preview email. Facts are checked against the sources instead."""
    row = (data if data is not None else _load()).get(spec.id)
    if row and 'override' in row:   # an editor's call stands, whatever the wording
        return bool(row['override'])
    if not row or row.get('prompt') != spec.prompt:
        return None
    scores = row.get('scores', {})
    broken = row.get('factual_error') and float(scores.get('correctness', 10)) <= BROKEN
    return play(scores) >= MIN_PLAY and not broken


def note(question_id, prompt):
    """The review's factual doubt about a published question, for the editor (or '')."""
    row = _load().get(question_id) or {}
    return row.get('reason', '') if row.get('prompt') == prompt and row.get('factual_error') else ''


def sample(spec, rng):
    """The answers to show: the best known and a random spread of the rest, at most SHOWN_ANSWERS."""
    entries = sorted(spec.entries, key=lambda e: -(e.familiarity or 0))
    head = entries[:SHOWN_ANSWERS // 2]
    rest = entries[SHOWN_ANSWERS // 2:]
    return [e.aliases[0][:70] for e in head + rng.sample(rest, min(len(rest), SHOWN_ANSWERS - len(head)))]


def review(specs, log=print, batch=5, max_requests=None, key=None):
    """Review the specs without a current verdict, `batch` per LLM request. Returns how many were reviewed.
    Stops quietly when the LLM is unavailable (no key, or Groq's daily limit)."""
    import propose_questions as pq
    key = key or pq.api_key()
    if not key:
        return 0
    with LOCK:
        data = _load()
    todo = [s for s in specs if verdict(s, data) is None and 'override' not in data.get(s.id, {})]
    rng = random.Random(0)
    done = requests = 0
    for start in range(0, len(todo), batch):
        if max_requests is not None and requests >= max_requests:
            break
        part = todo[start:start + batch]
        listing = '\n\n'.join(f'{n}. "{s.prompt}" ({len(s.entries)} answers)\nAnswers include: ' + '; '.join(sample(s, rng))
                              for n, s in enumerate(part, 1))
        try:
            reply = pq.ask([{'role': 'system', 'content': EDITOR},
                            {'role': 'user', 'content': f'{RUBRIC}\n\nQuestions:\n{listing}\n\nJSON: {{"reviews": [{{"n": 1, '
                                                        '"accessibility": 0-10, "correctness": 0-10, "entertainment": 0-10, '
                                                        '"specificity": 0-10, "diversity": 0-10, "factual_error": false, '
                                                        '"reason": "short"}}]}}'}], key)
        except OSError as exc:
            log(f'Quality review stopped: {exc}')
            break
        requests += 1
        rows = {r.get('n'): r for r in (reply.get('reviews', []) if isinstance(reply, dict) else []) if isinstance(r, dict)}
        with LOCK:
            data = _load()
            for n, spec in enumerate(part, 1):
                row = rows.get(n)
                if not row:
                    continue
                scores = {k: row.get(k, 0) for k in WEIGHTS}
                data[spec.id] = {'prompt': spec.prompt, 'scores': scores, 'total': total(scores),
                                 'factual_error': row.get('factual_error') is True, 'reason': str(row.get('reason', ''))[:200],
                                 'reviewed': dt.date.today().isoformat()}
                done += 1
            _save(data)
    if done:
        log(f'Quality review: {done} questions scored')
    return done


def passes(spec, ask=True, log=print):
    """May this question be published? Reviews it first when it has no verdict and ask is True."""
    v = verdict(spec)
    if v is None and ask:
        review([spec], log=log, batch=1)
        v = verdict(spec)
    return True if v is None else v


def overrule(spec_id, allow):
    with LOCK:
        data = _load()
        if spec_id not in data:
            data[spec_id] = {'prompt': None}
        data[spec_id]['override'] = allow
        data[spec_id]['prompt'] = data[spec_id].get('prompt')
        _save(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--show', action='store_true')
    group.add_argument('--allow', metavar='SPEC_ID')
    group.add_argument('--block', metavar='SPEC_ID')
    args = parser.parse_args()
    if args.show:
        for spec_id, row in sorted(_load().items(), key=lambda kv: play(kv[1].get('scores', {})) if kv[1].get('scores') else 0):
            scores = row.get('scores', {})
            broken = row.get('factual_error') and float(scores.get('correctness', 10)) <= BROKEN
            mark = 'ALLOW' if row.get('override') is True else 'BLOCK' if row.get('override') is False else \
                ('pass' if scores and play(scores) >= MIN_PLAY and not broken else 'FAIL')
            flag = ' [facts?]' if row.get('factual_error') else ''
            print(f"{play(scores) if scores else '-':>4} {mark:<5} {row.get('prompt') or spec_id}{flag}  ({row.get('reason', '')})")
    else:
        overrule(args.allow or args.block, bool(args.allow))
        print('Saved.')


if __name__ == '__main__':
    main()
