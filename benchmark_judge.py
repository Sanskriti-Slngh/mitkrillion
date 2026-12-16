#!/usr/bin/env python3
"""Benchmark the answer judge on labelled answers: precision (wrong answers accepted) matters most, then recall
(right answers rejected), then cost and time. Cases: data/judge/benchmark.json, a list of
{"question": prompt of a question in the bank, "answer": what a player types, "expect": "valid" | "invalid" | "listed"}.
Cases whose answer is already on the question's list (when "valid" is expected) are skipped.

    python3 benchmark_judge.py              # the current judge (verifier)
    python3 benchmark_judge.py --liquid     # the previous judge (Liquid d1.3), for comparison
    python3 benchmark_judge.py --effort low # the verifier with another reasoning effort (default: VERIFIER_EFFORT)
    python3 benchmark_judge.py --cases data/judge/heldout.json   # the held-out set (never tuned against)
Cases may carry a "category" (results are broken down by it) and expect "ambiguous" (reported, not scored).
Each run starts with an empty verdict and evidence cache (and leaves the live one alone), so times are real.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
CASES = ROOT / 'data' / 'judge' / 'benchmark.json'


def run(liquid=False, log=print, effort=None, cases_path=None):
    import corpus
    import families
    import game
    import generate_daily as gen
    import judge
    import propose_questions as pq
    import verifier
    judge._CORPUS = corpus.Corpus()
    specs = {s.prompt: s for s in families.discovered_specs()}
    cases = json.loads(Path(cases_path or CASES).read_text(encoding='utf-8'))
    tally, rows = {'right': 0, 'accepted_wrong': 0, 'rejected_right': 0, 'other': 0}, []
    by_category, ambiguous, tiers = {}, [], {}
    spent = pq.spent_openai()[0]
    pq.FORCED_PURPOSE = 'benchmark'          # all threads: never counted against the live judge's cap
    with pq.purpose('benchmark'), tempfile.TemporaryDirectory() as stats, \
         patch.object(verifier, 'DB', Path(stats) / 'verifier.sqlite'), \
         patch.object(verifier, 'REVIEW', Path(stats) / 'review.jsonl'), \
         patch.object(verifier, 'effort', (lambda: effort) if effort else verifier.effort):
        for c in cases:
            spec = specs.get(c['question'])
            if not spec:
                log(f'  (no question "{c["question"]}" in the bank)')
                continue
            q = dict(gen.planned_question(spec), answers=[[e.aliases, 10, {'id': e.key}] for e in spec.entries])
            pack = {'id': 'bench', 'date': '2026-12-15', 'questions': [q]}
            if game.match(q, c['answer']) is not None and c['expect'] != 'listed':
                continue
            started = time.time()
            with patch.object(verifier, 'enabled', return_value=not liquid):
                v = judge.decide(pack, 0, c['answer'], stats_dir=stats)
            got = {'new': 'valid', 'listed': 'listed'}.get(v['kind'], 'invalid')
            if game.match(q, c['answer']) is not None:
                got = 'listed'
            seconds = round(time.time() - started, 1)
            if c['expect'] == 'ambiguous':
                ambiguous.append(f"  {c['answer']:<22} got {got:<7} {seconds:>4}s  {c['question'][:44]}  "
                                 f"[{v.get('basis', '')}] {v.get('reason', v.get('name', ''))[:90]}")
                continue
            ok = got == c['expect']
            if got == 'valid' and v.get('tier'):
                tiers.setdefault(c.get('category', 'all'), []).append(v['tier'])
            cat = by_category.setdefault(c.get('category', 'all'), {'n': 0, 'right': 0, 'accepted_wrong': 0, 'rejected_right': 0})
            key = 'right' if ok else 'accepted_wrong' if got in ('valid', 'listed') and c['expect'] == 'invalid' else \
                  'rejected_right' if got == 'invalid' else 'other'
            tally[key] += 1
            cat['n'] += 1
            if key in cat:
                cat[key] += 1
            rows.append((ok, c['question'][:48], c['answer'], c['expect'], got, seconds, v.get('basis', '')))
            log(f"{'✓' if ok else '✗'} {c['answer']:<22} expect {c['expect']:<7} got {got:<7} {rows[-1][5]:>4}s  {c['question'][:44]}  [{v.get('basis', '')}]")
    total = sum(tally.values())
    name = 'Liquid d1.3' if liquid else f'verifier ({verifier.model()}, reasoning {effort or verifier.effort()})'
    log(f"\n{name}: {tally['right']}/{total} right; "
        f"wrong answers accepted: {tally['accepted_wrong']}; right answers rejected: {tally['rejected_right']}; "
        f"other: {tally['other']}; OpenAI ${pq.spent_openai()[0] - spent:.3f}; "
        f"median {sorted(r[5] for r in rows)[len(rows) // 2] if rows else 0}s; slowest {max((r[5] for r in rows), default=0)}s")
    invalid = sum(1 for c in cases if c['expect'] == 'invalid' and any(r[2] == c['answer'] for r in rows))
    valid = sum(1 for c in cases if c['expect'] in ('valid', 'listed') and any(r[2] == c['answer'] for r in rows))
    log(f"false acceptance rate {tally['accepted_wrong']}/{invalid}; false rejection rate {tally['rejected_right']}/{valid}; "
        f"exact checks decided {sum('exact check' in str(r[6]) for r in rows)}; web searches {sum('web' in str(r[6]) for r in rows)}")
    if len(by_category) > 1:
        for name_, c in by_category.items():
            log(f"  {name_:<16} {c['right']}/{c['n']} right; wrong accepted {c['accepted_wrong']}; right rejected {c['rejected_right']}")
    for name_, found in tiers.items():
        log(f"  tiers given to accepted {name_} answers: " + ', '.join(f'{t} {found.count(t)}' for t in dict.fromkeys(found)))
    if ambiguous:
        log('ambiguous (not scored):\n' + '\n'.join(ambiguous))
    return tally, rows


if __name__ == '__main__':
    arg = lambda flag: sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None
    run(liquid='--liquid' in sys.argv, effort=arg('--effort'), cases_path=arg('--cases'))
