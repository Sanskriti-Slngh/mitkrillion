#!/usr/bin/env python3
"""Editorial quality gate: an LLM reviews each question before it can be published.

A question can be correct and still be a poor game question ("Name a Course 2 class with “Design”
in its title" depends on catalog wording; "Name an MIT hack on Kresge Oval" is too obscure for most
players). Each question is scored once, and the verdict is cached in data/proposals/quality.json:

| Dimension      | Weight | Question asked                                                      |
|----------------|--------|---------------------------------------------------------------------|
| accessibility  | 25     | Could an ordinary MIT student answer within 25 seconds?             |
| entertainment  | 25     | Would students enjoy answering and comparing results? (floor: 6)    |
| specificity    | 20     | Does going to MIT give a real advantage?                            |
| diversity      | 10     | Are there enough genuinely distinct answers?                        |
| clarity        | 10     | Can a student tell at once what counts? (floor: 5)                  |
| depth          | 10     | Is there a progression from obvious to insider answers? (floor: 4)  |

These make the play score; a question needs MIN_PLAY (65) and every floor. It is also rejected for
administrative wording ("residential-life group") or an unnecessarily specific detail (one year).
Correctness is a separate, mandatory check: answers the review doubts are checked against evidence
(facts.py), and the question needs 7 that hold up. The LLM only judges; it never writes questions or
answers. A question without a current review is not published (fails closed). An editor can overrule
any verdict.

    python3 quality.py --show              # every review, lowest play score first
    python3 quality.py --allow SPEC_ID     # publish it anyway
    python3 quality.py --block SPEC_ID     # never publish it
    python3 quality.py --catch-up --budget 8   # one-off: review and fact-check everything with OpenAI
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
# The play score: how good a game question it is (correctness is a separate, mandatory check).
WEIGHTS = {'accessibility': 25, 'entertainment': 25, 'specificity': 20, 'diversity': 10, 'clarity': 10, 'depth': 10}
SCORED = tuple(WEIGHTS) + ('correctness',)
MIN_PLAY = 65         # the play score a question needs (out of 100)
MIN_ENTERTAINMENT = 6 # hard floors, whatever the total: not fun enough...
MIN_CLARITY = 5       # ...an ordinary student cannot tell what counts...
MIN_DEPTH = 4         # ...or no progression from obvious to obscure answers
BROKEN = 2            # correctness at or below this, with a factual error: the answer list is broken
SHOWN_ANSWERS = 30
EVERYDAY_ACCESSIBILITY = 7   # review accessibility (0-10) at which a question counts as everyday
LOCK = threading.Lock()

EDITOR = ('You are the editor of MIT Krillion, a daily trivia game for MIT students: each question is a prompt like '
          '"Name an MIT dorm", players have 25 seconds to type one answer, and rarer answers score more. You judge whether '
          'a question is a good, fair game question. Reply with JSON only.')
RUBRIC = ('Score each question from 0 to 10 on:\n'
          '- accessibility: could an ordinary MIT student (any major, any year) name a valid answer within 25 seconds? '
          'Obscure history, exact catalog wording, or one narrow place or year score low.\n'
          '- entertainment: would students enjoy answering and comparing results?\n'
          '- specificity: does attending MIT give a real advantage?\n'
          '- diversity: are there enough genuinely distinct answers (not near-duplicates)?\n'
          '- clarity: can an ordinary student tell at once what counts as an answer and what does not?\n'
          '- depth: is there a real progression from answers everyone gives to rare ones only insiders know, so a '
          'good player can beat a typical one?\n'
          '- correctness: do ALL the listed answers truly satisfy the question as worded? Misleading wording scores low '
          '(for example "professor" when the answers are everyone who teaches a class).\n'
          'Set factual_error to true if any listed answer clearly does not satisfy the question (for example an active '
          'group listed as a former one). Set admin_wording to true if the wording relies on administrative or database '
          'terms students do not use ("residential-life group", "departmental program", "group type"). Set too_specific '
          'to true if it needs an unnecessarily specific historical detail (one year, one obscure place). Give a short reason.')

# Discovered questions (discover.py): every answer was already checked by the answer judge against stored evidence
# (student writing, OpenStreetMap, Wikipedia). The editor only judges the question as a game, never the facts: a
# reviewer's memory is not evidence (Groq's model has said Random Hall is not an MIT residence). Doubts it still has
# are noted for the owner and for `discover.py --reverify`, and change neither the score nor the answer list.
VERIFIED = ('disc:',)
VERIFIED_RUBRIC = ('Every listed answer below has already been checked against evidence (student writing, maps, '
                   'Wikipedia). Do NOT judge whether answers are correct, and do not lower any score because an answer '
                   'looks unfamiliar or wrong to you: you may be mistaken about MIT. Judge only the question as a game.\n'
                   'Score each question from 0 to 10 on:\n'
                   '- accessibility: could an ordinary MIT student (any major, any year) name a valid answer within 25 '
                   'seconds? Judge from the prompt and the kind of answers, not from whether you recognise them.\n'
                   '- entertainment: would students enjoy answering and comparing results?\n'
                   '- specificity: does attending MIT (or living in Cambridge and Boston as an MIT student) give a real advantage?\n'
                   '- diversity: are there enough genuinely distinct answers (not near-duplicates)?\n'
                   '- clarity: can an ordinary student tell at once from the wording what counts as an answer?\n'
                   '- depth: is there a real progression from answers everyone gives to rare ones only insiders know?\n'
                   'Set admin_wording to true if the wording relies on administrative or database terms students do not use '
                   '("residential-life group", "departmental program"). Set too_specific to true if it needs an '
                   'unnecessarily specific historical detail (one year, one obscure place). If an answer looks wrong to you, '
                   'list its number in doubts (this changes nothing; a person checks it). Give a short reason about the '
                   'question as a game.')


def families_min():
    import families
    return families.MIN_PACK_ANSWERS


def verified(spec):
    return str(getattr(spec, 'id', spec)).startswith(VERIFIED)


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
    """The play score out of 100 (kept under its old name for the stored reviews)."""
    return play(scores)


def play(scores):
    """Weighted total out of 100 without correctness: is it a good question to play?"""
    return round(sum(w * max(0, min(10, float(scores.get(k, 0)))) / 10 for k, w in WEIGHTS.items()) / sum(WEIGHTS.values()) * 100)


def hard_fail(row):
    """A reason a question is rejected whatever its total, or ''."""
    scores = row.get('scores', {})
    num = lambda k: float(scores.get(k, 0))
    if num('entertainment') < MIN_ENTERTAINMENT:
        return 'not fun enough'
    if num('clarity') < MIN_CLARITY:
        return 'unclear what counts'
    if num('depth') < MIN_DEPTH:
        return 'no progression from obvious to obscure'
    if row.get('admin_wording'):
        return 'administrative wording'
    if row.get('too_specific'):
        return 'needs an unnecessarily specific detail'
    return ''


# Bump when the review or the evidence check changes in a way that should make old verdicts expire.
CHECKER_VERSION = 4   # 3: the December 2026 rubric (clarity, depth, hard floors); 4: facts left to evidence for discovered questions


def answers_hash(spec):
    """Fingerprint of what was reviewed: every answer with its accepted spellings, and the checker's version.
    A review of other answers, other spellings or an older checker does not count."""
    import hashlib
    lines = [f'checker {CHECKER_VERSION}'] + sorted(e.key + '=' + '|'.join(sorted(e.aliases)) for e in spec.entries)
    return hashlib.sha256('\n'.join(lines).encode()).hexdigest()[:16]


def old_answers_hash(spec):
    """The fingerprint before CHECKER_VERSION 2 (answer ids only): for migrating stored reviews."""
    import hashlib
    return hashlib.sha256('\n'.join(sorted(e.key for e in spec.entries)).encode()).hexdigest()[:16]


def verdict(spec, data=None):
    """True (publish), False (never), or None (not reviewed yet). A review of an older wording does not count.

    Two separate checks must both pass. Editorial: the play score (fun, answerable, MIT-specific, varied).
    Factual: the review's memory is not evidence (it has called Richard Feynman a non-alumnus), so the answers
    it disputes are checked against retrieved text (facts.py); unsupported ones are removed, and the question
    publishes only once that check is done and at least 7 answers remain."""
    row = (data if data is not None else _load()).get(spec.id)
    if row and 'override' in row:   # an editor's call stands, whatever the wording
        return bool(row['override'])
    if private(spec):
        return len(spec.entries) >= families_min()
    if not row or row.get('prompt') != spec.prompt or row.get('answers') != answers_hash(spec):
        return None
    scores = row.get('scores', {})
    broken = row.get('factual_error') and float(scores.get('correctness', 10)) <= BROKEN
    if play(scores) < MIN_PLAY or broken or hard_fail(row):
        return False
    if row.get('factual_error'):
        if not row.get('resolved'):
            return None if row.get('disputed') else False   # waits for the evidence check; nothing named to check: no
        if row.get('unmatched') and not spec.id.startswith(OFFICIAL_LISTS):
            return False      # a doubted answer could not be found in the list, so it was never checked
        if len(spec.entries) - len(_removed(spec.id, row)) < families_min():
            return False
    return True


# Questions about players who chose to be answers (families.player_people_specs): their names are never sent to an
# LLM, so they are not reviewed. The wording is a fixed template and the answers are what each person said about
# themselves, so they pass as they are, in the middle of the quality ranking, as deep questions.
PRIVATE = ('players:people:',)
PRIVATE_RANK = 65


def private(spec_or_id):
    return str(getattr(spec_or_id, 'id', spec_or_id)).startswith(PRIVATE)


# Questions whose answers come from MIT's own catalog: that listing is the evidence, so the check never removes them.
OFFICIAL_LISTS = ('catalog:', 'course:')


def _removed(spec_id, row):
    """The answers to drop: what the evidence check could not support, minus any restored by hand."""
    if spec_id.startswith(OFFICIAL_LISTS):
        return set()
    return set(row.get('removed', [])) - set(row.get('restored', []))


def removed(spec):
    """Answer keys the evidence check removed from this question."""
    row = _load().get(spec.id) or {}
    return _removed(spec.id, row) if row.get('prompt') == spec.prompt and row.get('answers') == answers_hash(spec) else set()


def restore(spec_id, answer_key):
    """Put back an answer the evidence check removed (the editor knows better)."""
    with LOCK:
        data = _load()
        row = data.get(spec_id) or {}
        if answer_key not in row.get('removed', []):
            raise SystemExit(f'{answer_key!r} was not removed from {spec_id}; removed: {row.get("removed", [])}')
        row.setdefault('restored', []).append(answer_key)
        _save(data)


def note(question_id, prompt):
    """The review's factual doubt about a published question, for the editor (or '')."""
    row = _load().get(question_id) or {}
    if row.get('prompt') != prompt:
        return ''
    if row.get('doubts'):    # a discovered question: noted only, the evidence decides
        return ('the reviewer doubts ' + ', '.join(row['doubts']) + ' (answers were checked against evidence; '
                f'to check again: python3 discover.py --reverify {question_id})')
    return row.get('reason', '') if row.get('factual_error') else ''


