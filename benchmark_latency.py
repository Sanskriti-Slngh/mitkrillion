#!/usr/bin/env python3
"""How fast players get a reply, measured apart from how long the checks take.

Simulates PLAYERS players typing the same answers at the same time (the labelled cases in data/judge/heldout.json,
or --cases), through the real game: game.answer() for every submission and the background workers (judging.py)
with the real judge on an empty verdict cache. Reports:
* acknowledgment: server time from a submission to its reply (never waits for a check);
* verification: from submission until the player's answer was settled (queue wait included), and the checks
  themselves (one per distinct answer, however many players typed it);
* how many checks ran for how many submissions.

    python3 benchmark_latency.py --cases data/judge/heldout.json --max 20 --players 10
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * q))] if values else 0.0


def run(cases_path, max_cases, players, log=print):
    import families
    import game
    import generate_daily as gen
    import judging
    import propose_questions as pq
    import verifier
    specs = {s.prompt: s for s in families.discovered_specs()}
    cases = [c for c in json.loads(Path(cases_path).read_text(encoding='utf-8')) if c['question'] in specs][:max_cases]
    by_question = {}
    for c in cases:
        by_question.setdefault(c['question'], []).append(c['answer'])
    today = dt.date.today().isoformat()
    packs = {}
    for n, prompt in enumerate(by_question):
        spec = specs[prompt]
        q = dict(gen.planned_question(spec), answers=[[e.aliases, 10, {'id': e.key}] for e in spec.entries])
        packs[prompt] = {'id': f'latency-{n}', 'date': today, 'questions': [q]}
    spent = pq.spent_openai()[0]
    pq.FORCED_PURPOSE = 'benchmark'          # all threads: never counted against the live judge's cap
    with pq.purpose('benchmark'), tempfile.TemporaryDirectory() as tmp, \
         patch.object(judging, 'DB', Path(tmp) / 'jobs.sqlite'), \
         patch.object(verifier, 'DB', Path(tmp) / 'verifier.sqlite'), \
         patch.object(verifier, 'REVIEW', Path(tmp) / 'review.jsonl'):
        acks, submitted, lock = [], {}, threading.Lock()
        judging.warm()                       # as the server does at start
        judging.start(log=lambda m: None)

        def play(player):
            for prompt, answers in by_question.items():
                pack = packs[prompt]
                game.start_round(pack, player, 0, tmp)
                for answer in answers[:judging.PENDING_PER_ROUND]:
                    began = time.perf_counter()
                    try:
                        reply = game.answer(pack, player, 0, answer, stats_dir=tmp)
                    except game.GameError:
                        continue
                    with lock:
                        acks.append(time.perf_counter() - began)
                        if reply['status'] == 'pending':
                            submitted[(pack['id'], player, answer)] = time.time()
                    if reply['status'] == 'hit':
                        break                      # the round ended

        started = time.time()
        with ThreadPoolExecutor(players) as pool:
            list(pool.map(play, [f'latency-player-{i:03d}' for i in range(players)]))
        log(f'{len(acks)} submissions from {players} players in {time.time() - started:.1f} s; '
            f'{len(submitted)} went to background checks')
        settled = {}
        deadline = time.time() + 180
        while len(settled) < len(submitted) and time.time() < deadline:
            for (pack_id, player, answer), at in submitted.items():
                if (pack_id, player, answer) in settled:
                    continue
                pack = next(p for p in packs.values() if p['id'] == pack_id)
                view = game.state(pack, player, tmp)
                checks = (view.get('current') or {}).get('checks') or (view['rounds'][0].get('checks', []) if view['rounds'] else [])
                state = next((c['state'] for c in checks if c['text'] == answer), None)
                if state and state != 'pending':
                    settled[(pack_id, player, answer)] = time.time() - at
                elif view['rounds'] and not view['rounds'][0].get('pending') and state is None:
                    settled[(pack_id, player, answer)] = time.time() - at
            time.sleep(0.2)
        judging._STOP.set()
        metrics = [json.loads(line) for f in Path(tmp, 'judge-metrics').glob('*.jsonl') for line in f.read_text().splitlines() if line.strip()]
        db = judging.connect()
        jobs = db.execute('SELECT status, finished - created, path, finished - started FROM jobs').fetchall()
    checks = [j[1] for j in jobs if j[1] is not None]
    running = [j[3] for j in jobs if j[3] is not None]
    log(f'\nacknowledgment (server reply to a submission): median {pct(acks, 0.5) * 1000:.0f} ms, '
        f'95% within {pct(acks, 0.95) * 1000:.0f} ms, slowest {max(acks) * 1000:.0f} ms')
    log(f'verification (submission until settled, {len(settled)} of {len(submitted)} settled): '
        f'median {pct(list(settled.values()), 0.5):.1f} s, 95% within {pct(list(settled.values()), 0.95):.1f} s, '
        f'slowest {max(settled.values(), default=0):.1f} s')
    log(f'checks: {len(jobs)} for {len(submitted)} pending submissions (identical answers share one); '
        f'from queued to done median {pct(checks, 0.5):.1f} s, slowest {max(checks, default=0):.1f} s; '
        f'running time alone median {pct(running, 0.5):.1f} s, slowest {max(running, default=0):.1f} s; '
        f'paths {dict((p, sum(1 for j in jobs if j[2] == p)) for p in {j[2] for j in jobs})}; '
        f'OpenAI ${pq.spent_openai()[0] - spent:.3f}')
    acks = [m for m in metrics if m.get('kind') == 'ack']
    log('how submissions were answered: ' + ', '.join(f'{p} {sum(1 for m in acks if m["path"] == p)}' for p in sorted({m['path'] for m in acks})))
    verify = [m for m in metrics if m.get('kind') == 'verify']
    for stage in ('preflight_ms', 'exact_cache_ms', 'criteria_ms', 'corpus_retrieval_ms', 'wikipedia_ms', 'adjudication_ms',
                  'web_search_ms', 'total_verification_ms'):
        values = [m[stage] for m in verify if stage in m]
        if values:
            log(f'  {stage:<22} median {pct(values, 0.5):>6.0f} ms, slowest {max(values):>6.0f} ms  ({len(values)} checks)')
    providers = sorted({m['search_provider'] for m in verify if m.get('search_provider')})
    if providers:
        log(f'  search provider: {", ".join(providers)}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--cases', default=str(ROOT / 'data' / 'judge' / 'heldout.json'))
    parser.add_argument('--max', type=int, default=20)
    parser.add_argument('--players', type=int, default=10)
    args = parser.parse_args()
    run(args.cases, args.max, args.players)
