#!/usr/bin/env python3
"""Iterative answer exploration for one sharpened question (discover.py calls this when the passage index exists).

Seeds: the idea's pattern entities (knowledge.py), entities whose known facts match the question, an LLM
brainstorm that reads retrieved passages, OpenStreetMap places (area questions) and similar player answers.
Then a frontier of search queries: each query retrieves passages (keywords + meaning, retrieval.py), an LLM lists
the named things in them that fit the question (the name must be in the passage), and every new candidate is
verified. A verified answer becomes a new lead (its own name plus the topic), which finds the passages where
students list it alongside others. Stops on budget, an empty frontier, or two rounds without a new answer.

Verification contract (spec section 6): evidence is the passages that actually name the candidate and are most
relevant to the question, plus its OpenStreetMap record for place questions; Wikipedia when those show nothing.
Liquid d1.3 judges from that evidence only:
* supported    - confidence >= 0.7 with real evidence: publishable;
* contradicted - confidence <= 0.15 with evidence: the evidence says it does not fit;
* insufficient - anything else: one targeted retry with more passages and Wikipedia, then left out (not a
                 permanent rejection: a later run with more writing may support it);
* retry        - a network or service error: never counted as a factual rejection.
"""
from __future__ import annotations

import collections
import concurrent.futures
import re

import knowledge
import retrieval

SUPPORTED = 0.70
CONTRADICTED = 0.15
MAX_LLM_CALLS = 10          # per question: brainstorm + passage extractions
MAX_LIQUID_CALLS = 220      # per question: verifications (including retries)
MAX_ANSWERS = 30            # enough for every tier with obvious and rare answers
PASSAGES_PER_QUERY = 16
STALE_ROUNDS = 2            # stop after this many rounds with no new supported answer


class Budget:
    def __init__(self, llm=MAX_LLM_CALLS, liquid=MAX_LIQUID_CALLS):
        self.left = {'llm': llm, 'liquid': liquid}

    def take(self, kind, n=1):
        if self.left[kind] < n:
            return False
        self.left[kind] -= n
        return True


def ready():
    """Whether the passage index has vectors to search."""
    try:
        return retrieval.stats()['embedded'] > 0
    except Exception:  # noqa: BLE001
        return False


def topic_query(question):
    import discover
    area = discover._clean_area(question).split(',')[0]
    words = ' '.join(w for w in re.sub(r'^Name (?:an?|the|one|some) ', '', question['prompt']).rstrip('.').split())
    return ' '.join(x for x in (words, area) if x)


def _key(name):
    return knowledge.entity_key(name)


# ---- candidates from passages ----------------------------------------------------------------------------
EXTRACT = ('Question for an MIT trivia game: {prompt}\nWhat counts: {rule}\n\nFrom the passages below, list every '
           'specific named thing that the passages show satisfies the question. The name must appear in a passage '
           'exactly as you write it. Add other names the passages use for the same thing. Do not add things the '
           'passages do not name, and skip generic words ("the dining hall", "a club").')


def extract_candidates(question, passages, budget, log=print):
    import propose_questions as pq
    if not passages or not budget.take('llm'):
        return []
    listing = '\n\n'.join(f'[{n}] {p["text"][:900]}' for n, p in enumerate(passages, 1))
    try:
        reply = pq.ask([{'role': 'system', 'content': 'You extract answers from text. Reply with JSON only.'},
                        {'role': 'user', 'content': EXTRACT.format(prompt=question['prompt'], rule=question.get('what_counts', ''))
                         + '\n\nPassages:\n' + listing + '\n\nJSON: {"answers": [{"name": "...", "aliases": ["..."]}]}'}])
    except OSError as exc:
        log(f'    extraction failed: {exc}')
        return []
    text = ' '.join(knowledge.normalize(p['text']) for p in passages)
    out = []
    for row in reply.get('answers', []) if isinstance(reply, dict) else []:
        name = str((row or {}).get('name', '')).strip()[:80] if isinstance(row, dict) else ''
        if name and f' {knowledge.normalize(name)} ' in f' {text} ':       # named in the passages, not recalled
            out.append({'name': name, 'aliases': [str(a).strip()[:60] for a in row.get('aliases') or [] if str(a).strip()][:5],
                        'from': 'retrieved writing'})
    return out


def seed_candidates(question, budget, log=print):
    """Pattern seeds, matching known entities, the LLM brainstorm (reading retrieved passages), places, players."""
    import discover
    seeds = [{'name': s, 'aliases': [], 'from': 'knowledge'} for s in question.get('seeds', [])]
    terms = [question.get('category', '')] + discover.topic_phrases(question)
    seeds += [{'name': e['name'], 'aliases': [a for a in e['aliases'] if a != e['name']][:4], 'from': 'knowledge'}
              for e in knowledge.entities_matching([t for t in terms if t], limit=40)]
    brainstormed = []
    if budget.take('llm'):
        try:
            brainstormed = discover.brainstorm(question, None, log, passages=retrieval.passages(
                retrieval.hybrid(topic_query(question), 30)))
        except OSError as exc:
            log(f'    brainstorm failed: {exc}')
    found_in_places, nearby = discover.place_candidates(question)
    return discover.merge_candidates(brainstormed, found_in_places, seeds, discover.player_candidates(question['prompt'])), nearby


# ---- verification ------------------------------------------------------------------------------------------
def _evidence_passages(question, candidate, k):
    names = [candidate['name']] + [a for a in candidate['aliases'] if len(_key(a)) >= 3]
    ids = retrieval.hybrid(topic_query(question), k, must_contain=names)
    out = []
    for p in retrieval.passages(ids):
        low = knowledge.normalize(p['text'])
        at = next((low.find(knowledge.normalize(n)) for n in names if knowledge.normalize(n) in low), 0)
        start = max(0, at - 450)
        out.append({'source': 'student writing', 'text': '…' + p['text'][start:start + 900] + '…', 'passage': p})
    return out


