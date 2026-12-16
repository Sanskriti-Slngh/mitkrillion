#!/usr/bin/env python3
"""Compare simple answer judges with the current pipeline (verifier.py) on the labelled benchmark
(data/judge/benchmark.json). Each experiment is one gpt-5.4-mini prompt; they differ only in what it is given:

  A  question and answer only (the model's own knowledge)
  B  + the question's rules (what_counts) and its reference answers by tier
  B+ B with reasoning "low" instead of "none"
  C  B + our own evidence (student-writing passages, Wikipedia)
  D  B + a web search, always
  E  B first; a web search and a second call only when B says SEARCH_REQUIRED
  I  evidence-based escalation: our own evidence first, judged by what the evidence shows (SUPPORTED / CONTRADICTED,
     each with cited evidence, else NOT_ESTABLISHED); a web search whenever it is not established, never on the
     model's say-so. Accepted only when supported with a citation.
  I-low  I with OpenAI's search at search_context_size "low" (the nearest thing to snippets without a search API)

Scoring: "listed" and "valid" both count as accepted; SEARCH_REQUIRED without a search counts as rejected.
Searches are done once per answer and shared by D and E (E is charged the search's measured time).

    python3 judge_experiments.py              # every experiment
    python3 judge_experiments.py A B E        # some
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
CASES = ROOT / 'data' / 'judge' / 'benchmark.json'
CASES_PATH = None
TIER_NAMES = {10: 'FROSH', 30: 'SOPHOMORE', 60: 'JUNIOR', 85: 'SENIOR', 100: 'BRASS RAT'}

PROMPT = """You judge answers in an MIT trivia game. Players type one answer to a question.

Question: {question}
{rules}{reference}
Player answer: {answer}
{evidence}
Decide whether the answer is correct. Allow nicknames, abbreviations and minor typos.
If you are not sure it is factually correct or not, say SEARCH_REQUIRED{no_search}. Do not guess.
If correct, rate how likely an MIT student is to think of it (FROSH = most common ... SENIOR = rare).

JSON: {{"canonical_answer": "...", "verdict": "VALID | INVALID | SEARCH_REQUIRED", "tier": "FROSH | SOPHOMORE | JUNIOR | SENIOR | null", "reason": "short"}}"""


EVIDENCE_PROMPT = """You judge answers in an MIT trivia game from evidence. Players type one answer to a question.

Question: {question}
{rules}{reference}
Player answer: {answer}
{evidence}
Judge ONLY what the evidence shows, never your memory. Allow nicknames, abbreviations and minor typos.
SUPPORTED: the evidence shows the answer fits the question (cite the numbers).
CONTRADICTED: the evidence shows it does not fit (cite the numbers), e.g. it is a Green Line stop, it is a chain
restaurant and not a truck, the person studied elsewhere and never at MIT.
NOT_ESTABLISHED: the evidence does not settle it either way. Not finding something is not a contradiction.
If supported, rate how likely an MIT student is to think of it (FROSH = most common ... SENIOR = rare).