def sample(spec, rng):
    """The answers to show: the best known and a random spread of the rest, at most SHOWN_ANSWERS entries."""
    entries = sorted(spec.entries, key=lambda e: -(e.familiarity or 0))
    head = entries[:SHOWN_ANSWERS // 2]
    rest = entries[SHOWN_ANSWERS // 2:]
    return head + rng.sample(rest, min(len(rest), SHOWN_ANSWERS - len(head)))


def _current(spec, row):
    return bool(row) and row.get('prompt') == spec.prompt and row.get('answers') == answers_hash(spec) and 'scores' in row


def depth(spec, data=None):
    """'everyday' or 'deep' from the review's accessibility score, or None if not reviewed.
    Everyday: an ordinary student could name an answer in 25 seconds (accessibility >= EVERYDAY_ACCESSIBILITY)."""
    row = (data if data is not None else _load()).get(spec.id)
    if private(spec):
        return 'deep'
    if not _current(spec, row):
        return None
    everyday = float(row['scores'].get('accessibility', 0)) >= EVERYDAY_ACCESSIBILITY and spec.family != 'news'
    return 'everyday' if everyday else 'deep'


def rank(spec, data=None):
    """How good a game question the review found it (the play score, 0-100), or 0 if not reviewed."""
    if private(spec):
        return PRIVATE_RANK
    row = (data if data is not None else _load()).get(spec.id)
    return play(row['scores']) if _current(spec, row) else 0


def reviewed(spec, data):
    row = data.get(spec.id) or {}
    return private(spec) or 'override' in row or _current(spec, row)


def review(specs, log=print, batch=5, max_requests=None, key=None, provider='auto', budget=None):
    """Review the specs not yet reviewed, `batch` per LLM request. Returns how many were reviewed.
    Stops quietly when the LLM is unavailable (no key, or the daily limit) or budget() says stop."""
    import propose_questions as pq
    key = key or pq.api_key(provider)
    if not key:
        return 0
    with LOCK:
        data = _load()
    todo = [s for s in specs if not reviewed(s, data)]
    # Discovered questions get the game-only rubric, so they are reviewed in batches of their own.
    todo = [s for s in todo if verified(s)] + [s for s in todo if not verified(s)]
    batches, part = [], []
    for spec in todo:
        if part and (len(part) == batch or verified(part[0]) != verified(spec)):
            batches.append(part)
            part = []
        part.append(spec)
    batches += [part] if part else []
    rng = random.Random(0)
    done = requests = 0
    model = pq.model_for(provider)
    for part in batches:
        if max_requests is not None and requests >= max_requests or budget and not budget():
            break
        facts_too = not verified(part[0])
        shown = [sample(s, rng) for s in part]
        listing = '\n\n'.join(f'{n}. "{s.prompt}" ({len(s.entries)} answers)\nAnswers include: '
                                + '; '.join(f'[{i}] {e.aliases[0][:70]}' for i, e in enumerate(entries, 1))
                                for n, (s, entries) in enumerate(zip(part, shown), 1))
        fields = ('"accessibility": 0-10, "entertainment": 0-10, "specificity": 0-10, "diversity": 0-10, "clarity": 0-10, '
                  '"depth": 0-10, ' + ('"correctness": 0-10, "factual_error": false, ' if facts_too else '')
                  + '"admin_wording": false, "too_specific": false, '
                  + ('"disputed": [numbers in brackets of the answers you doubt], ' if facts_too else
                     '"doubts": [numbers in brackets of answers that look wrong to you], ') + '"reason": "short"')
        try:
            reply = pq.ask([{'role': 'system', 'content': EDITOR},
                            {'role': 'user', 'content': f'{RUBRIC if facts_too else VERIFIED_RUBRIC}\n\nQuestions:\n{listing}'
                                                        f'\n\nJSON: {{"reviews": [{{"n": 1, {fields}}}]}}'}], key, provider=provider)
        except OSError as exc:
            log(f'Quality review stopped: {exc}')
            break
        requests += 1
        rows = {r.get('n'): r for r in (reply.get('reviews', []) if isinstance(reply, dict) else []) if isinstance(r, dict)}
        with LOCK:
            data = _load()
            for n, (spec, entries) in enumerate(zip(part, shown), 1):
                row = rows.get(n)
                if not row:
                    continue
                disputed, unmatched = [], []
                for d in (row.get('disputed' if facts_too else 'doubts') or [])[:20]:
                    text = str(d).strip().strip('[]').strip()
                    i = int(float(text)) if text.replace('.', '', 1).isdigit() else None
                    if i is not None and 1 <= i <= len(entries):
                        disputed.append(entries[i - 1].key if facts_too else entries[i - 1].aliases[0])
                    else:
                        unmatched.append(str(d)[:80])
                scores = {k: row.get(k, 0) for k in (SCORED if facts_too else WEIGHTS)}
                data[spec.id] = {'prompt': spec.prompt, 'answers': answers_hash(spec), 'scores': scores, 'total': total(scores),
                                 'factual_error': facts_too and row.get('factual_error') is True,
                                 'reason': str(row.get('reason', ''))[:200],
                                 'admin_wording': row.get('admin_wording') is True, 'too_specific': row.get('too_specific') is True,
                                 'disputed' if facts_too else 'doubts': disputed, 'unmatched': unmatched,
                                 'model': f'{pq.LAST["provider"]}:{pq.LAST["model"]}', 'rubric': 'game and facts' if facts_too else 'game only',
                                 'reviewed': dt.date.today().isoformat()}
                done += 1
            _save(data)
    if done:
        log(f'Quality review: {done} questions scored')
    return done


def resolve(specs, src, log=print, key=None, provider='auto', budget=None):
    """Check the disputed answers of reviewed questions against evidence (facts.py). Returns how many questions."""
    import facts
    import propose_questions as pq
    key = key or pq.api_key(provider)
    if not key:
        return 0
    done = 0
    for spec in specs:
        with LOCK:
            row = _load().get(spec.id) or {}
        if not (row.get('factual_error') and row.get('disputed') and not row.get('resolved') and reviewed(spec, {spec.id: row})):
            continue
        if budget and not budget():   # counted only for questions that actually need a check
            break
        try:
            checks, unmatched = facts.check(spec, row['disputed'], src, key, provider=provider, log=log)
        except OSError as exc:
            log(f'Evidence check stopped: {exc}')
            break
        with LOCK:
            data = _load()
            data[spec.id].update(checks=checks, removed=[k for k, c in checks.items() if c['verdict'] != 'supported'], resolved=True,
                                 unmatched=data[spec.id].get('unmatched', []) + unmatched)
            _save(data)
        done += 1
    return done


def passes(spec, ask=True, log=print):
    """May this question be published? Reviews it first when it has no verdict and ask is True. Fails closed:
    a question without a current verdict (no LLM, or the day's limit reached) is not published."""
    v = verdict(spec)
    if v is None and ask:
        review([spec], log=log, batch=1)
        v = verdict(spec)
    return v is True


def overrule(spec_id, allow):
    with LOCK:
        data = _load()
        if spec_id not in data:
            data[spec_id] = {'prompt': None}
        data[spec_id]['override'] = allow
        data[spec_id]['prompt'] = data[spec_id].get('prompt')
        _save(data)


# Dollars per million tokens (input, output), for the spending cap. Unknown models are assumed expensive.
PRICES = {'gpt-5.4-mini': (0.75, 4.50), 'gpt-5.4-nano': (0.20, 1.25), 'web-search-call': (0, 0), 'gpt-4.1-mini': (0.40, 1.60), 'gpt-4.1-nano': (0.10, 0.40), 'gpt-4.1': (2.00, 8.00), 'gpt-4o-mini': (0.15, 0.60),
          'gpt-4o': (2.50, 10.00), 'gpt-5-mini': (0.25, 2.00), 'gpt-5-nano': (0.05, 0.40)}


def spent(model):
    import propose_questions as pq
    price_in, price_out = PRICES.get(model, (5.00, 20.00))
    return (pq.USAGE['prompt_tokens'] * price_in + pq.USAGE['completion_tokens'] * price_out) / 1e6


def catch_up(provider='openai', budget_dollars=8.0, log=print):
    """One-off: review every waiting question, then check disputed answers against evidence, within a budget."""
    import datetime as dt
    import families
    import generate_daily as gen
    import propose_questions as pq
    from sources import Sources
    if not pq.api_key(provider):
        raise SystemExit(f'No {pq.PROVIDERS[provider]["key"]} in .env')
    model = pq.model_for(provider)
    within = lambda: spent(model) < budget_dollars * 0.97
    src = Sources()
    first = dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1)
    specs = families.all_specs(src, first, log=lambda m: None)
    fresh = [s for ss in gen.fresh_specs(specs, gen.load_history(first)).values() for s in ss]
    log(f'{len(fresh)} never-asked questions; reviewing with {provider} ({model}), budget ${budget_dollars:.2f}')
    review(fresh, log=log, batch=5, provider=provider, budget=within)
    log(f'Reviews done: about ${spent(model):.2f} so far ({pq.USAGE["calls"]} calls)')
    resolve(fresh, src, log=log, provider=provider, budget=within)
    data = _load()
    verdicts = [verdict(s, data) for s in fresh]
    log(f'Done: about ${spent(model):.2f} spent in {pq.USAGE["calls"]} calls. Of {len(fresh)} questions: '
        f'{verdicts.count(True)} pass, {verdicts.count(False)} fail, {verdicts.count(None)} still waiting.')
    return verdicts


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--show', action='store_true')
    group.add_argument('--catch-up', action='store_true', help='review and fact-check every waiting question once')
    parser.add_argument('--provider', default='openai', choices=['openai', 'groq'])
    parser.add_argument('--budget', type=float, default=8.0, help='stop at about this many dollars (OpenAI)')
    group.add_argument('--allow', metavar='SPEC_ID')
    group.add_argument('--block', metavar='SPEC_ID')
    group.add_argument('--restore', nargs=2, metavar=('SPEC_ID', 'ANSWER_KEY'), help='undo one evidence-check removal')
    args = parser.parse_args()
    if args.catch_up:
        catch_up(args.provider, args.budget)
    elif args.show:
        for spec_id, row in sorted(_load().items(), key=lambda kv: play(kv[1].get('scores', {})) if kv[1].get('scores') else 0):
            scores = row.get('scores', {})
            broken = row.get('factual_error') and float(scores.get('correctness', 10)) <= BROKEN
            mark = 'ALLOW' if row.get('override') is True else 'BLOCK' if row.get('override') is False else \
                ('pass' if scores and play(scores) >= MIN_PLAY and not broken and not hard_fail(row) else 'FAIL')
            flag = ' [facts?]' if row.get('factual_error') else ''
            print(f"{play(scores) if scores else '-':>4} {mark:<5} {row.get('prompt') or spec_id}{flag}  ({row.get('reason', '')})")
    elif args.restore:
        restore(*args.restore)
        print('Restored.')
    else:
        overrule(args.allow or args.block, bool(args.allow))
        print('Saved.')


if __name__ == '__main__':
    main()
