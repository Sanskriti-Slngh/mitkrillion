#!/usr/bin/env python3
"""The question frontier: where new question ideas come from once the knowledge layer (knowledge.py) exists.

1. Mined patterns: categories and relations that many distinct entities share in what students wrote
   (is_a "a cappella group": Logarhythms, Chorallaries, Toons, ...; located_in "Central Square"; and conjunctions
   such as is_a "restaurant" AND located_in "Central Square"). The pattern's entities are seed answers.
2. Cluster proposals: an LLM reads a coherent sample of one topic cluster (the least explored first) with the
   facts known there, and proposes questions about that part of student life.
3. Expansion: a question that worked is varied (narrower, broader, a related category, the reverse relation).
4. Seeds kept from before: the owner's idea list, ideas from player answers, neighborhood ideas.

Every idea gets a priority (spec weights: .25 accessibility + .25 entertainment + .20 novelty + .15 support +
.10 MIT specificity + .05 underexplored bonus - ambiguity penalty) and a novelty check: an idea whose meaning is
nearly the same as a published, saved or queued question (embedding similarity) or whose seed answers mostly
repeat one is dropped. The ideas go into discover.py's queue, highest priority first.
"""
from __future__ import annotations

import json
import re

import knowledge
import retrieval

PATTERN_MIN = 5            # distinct entities a mined pattern needs
NEAR_DUPLICATE = 0.90      # prompt similarity above which an idea repeats an existing question
ANSWER_OVERLAP = 0.6       # share of seed answers already used by one existing question
GENERIC_HEADS = {'group', 'club', 'place', 'space', 'thing', 'organization', 'program', 'event', 'person', 'student',
                 'students', 'area', 'room', 'building', 'spot', 'activity', 'option', 'location', 'resource', 'service'}
SKIP_CATEGORIES = {'person', 'professor', 'student', 'alum', 'company', 'office', 'department'}
WEIGHTS = {'accessibility': .25, 'entertainment': .25, 'novelty': .20, 'support': .15, 'specificity': .10, 'underexplored': .05}


# ---- 1. mined patterns ----------------------------------------------------------------------------------
def _category_keys(obj):
    """Grouping keys for an is_a object: the whole phrase and its head ("hardware hackathon" -> "hackathon")."""
    key = knowledge.entity_key(obj)
    key = re.sub(r'^(?:an? (?!cappella)|the |one of the |popular |famous |student |mit )', '', key)   # keep "a cappella"
    words = key.split()
    if not words or len(words) > 5 or any(w in SKIP_CATEGORIES for w in words):
        return []
    keys = [key]
    if len(words) >= 2 and words[-1] not in GENERIC_HEADS:
        keys.append(words[-1])
    if len(words) >= 3:
        keys.append(' '.join(words[-2:]))
    return list(dict.fromkeys(keys))


def mine(db=None, minimum=PATTERN_MIN):
    """Patterns with at least `minimum` distinct entities: [{"kind", "category"/"predicate"+"object", "entities"}]."""
    db = db or knowledge.connect()
    categories, relations = {}, {}
    rows = db.execute('SELECT e.id, e.name, o.predicate, o.object, o.doc_key FROM observations o JOIN entities e '
                      'ON e.id = o.entity_id WHERE o.status != "rejected"').fetchall()
    for eid, name, predicate, obj, doc in rows:
        if predicate == 'is_a':
            for key in _category_keys(obj):
                categories.setdefault(key, {})[eid] = name
        elif predicate in ('located_in', 'near', 'occurs_during', 'part_of', 'member_of', 'serves', 'hosts', 'offers',
                           'open_late', 'known_for', 'used_for') and obj:
            key = (predicate, knowledge.entity_key(obj))
            if key[1]:
                relations.setdefault(key, {})[eid] = name
    out = [{'kind': 'category', 'category': c, 'entities': sorted(e.values())} for c, e in categories.items() if len(e) >= minimum]
    out += [{'kind': 'relation', 'predicate': p, 'object': o, 'entities': sorted(e.values())}
            for (p, o), e in relations.items() if len(e) >= minimum]
    # Conjunctions: a category within a relation ("restaurant" located_in "central square").
    for c, ce in categories.items():
        for (p, o), re_ in relations.items():
            both = set(ce) & set(re_)
            if len(both) >= minimum and len(both) < len(ce):
                out.append({'kind': 'conjunction', 'category': c, 'predicate': p, 'object': o,
                            'entities': sorted(ce[i] for i in both)})
    return out


def describe(p):
    if p['kind'] == 'category':
        return f'is_a "{p["category"]}"'
    if p['kind'] == 'relation':
        return f'{p["predicate"]} "{p["object"]}"'
    return f'is_a "{p["category"]}" AND {p["predicate"]} "{p["object"]}"'