JSON: {{"canonical_answer": "...", "verdict": "SUPPORTED | CONTRADICTED | NOT_ESTABLISHED", "evidence": [1], "tier": "FROSH | SOPHOMORE | JUNIOR | SENIOR | null", "reason": "short"}}"""


def by_evidence(fill, rows, effort):
    """VALID / INVALID / SEARCH_REQUIRED from what the evidence shows; a verdict without a valid citation does not count."""
    reply = ask(EVIDENCE_PROMPT.format(**dict(fill, evidence=evidence_text(rows))), effort)
    cited = any(isinstance(i, int) and 1 <= i <= len(rows) for i in (reply.get('evidence') or []))
    verdict = reply.get('verdict')
    return dict(reply, verdict='VALID' if verdict == 'SUPPORTED' and cited else 'INVALID' if verdict == 'CONTRADICTED' and cited
                else 'SEARCH_REQUIRED')


def setup():
    import families
    specs = {s.prompt: s for s in families.discovered_specs()}
    discovered = {d['prompt']: d for d in json.loads((ROOT / 'data/proposals/discovered.json').read_text(encoding='utf-8'))}
    return specs, discovered


def reference(spec):
    import families
    names = [e.aliases[0] for e in spec.entries]
    tiers = {}
    for name, points in zip(names, families.assign_tiers(len(names))):
        tiers.setdefault(TIER_NAMES[points], []).append(name)
    return '\nReference answers already on the list, by tier:\n' + '\n'.join(f'{t}: {", ".join(v)}' for t, v in tiers.items()) + '\n'


def ask(text, effort='none'):
    import propose_questions as pq
    import verifier
    return pq.ask([{'role': 'system', 'content': 'Reply with JSON only.'}, {'role': 'user', 'content': text}],
                  pq.api_key('openai'), model=verifier.model(), provider='openai', effort=effort)


def evidence_text(rows):
    return '\nEvidence:\n' + ('\n'.join(f'[{n}] ({r["source"]}: {r["title"][:80]}) {r["text"][:1400]}' for n, r in enumerate(rows, 1))
                              or 'none') + '\n'


_SEARCHES, _SEARCH_LOCK = {}, threading.Lock()


def search(question, answer, context=None):
    """(results, seconds) of one web search, done once per answer (and context size)."""
    import re
    import verifier
    with _SEARCH_LOCK:
        if (answer, context) in _SEARCHES:
            return _SEARCHES[(answer, context)]
    topic = re.sub(r'^Name (?:an?|the|one|some) ', '', question).rstrip('.')
    started = time.time()
    try:
        rows = verifier.web_search(f'"{answer}" {topic} MIT Cambridge', answer, context=context)
    except Exception:  # noqa: BLE001
        rows = []
    out = (rows, time.time() - started)
    with _SEARCH_LOCK:
        _SEARCHES[(answer, context)] = out
    return out


def judge(kind, case, spec, rules):
    import verifier
    q, a = case['question'], case['answer']
    fill = dict(question=q, answer=a, rules='', reference='', evidence='', no_search='')
    if kind != 'A':
        fill.update(rules=f'What counts: {rules}\n' if rules else '', reference=reference(spec))
    started, extra = time.time(), 0.0
    effort = 'low' if kind == 'B+' else 'none'
    if kind == 'C':
        fill['evidence'] = evidence_text(verifier.local_evidence({'prompt': q}, [a]))
    if kind == 'D':
        rows, extra = search(q, a)
        fill.update(evidence=evidence_text(rows), no_search=' only if the evidence does not settle it')
    if kind in ('I', 'I-low'):
        import exact_checks
        ruled = exact_checks.check({'prompt': q}, a, [e.aliases[0] for e in spec.entries])
        if ruled:                                     # the same exact checks as the live judge
            return {'verdict': 'INVALID' if ruled['overall'] == 'INVALID' else 'VALID', 'reason': ruled['reason']}, time.time() - started
        local = verifier.local_evidence({'prompt': q}, [a])
        reply = by_evidence(fill, local, effort) if local else {'verdict': 'SEARCH_REQUIRED'}
        if reply['verdict'] == 'SEARCH_REQUIRED':
            rows, extra = search(q, a, 'low' if kind == 'I-low' else None)
            reply = dict(by_evidence(fill, local + rows, effort), searched=True)
            if reply['verdict'] == 'SEARCH_REQUIRED':
                reply['verdict'] = 'INVALID'          # still not established after the web: a miss
        return reply, time.time() - started
    reply = ask(PROMPT.format(**fill), effort)
    if kind == 'E' and reply.get('verdict') == 'SEARCH_REQUIRED':
        rows, extra = search(q, a)
        fill.update(evidence=evidence_text(rows), no_search=' only if the evidence does not settle it')
        reply = dict(ask(PROMPT.format(**fill), effort), searched=True)
    return reply, time.time() - started + (extra if kind in ('D', 'E') and extra else 0)


def run(kinds, log=print):
    import game
    import generate_daily as gen
    import propose_questions as pq
    specs, discovered = setup()
    cases = []
    for c in json.loads(Path(CASES_PATH or CASES).read_text(encoding='utf-8')):
        spec = specs.get(c['question'])
        if not spec or c['expect'] == 'ambiguous':
            continue
        qd = dict(gen.planned_question(spec), answers=[[e.aliases, 10, {}] for e in spec.entries])
        if game.match(qd, c['answer']) is not None and c['expect'] != 'listed':
            continue
        cases.append((c, spec, (discovered.get(c['question']) or {}).get('what_counts', '')))
    summary = []
    pq.FORCED_PURPOSE = 'benchmark'          # never counted against the live judge's daily cap
    for kind in kinds:
        spent = pq.spent_openai()[0]
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda x: (x[0],) + judge(kind, *x), cases))
        tally = {'right': 0, 'accepted_wrong': 0, 'rejected_right': 0}
        searched, times = 0, []
        for c, reply, seconds in results:
            accepted = reply.get('verdict') == 'VALID'
            should = c['expect'] in ('valid', 'listed')
            tally['right' if accepted == should else 'accepted_wrong' if accepted else 'rejected_right'] += 1
            searched += bool(reply.get('searched')) or kind == 'D'
            times.append(seconds)
            if accepted != should:
                log(f'  {kind} ✗ {c["answer"]:<20} expect {c["expect"]:<7} got {reply.get("verdict")}  {seconds:.1f}s  '
                    f'{c["question"][:40]}  — {str(reply.get("reason", ""))[:90]}')
        times.sort()
        row = (f'{kind:<3} {tally["right"]}/{len(results)} right; wrong accepted {tally["accepted_wrong"]}; right rejected '
               f'{tally["rejected_right"]}; searched {searched}; median {times[len(times) // 2]:.1f}s; '
               f'slowest {times[-1]:.1f}s; OpenAI ${pq.spent_openai()[0] - spent:.3f}')
        summary.append(row)
        log(row + '\n')
    log('\n'.join(summary))


if __name__ == '__main__':
    args = sys.argv[1:]
    if '--cases' in args:
        CASES_PATH = args.pop(args.index('--cases') + 1)
        args.remove('--cases')
    run(args or ['A', 'B', 'B+', 'C', 'D', 'E'])
