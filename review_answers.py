#!/usr/bin/env python3
"""Review answers players typed that were not accepted, and grow the answer lists.

  python3 review_answers.py                     # most common unaccepted answers, with the closest listed answer
  python3 review_answers.py --alias ID "text"   # accept "text" as a spelling of answer ID from now on
  python3 review_answers.py --stats             # answers with the most player data

Accepted spellings live in data/community/aliases.json and apply to every future
question containing that answer (answer ids look like wd:Q39246, hack:2002/eye_of_sauron,
club:52604).
"""
from __future__ import annotations

import argparse
import collections
import difflib
import json
from pathlib import Path

import answer_stats
from families import normalize
from generate_daily import PACKS


def load_misses(stats_dir=answer_stats.STATS):
    path = Path(stats_dir) / 'misses.jsonl'
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding='utf-8').splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def answers_by_question(pack_dir=PACKS):
    out = {}
    for path in sorted(Path(pack_dir).glob('*.json')):
        pack = json.loads(path.read_text(encoding='utf-8'))
        for q in pack['questions']:
            out[q.get('id') or q['category']] = q
    return out


def report(limit=40):
    misses = load_misses()
    if not misses:
        print('No unaccepted answers recorded yet.')
        return
    questions = answers_by_question()
    counts = collections.Counter((m['question'], normalize(m['text'])) for m in misses)
    for (qid, text), n in counts.most_common(limit):
        q = questions.get(qid)
        hint = ''
        if q:
            names = {normalize(a): (meta.get('id') or a, a) for aliases, _, meta in q['answers'] for a in aliases}
            close = difflib.get_close_matches(text, list(names), n=1, cutoff=0.6)
            if close:
                hint = f'  ~ closest: {names[close[0]][1]!r} (id {names[close[0]][0]})'
        print(f'{n:>4} × {text!r} for {qid}{hint}')


def add_alias(answer_id, text):
    path = answer_stats.COMMUNITY / 'aliases.json'
    aliases = answer_stats.load_aliases()
    current = aliases.setdefault(answer_id, [])
    if normalize(text) not in {normalize(a) for a in current}:
        current.append(text)
    answer_stats._write_json(path, aliases)
    print(f'{answer_id} now also accepts: {", ".join(current)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--alias', nargs=2, metavar=('ANSWER_ID', 'TEXT'))
    parser.add_argument('--stats', action='store_true')
    parser.add_argument('--limit', type=int, default=40)
    args = parser.parse_args()
    if args.alias:
        add_alias(*args.alias)
    elif args.stats:
        stats = answer_stats.load_stats()
        for key, row in sorted(stats.items(), key=lambda kv: -kv[1]['offered'])[:args.limit]:
            print(f'{key:<40} offered {row["offered"]:>5}  picked {row["picked"]:>5}  ({row["picked"] / max(row["offered"], 1):.0%})')
    else:
        report(args.limit)


if __name__ == '__main__':
    main()