VERBALIZE = ('Each line below is a pattern found in what MIT students write, with example entities that match it. '
             'Turn each into one question for MIT Krillion (a daily trivia game for MIT students: "Name ...", 25 seconds, '
             'rarer correct answers score more), or skip it if it would not make a fun, clear question with many '
             'answers students know (skip administrative categories, one-off events, people\'s names, vague '
             'categories). Write plain student language; say "at MIT" or "near MIT" when needed. For each kept '
             'pattern rate 0-10: accessibility (could an ordinary MIT student name one in 25 s), entertainment, '
             'specificity (does being at MIT help), ambiguity (unclear what counts, 0 = clear).')


def verbalize(patterns, log=print):
    """[{"idea", "pattern", "seeds", "scores"}] for the patterns worth asking about (one LLM request per 20)."""
    import propose_questions as pq
    out = []
    for start in range(0, len(patterns), 20):
        part = patterns[start:start + 20]
        listing = '\n'.join(f'{n}. {describe(p)}: ' + '; '.join(p['entities'][:10]) for n, p in enumerate(part, 1))
        try:
            reply = pq.ask([{'role': 'system', 'content': 'Reply with JSON only.'},
                            {'role': 'user', 'content': VERBALIZE + '\n\n' + listing + '\n\nJSON: {"questions": [{"n": 1, '
                             '"skip": false, "question": "Name ...", "accessibility": 0, "entertainment": 0, '
                             '"specificity": 0, "ambiguity": 0}]}'}])
        except OSError as exc:
            log(f'Pattern wording stopped: {exc}')
            break
        for q in reply.get('questions', []) if isinstance(reply, dict) else []:
            try:
                p = part[int(q.get('n')) - 1]
            except (TypeError, ValueError, IndexError):
                continue
            text = str(q.get('question', '')).strip()
            if q.get('skip') or not good_wording(text):
                continue
            out.append({'idea': text, 'origin': 'knowledge pattern', 'pattern': describe(p), 'seeds': p['entities'][:40],
                        'scores': {k: q.get(k) for k in ('accessibility', 'entertainment', 'specificity', 'ambiguity')}})
    return out


# ---- 2. cluster proposals ---------------------------------------------------------------------------------
PROPOSE = ('These passages were written by MIT students about one part of MIT life ({label}; subtopics: {subtopics}). '
           'Facts already known there: {facts}. Propose up to {n} questions for MIT Krillion, a daily trivia game for MIT '
           'students: 25 seconds to type one answer, rarer correct answers score more.\n'
           'Good questions are short (at most 9 words) and name a concrete category with many specific answers that '
           'students know and write about: "Name an MIT a cappella group.", "Name a dining hall at MIT.", "Name a class '
           'known by its nickname.", "Name a hack on the Great Dome.", "Name a place near MIT for late-night food.", '
           '"Name a Mystery Hunt tradition."\n'
           'Never ask for strategies, challenges, experiences, reasons, opinions, "common" or "notable" things, '
           'people\'s names, administrative programs or offices, or anything needing a sentence to answer. Every answer '
           'must be a short proper name. Rate each 0-10: accessibility, entertainment, specificity (does being at MIT '
           'help), ambiguity (0 = clear).')
MAX_WORDS = 12
BANNED = re.compile(r'\b(?:strateg|challeng|experienc|reason|common|notable|tips?|ways?|considerations?|advice|'
                    r'resources? or|programs? or pathways?)\w*', re.I)


def good_wording(text):
    """Short, concrete questions only (a filter on every LLM-proposed idea)."""
    return text.startswith('Name') and len(text.split()) <= MAX_WORDS and not BANNED.search(text)


def propose_from_cluster(cluster_id, n=5, db=None, pdb=None, log=print):
    import propose_questions as pq
    import random
    db, pdb = db or knowledge.connect(), pdb or retrieval.connect()
    row = db.execute('SELECT label, subtopics FROM clusters WHERE id=?', (cluster_id,)).fetchone()
    if not row:
        return []
    ids = [p for (p,) in db.execute('SELECT passage_id FROM passage_cluster WHERE cluster_id=? ORDER BY RANDOM() LIMIT 14',
                                    (cluster_id,))]
    sample = retrieval.passages(ids, pdb)
    facts = db.execute('SELECT e.name, o.predicate, o.object FROM observations o JOIN entities e ON e.id=o.entity_id '
                       'JOIN passage_cluster c ON c.passage_id = o.passage_id WHERE c.cluster_id=? ORDER BY RANDOM() LIMIT 25',
                       (cluster_id,)).fetchall()
    prompt = PROPOSE.format(label=row[0] or 'unlabelled', subtopics=', '.join(json.loads(row[1] or '[]')) or '-', n=n,
                            facts='; '.join(f'{a} {b} {c}' for a, b, c in facts) or 'none yet')
    try:
        reply = pq.ask([{'role': 'system', 'content': 'You invent questions for an MIT trivia game. Reply with JSON only.'},
                        {'role': 'user', 'content': prompt + '\n\nPassages:\n' + '\n'.join(f'- {p["text"][:500]}' for p in sample)
                         + '\n\nJSON: {"questions": [{"question": "Name ...", "accessibility": 0, "entertainment": 0, '
                           '"specificity": 0, "ambiguity": 0}]}'}])
    except OSError as exc:
        log(f'Cluster proposals stopped: {exc}')
        return []
    db.execute('UPDATE clusters SET explored=explored+1 WHERE id=?', (cluster_id,))
    db.commit()
    return [{'idea': str(q['question']).strip(), 'origin': f'cluster: {row[0]}', 'cluster': cluster_id, 'seeds': [],
             'scores': {k: q.get(k) for k in ('accessibility', 'entertainment', 'specificity', 'ambiguity')}}
            for q in (reply.get('questions', []) if isinstance(reply, dict) else [])
            if isinstance(q, dict) and good_wording(str(q.get('question', '')).strip())][:n]