def _provenance(item):
    import discover
    if 'passage' in item:
        p = item['passage']
        return {'source': discover.SOURCE_LABELS.get(p['source'], p['source']), 'source_url': p['url'], 'title': p['title'],
                'published': p['date'], 'evidence_text': item['text'], 'passage_id': p['id']}
    return discover.provenance(item, None)


def verify(question, candidate, liquid_key, deep=False):
    """{"status", "valid", "together", "mapped", "wiki", "evidence", "mentions"} for one candidate."""
    import discover
    import judge
    import places
    writing = _evidence_passages(question, candidate, 6 if deep else 3)
    place = discover.place_record(question, candidate)
    mapped = [{'source': 'OpenStreetMap: ' + place['name'], 'text': places.evidence_text(place, question['area']),
               'url': place['url'], 'website': place['website']}] if place else []
    articles = []
    if deep or not (writing or mapped):
        keywords = ' '.join(['MIT'] + [w for w in judge.normalize(question['prompt']).split() if w not in judge.KEYWORD_SKIP][:3])
        try:
            articles = [a for a in judge.wikipedia(candidate['name'], keywords) if a['source'].startswith('Wikipedia article')]
        except judge.EvidenceUnavailable:
            articles = []
    evidence = writing + mapped + articles
    _, counts = judge.corpus_snippets(candidate['name'])
    if not evidence:
        return {'status': 'insufficient', 'valid': 0.0, 'together': 0, 'evidence': [], 'mentions': counts}
    state = {'question': question['prompt'], 'what_counts': question.get('what_counts', ''), 'answer': candidate['name'],
             'other_names': candidate['aliases'], 'evidence': [{'source': e['source'], 'text': e['text']} for e in evidence]}
    body = {'model': judge.model(), 'state': state,
            'questions': {'valid': {'type': 'noul', 'instructions': discover.VERIFY_INSTRUCTIONS}}}
    try:
        answers = judge.call(body, liquid_key)
    except OSError as exc:
        return {'status': 'retry', 'valid': None, 'error': str(exc)[:120]}
    valid = float((answers.get('valid') or {}).get('noul', 0) or 0)
    status = 'supported' if valid >= SUPPORTED else 'contradicted' if valid <= CONTRADICTED else 'insufficient'
    return {'status': status, 'valid': valid, 'together': len(writing), 'mapped': bool(mapped),
            'wiki': articles[0]['source'].split(': ', 1)[1] if articles else None,
            'evidence': [_provenance(e) for e in evidence], 'mentions': counts}


def _check(question, candidate, liquid_key, budget):
    if not budget.take('liquid'):
        return {'status': 'retry', 'valid': None, 'error': 'budget'}
    result = verify(question, candidate, liquid_key)
    if result['status'] == 'insufficient' and result.get('evidence') and budget.take('liquid'):
        result = verify(question, candidate, liquid_key, deep=True)      # one targeted retry with more evidence
    return result


# ---- the loop ----------------------------------------------------------------------------------------------
def explore(question, liquid_key, budget=None, log=print):
    """(verified [(candidate, check)], stats). Candidates are deduplicated by entity key, never re-verified."""
    import discover
    budget = budget or Budget()
    candidates, nearby = seed_candidates(question, budget, log)
    question = dict(question, nearby=nearby)
    examined, verified, outcome = set(), {}, collections.Counter()
    queries = [topic_query(question)] + [f'{topic_query(question)} {p}' for p in question.get('phrases', [])[:2]]
    visited, seen_passages, stale, rounds = set(), set(), 0, 0
    sources = collections.Counter()
    while len(verified) < MAX_ANSWERS:
        rounds += 1
        fresh = []
        for c in map(discover.split_parenthetical, candidates):
            key = _key(c['name'])
            if len(key) >= 2 and key not in examined:
                examined.add(key)
                fresh.append(c)
        candidates = []
        before = len(verified)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            checks = list(pool.map(lambda c: _check(question, c, liquid_key, budget), fresh))
        for c, chk in zip(fresh, checks):
            outcome[chk['status']] += 1
            if chk['status'] == 'supported':
                verified[_key(c['name'])] = (c, chk)
                sources.update(c.get('from', 'LLM').split(', '))
                queries.append(f'{c["name"]} {topic_query(question)}')       # a new lead
        gained = len(verified) - before
        stale = 0 if gained else stale + 1
        log(f'    round {rounds}: {len(fresh)} checked, +{gained} supported ({len(verified)} total)')
        if stale >= STALE_ROUNDS or budget.left['liquid'] <= 0:
            break
        # Expand: the next unvisited queries retrieve passages; an LLM lists what they name that fits.
        batch = []
        while queries and len(batch) < PASSAGES_PER_QUERY * 2:
            q = queries.pop(0)
            if q in visited:
                continue
            visited.add(q)
            batch += [p for p in retrieval.passages(retrieval.hybrid(q, PASSAGES_PER_QUERY)) if p['id'] not in seen_passages]
            seen_passages.update(p['id'] for p in batch)
        if not batch:
            break
        candidates = extract_candidates(question, batch[:PASSAGES_PER_QUERY * 2], budget, log)
        if not candidates and budget.left['llm'] <= 0:
            break
    stats = {'rounds': rounds, 'checked': len(examined), 'outcomes': dict(outcome), 'found_by': dict(sources),
             'budget_left': dict(budget.left)}
    return list(verified.values()), stats