# ---- 3. expansion -------------------------------------------------------------------------------------------
EXPAND = ('These MIT Krillion questions worked (each with some of its verified answers). For each, propose up to 2 '
          'related questions: narrower, broader, a related category, or the reverse relation. Never add arbitrary '
          'years, spelling constraints or administrative categories. Each must be a clear category students know.')


def expand(questions, log=print):
    import propose_questions as pq
    if not questions:
        return []
    listing = '\n'.join(f'- "{q["prompt"]}": ' + '; '.join(a['name'] for a in q['answers'][:8]) for q in questions)
    try:
        reply = pq.ask([{'role': 'system', 'content': 'Reply with JSON only.'},
                        {'role': 'user', 'content': EXPAND + '\n\n' + listing + '\n\nJSON: {"questions": [{"question": "Name ...", '
                         '"from": "the original question", "accessibility": 0, "entertainment": 0, "specificity": 0, "ambiguity": 0}]}'}])
    except OSError as exc:
        log(f'Expansion stopped: {exc}')
        return []
    return [{'idea': str(q['question']).strip(), 'origin': f'expansion of: {q.get("from", "")}'[:120], 'seeds': [],
             'scores': {k: q.get(k) for k in ('accessibility', 'entertainment', 'specificity', 'ambiguity')}}
            for q in (reply.get('questions', []) if isinstance(reply, dict) else [])
            if isinstance(q, dict) and good_wording(str(q.get('question', '')).strip())]


# ---- priority and novelty ---------------------------------------------------------------------------------
def _score(value, default=5):
    try:
        return max(0.0, min(10.0, float(value))) / 10
    except (TypeError, ValueError):
        return default / 10


def prioritize(ideas, existing_prompts, existing_answers=(), db=None):
    """Drop near-duplicates of existing questions; give the rest a priority (0-1). existing_answers: [set of
    answer keys] per existing question."""
    import numpy as np
    db = db or knowledge.connect()
    texts = [i['idea'] for i in ideas]
    if not texts:
        return []
    known = list(dict.fromkeys(p for p in existing_prompts if p))
    vecs = retrieval.embed(texts, query=True)
    old = retrieval.embed(known, query=True) if known else np.zeros((0, vecs.shape[1]), dtype='float32')
    explored = dict(db.execute('SELECT id, explored FROM clusters'))
    most = max(explored.values(), default=0) or 1
    kept, kept_vecs = [], []
    for idea, v in zip(ideas, vecs):
        near = float((old @ v).max()) if len(old) else 0.0
        near = max([near] + [float(k @ v) for k in kept_vecs])
        if near >= NEAR_DUPLICATE:
            continue
        seeds = {knowledge.entity_key(s) for s in idea.get('seeds', [])}
        if seeds and any(len(seeds & a) / len(seeds) >= ANSWER_OVERLAP for a in existing_answers if a):
            continue
        s = idea.get('scores', {})
        features = {'accessibility': _score(s.get('accessibility')), 'entertainment': _score(s.get('entertainment')),
                    'novelty': 1 - max(0.0, near), 'support': min(1.0, len(seeds) / 12) if seeds else 0.3,
                    'specificity': _score(s.get('specificity')),
                    'underexplored': 1 - explored.get(idea.get('cluster'), most) / most if 'cluster' in idea else 0.0}
        priority = sum(WEIGHTS[k] * v for k, v in features.items()) - 0.15 * _score(s.get('ambiguity'), 3)
        kept.append(dict(idea, priority=round(priority, 3)))
        kept_vecs.append(v)
    return sorted(kept, key=lambda i: -i['priority'])


def propose(existing_prompts, existing_answers=(), clusters=2, grow=80, log=print):
    """One frontier step: read more passages, mine and word patterns, propose from the least-explored clusters,
    prioritise. Returns ideas (highest priority first)."""
    db = knowledge.connect()
    if grow:
        knowledge.grow(grow, db, log=log)
    seen = set(existing_prompts)
    mined = [p for p in mine(db)]
    ideas = verbalize(mined[:60], log=log) if mined else []
    for (cid,) in db.execute('SELECT id FROM clusters WHERE relevant=1 ORDER BY explored, RANDOM() LIMIT ?', (clusters,)).fetchall():
        ideas += propose_from_cluster(cid, db=db, log=log)
    ideas = [i for i in ideas if i['idea'] not in seen]
    ranked = prioritize(ideas, existing_prompts, existing_answers, db)
    log(f'Frontier: {len(mined)} mined patterns, {len(ideas)} ideas, {len(ranked)} new after the novelty check')
    return ranked
