#!/usr/bin/env python3
"""Build each day's MIT pack: seven questions, most of them answerable by anyone at MIT.

Every answer set comes from a source (MIT's own pages, the catalog, MIT Engage, Wikipedia,
Wikidata, the Hack Gallery, MIT News). Whether a question is "everyday" or "deep" is
measured, not labelled: a question is everyday when enough of its answers turn up in what
MIT students write (the MIT Admissions blogs, see corpus.py).

Each day has EVERYDAY_PER_DAY everyday questions (spread across topics: at most one
per-course professor or class question, one club question, and so on) and the rest deep
questions from different families. A question is skipped if its id or prompt was published
before, if its prompt is a near-paraphrase of a published one, or if more than half of its
answers already appeared in one earlier question. Questions never repeat: when unused
everyday questions run short, deep questions fill the day, and when nothing unused is left
the generator refuses (OutOfQuestions) instead of reusing anything. Watch the runway with
--inventory.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import unicodedata
import urllib.parse
from zoneinfo import ZoneInfo

import answer_stats
import families
import quality
import mit_bank
from sources import Sources

ROOT = Path(__file__).resolve().parent
PACKS = ROOT / 'data' / 'packs-v2'
LEGACY_PACKS = ROOT / 'data' / 'packs'
RETIRED_PACKS = ROOT / 'data' / 'packs-retired'   # replaced packs: their questions still count as asked
QUESTIONS_PER_DAY = 7
EVERYDAY_PER_DAY = 5
NEAR_DUPLICATE = 0.8   # prompts sharing this fraction of their content words count as the same question


class OutOfQuestions(RuntimeError):
    """Fewer than seven never-asked questions are available; nothing is reused."""
MAX_OVERLAP_WITH_PAST = 0.5
MAX_OVERLAP_SAME_DAY = 0.3


def normalize_alias(value):
    value = unicodedata.normalize('NFKD', value.lower()).replace("'", '').replace('’', '')
    return re.sub(r'[^a-z0-9+πφ]+', ' ', value).strip()


TRUSTED_HOSTS = ('en.wikipedia.org', 'mitadmissions.org', 'thetech.com', 'www.openstreetmap.org', 'mit.edu', 'www.wikidata.org', 'query.wikidata.org')


def trusted_source(value):
    try:
        url = urllib.parse.urlsplit(value)
        host = url.hostname or ''
        return url.scheme == 'https' and (host in TRUSTED_HOSTS or host.endswith('.mit.edu'))
    except (TypeError, ValueError):
        return False


def validate_question(q):
    required = {10: 2 if len(q.get('answers', [])) > 6 else 1, 30: 1, 60: 2, 85: 1, 100: 1}   # six answers: one FROSH
    if not q.get('prompt') or not trusted_source(q.get('source', {}).get('url', '')):
        raise ValueError('Every question needs a prompt and a trusted source')
    totals = {key: 0 for key in required}
    aliases_seen = {}
    previous = None
    for index, answer in enumerate(q.get('answers', [])):
        if len(answer) != 3:
            raise ValueError('Each answer needs aliases, points, and source metadata')
        aliases, points, metadata = answer
        if not aliases or points not in required or not trusted_source(metadata.get('url', '')):
            raise ValueError('Invalid answer, score, or source')
        if previous is not None and points < previous:
            raise ValueError('Answers must run from most common (fewest points) to least common')
        previous = points
        totals[points] += 1
        for alias in aliases:
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError('Invalid answer alias')
            key = normalize_alias(alias)
            if key in aliases_seen and aliases_seen[key] != index:
                raise ValueError(f'Ambiguous answer alias: {alias}')
            aliases_seen[key] = index
    if totals[100] != 1 or any(totals[k] < required[k] for k in (10, 30, 60, 85)):
        raise ValueError(f'Missing required answer tiers: {totals}')


def validate_pack(pack, day):
    if pack.get('date') != day.isoformat() or len(pack.get('questions', [])) != QUESTIONS_PER_DAY:
        raise ValueError('A daily pack must contain exactly seven questions for its date')
    for q in pack['questions']:
        validate_question(q)


# ---- history ---------------------------------------------------------------------
def load_history(day, pack_dirs=(PACKS, LEGACY_PACKS, RETIRED_PACKS)):
    """Questions published on other days, oldest first: [(date, question)]."""
    seen = []
    for directory in pack_dirs:
        for path in sorted(Path(directory).glob('*.json')) if Path(directory).exists() else []:
            if path.stem == day.isoformat():
                continue
            try:
                pack = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            for q in pack.get('questions', []):
                seen.append((pack.get('date', path.stem), q))
    return sorted(seen, key=lambda item: item[0])


def question_id(q):
    return q.get('id') or 'legacy:' + hashlib.sha256(q['prompt'].encode()).hexdigest()[:12]


# ---- selection -------------------------------------------------------------------
def fresh_specs(specs_by_family, history):
    used_ids = {question_id(q) for _, q in history}
    used_prompts = {normalize_alias(q['prompt']) for _, q in history}
    past_words = [prompt_words(q['prompt']) for _, q in history if q.get('family') != 'news']
    past = [families.fingerprints(q) for _, q in history]
    fresh = {}
    for family, specs in specs_by_family.items():
        fresh[family] = [s for s in specs if s.id not in used_ids and normalize_alias(s.prompt) not in used_prompts
                         and (s.exempt_overlap or not any(similar(prompt_words(s.prompt), w) for w in past_words))
                         and (s.exempt_overlap or all(families.overlap(s, p) <= MAX_OVERLAP_WITH_PAST for p in past))]
    return fresh


PROMPT_STOPWORDS = {'name', 'a', 'an', 'the', 'at', 'mit', 'of', 'in', 'on', 'or', 'and', 'to', 'that', 'who', 'one', 'some'}


def prompt_words(prompt):
    return {w for w in normalize_alias(prompt).split() if w not in PROMPT_STOPWORDS}


def similar(a, b):
    """Near-paraphrases: 'Name a dorm at MIT' vs 'Name an MIT dorm'."""
    return bool(a and b) and len(a & b) / len(a | b) >= NEAR_DUPLICATE


# Topics that may appear more than once a day. Club questions each cover a different Engage category
# (arts, cultural, club sports...), so two a day still differ; the LLM's club questions share the same two.
TOPIC_LIMITS = {'clubs': 2}
EVERYDAY_TOPIC_STEPS = (2, 3)   # how far one topic may repeat in a day to fill the everyday quota
SAME_TOPIC = {'llm:clubs': 'clubs', 'llm:greek': 'greek', 'llm:hacks': 'hacks'}   # LLM questions share their source's limit


def topic(spec):
    """Questions in one topic are spread across days (e.g. one per-course question a day)."""
    group = spec.group or spec.family
    return SAME_TOPIC.get(group, group)


RECENT_DAYS = 7              # a topic used in this many days before counts against a question
RECENT_TOPIC_PENALTY = 15    # play-score points off per recent use of the same topic
NOISE = 8                    # play-score points of chance, so near-equal questions vary


def subject(question_id):
    """The department a course question is about ('course:11'), so one department does not come up day after day."""
    parts = question_id.split(':')
    return f'course:{parts[1]}' if parts[0] in ('course', 'catalog') and len(parts) > 1 else None


def recent_topics(history, day):
    """How often each topic, and each department, was asked in the RECENT_DAYS before day."""
    since = (day - dt.timedelta(days=RECENT_DAYS)).isoformat()
    counts = collections.Counter()
    for date, q in history:
        if since <= date < day.isoformat():
            counts[SAME_TOPIC.get(q.get('group') or q.get('family'), q.get('group') or q.get('family'))] += 1
            counts[subject(q.get('id', ''))] += 1
    return counts


def pick(candidates, count, used_topics, try_add, per_topic=1):
    """Take up to count specs, at most per_topic per topic (counting topics already used today)."""
    taken = 0
    for spec in list(candidates):
        if taken >= count:
            break
        if used_topics[topic(spec)] >= max(per_topic, TOPIC_LIMITS.get(topic(spec), 1)):
            continue
        if try_add(spec):
            used_topics[topic(spec)] += 1

            candidates.remove(spec)
            taken += 1
    return taken


def build_pack(day, src=None, history=None, stats=None, extra_aliases=None, log=print, specs=None, dry_run=False):
    """Choose a day's seven never-asked questions. specs: all_specs() already computed. dry_run: choose
    without building the questions (no network): used to check how many days the supply lasts."""
    src = src or Sources()
    history = load_history(day) if history is None else history
    stats = answer_stats.load_stats() if stats is None else stats
    extra_aliases = answer_stats.load_aliases() if extra_aliases is None else extra_aliases
    rng = random.Random(f'mitkrillion-v4-{day.isoformat()}')
    all_by_family = specs if specs is not None else families.all_specs(src, day, log=log)
    fresh = fresh_specs(all_by_family, history)
    reviews = quality._load()
    for specs in fresh.values():
        for spec in specs:     # the review's accessibility score decides everyday or deep, once a question has one
            spec.depth = quality.depth(spec, reviews) or spec.depth
    everyday = sorted((s for specs in fresh.values() for s in specs if s.depth == 'everyday'), key=lambda s: s.id)
    deep = {f: sorted((s for s in specs if s.depth != 'everyday'), key=lambda s: s.id) for f, specs in fresh.items()}
    rng.shuffle(everyday)
    for specs in deep.values():
        rng.shuffle(specs)
    # Passing questions first, best reviewed first; a topic asked in the past week counts against it,
    # and a little chance keeps equal questions from always coming in the same order.
    recent = recent_topics(history, day)
    noise = {s.id: rng.uniform(0, NOISE) for s in everyday + [s for ss in deep.values() for s in ss]}
    order_key = lambda s: (0 if quality.verdict(s, reviews) else 1,
                           -(quality.rank(s, reviews) + noise[s.id]
                             - RECENT_TOPIC_PENALTY * (recent[topic(s)] + (recent[subject(s.id)] if subject(s.id) else 0))))
    everyday.sort(key=order_key)
    for specs in deep.values():
        specs.sort(key=order_key)
    chosen, chosen_specs = [], []
    used_topics = collections.Counter()

    def try_add(spec):
        if any(families.overlap(spec, families.fingerprints(s)) > MAX_OVERLAP_SAME_DAY for s in chosen_specs):
            return False
        if dry_run:
            if quality.verdict(spec) is not True:  # planning counts only questions that passed review; it asks nothing
                return False
            chosen.append(planned_question(spec))
            chosen_specs.append(spec)
            return True
        if not quality.passes(spec, log=log):      # the editorial gate: reviewed once, then cached
            log(f'Skipping {spec.id}: below the quality bar')
            return False
        try:
            question = families.build_question(spec, src, day, stats, extra_aliases)
            validate_question(question)
        except (OSError, ValueError, KeyError) as exc:
            log(f'Skipping {spec.id}: {exc}')
            return False
        chosen.append(question)
        chosen_specs.append(spec)
        return True

    # 1. Everyday questions, one per topic; if that leaves the day short of EVERYDAY_PER_DAY, a second and then a
    #    third from the same topic, before any deep question takes the slot (never more than 3 of one topic).
    taken = pick(everyday, EVERYDAY_PER_DAY, used_topics, try_add)
    for per_topic in EVERYDAY_TOPIC_STEPS:
        if taken >= EVERYDAY_PER_DAY:
            break
        taken += pick(everyday, EVERYDAY_PER_DAY - taken, used_topics, try_add, per_topic=per_topic)
    # 3. Deep questions, each from a different family, families in a random order.
    order = sorted((f for f in families.FAMILIES if deep.get(f)), key=lambda f: order_key(deep[f][0]))   # best family first
    for family in order:
        if len(chosen) >= QUESTIONS_PER_DAY:
            break
        pick(deep[family], 1, used_topics, try_add)
    # 4. Still short (a source failed or supply ran out): anything unused, then anything old.
    leftovers = everyday + [s for f in order for s in deep[f]]
    for per_topic in (2, 99):
        pick(leftovers, QUESTIONS_PER_DAY - len(chosen), used_topics, try_add, per_topic=per_topic)
    if len(chosen) < QUESTIONS_PER_DAY:
        raise OutOfQuestions(f'Only {len(chosen)} never-asked questions are available for {day}; '
                             'add sources (or approved LLM proposals) before publishing.')
    chosen = chosen[:QUESTIONS_PER_DAY]
    rng.shuffle(chosen)
    if dry_run:
        return {'date': day.isoformat(), 'id': 'planned', 'kind': 'planned', 'questions': chosen}
    raw = json.dumps(chosen, ensure_ascii=False, sort_keys=True).encode()
    pack = {'date': day.isoformat(), 'id': hashlib.sha256(raw).hexdigest()[:16], 'kind': 'mit-sourced',
            'generatedAt': dt.datetime.now(dt.timezone.utc).isoformat(), 'questions': chosen}
    validate_pack(pack, day)
    return pack


def planned_question(spec):
    """What a dry run records for a chosen spec: enough to count it as asked (id, prompt, answers)."""
    return {'id': spec.id, 'family': spec.family, 'group': spec.group, 'depth': spec.depth, 'prompt': spec.prompt,
            'answers': [[list(e.aliases), 0, {'id': e.key}] for e in spec.entries]}


def runway(first_day, days=11, src=None, specs=None, log=print):
    """How many days in a row, from first_day, get a full pack with EVERYDAY_PER_DAY everyday questions,
    without repeating anything. Published packs count as they are; later days are simulated (nothing
    is written and nothing is fetched beyond the specs). Returns (good days, [per-day notes])."""
    src = src or Sources()
    specs = specs if specs is not None else families.all_specs(src, first_day, log=lambda m: None)
    history = load_history(first_day)
    notes = []
    for n in range(days):
        day = first_day + dt.timedelta(days=n)
        published = PACKS / (day.isoformat() + '.json')
        try:
            pack = (json.loads(published.read_text(encoding='utf-8')) if published.exists()
                    else build_pack(day, src, history=history, stats={}, extra_aliases={}, log=lambda m: None, specs=specs, dry_run=True))
        except OutOfQuestions as exc:
            notes.append(f'{day}: {exc}')
            return n, notes
        everyday = sum(1 for q in pack['questions'] if q.get('depth') == 'everyday')
        notes.append(f'{day}: {everyday} everyday, {len(pack["questions"]) - everyday} deep' + (' (published)' if published.exists() else ''))
        if everyday < EVERYDAY_PER_DAY and not published.exists():
            return n, notes
        history = history + [(day.isoformat(), q) for q in pack['questions']]
    return days, notes


def inventory(day, src=None, log=print):
    """How many never-used questions remain per family, and roughly how many days that lasts."""
    src = src or Sources()
    fresh = fresh_specs(families.all_specs(src, day, log=log), load_history(day))
    counts = collections.Counter((s.family, s.depth) for specs in fresh.values() for s in specs)
    log(f'{"":<22} {"everyday":>9} {"deep":>6}')
    for family in families.FAMILIES:
        log(f'{families.FAMILY_NAMES[family]:<22} {counts[family, "everyday"]:>9} {counts[family, "deep"]:>6}')
    everyday = sum(v for (f, d), v in counts.items() if d == 'everyday')
    deep = sum(v for (f, d), v in counts.items() if d != 'everyday')
    log(f'{"TOTAL":<22} {everyday:>9} {deep:>6}')
    log(f'About {everyday // EVERYDAY_PER_DAY} days at {EVERYDAY_PER_DAY} everyday questions a day, then deep questions fill '
        f'the gap; about {(everyday + deep) // QUESTIONS_PER_DAY} days in total before the generator runs out. '
        'Questions never repeat.')
    return fresh


def write_pack(pack, day, output_dir=PACKS):
    validate_pack(pack, day)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / (day.isoformat() + '.json')
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=output_dir, delete=False) as temp:
        json.dump(pack, temp, ensure_ascii=False, indent=2)
        temp.write('\n')
        temp_name = temp.name
    try:
        os.link(temp_name, target)  # fails if the day is already published
    finally:
        os.unlink(temp_name)
    return target


def write_starter_files():
    """Refresh the offline starter bank used when no server pack is available."""
    questions = mit_bank.curated_questions()
    (ROOT / 'data' / 'seed-questions.json').write_text(json.dumps(questions, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--date', default=dt.datetime.now(ZoneInfo('America/New_York')).date().isoformat())
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--publish', action='store_true', help='fetch and publish directly')
    actions.add_argument('--publish-draft', action='store_true', help='publish an existing reviewed draft')
    actions.add_argument('--inventory', action='store_true', help='count unused questions per family')
    actions.add_argument('--runway', action='store_true', help='how many days from --date have full packs ready')
    actions.add_argument('--replace', action='store_true',
                         help="retire the published pack for --date and publish a new one (for a day nobody has played yet)")
    args = parser.parse_args()
    day = dt.date.fromisoformat(args.date)
    if args.inventory:
        inventory(day)
        return
    if args.runway:
        good, notes = runway(day)
        print('\n'.join(notes))
        print(f'{good} days ready from {day}')
        return
    if args.replace:
        old = PACKS / (day.isoformat() + '.json')
        if not old.exists():
            sys.exit(f'No published pack for {day}.')
        # A day already played keeps its questions in the history (they count as asked); a future day nobody has
        # played is only archived, so its questions stay available.
        played = day <= dt.datetime.now(ZoneInfo('America/New_York')).date()
        target_dir = RETIRED_PACKS if played else ROOT / 'data' / 'archive' / 'unplayed'
        target_dir.mkdir(parents=True, exist_ok=True)
        n = 1
        while (target_dir / f'{day}-retired-{n}.json').exists():
            n += 1
        old.rename(target_dir / f'{day}-retired-{n}.json')
        args.publish = True
    draft = ROOT / 'data' / 'drafts-v2' / (day.isoformat() + '.json')
    pack = json.loads(draft.read_text(encoding='utf-8')) if args.publish_draft else build_pack(day, log=lambda m: print(m, file=sys.stderr))
    validate_pack(pack, day)
    if args.publish_draft:
        pack['id'] = hashlib.sha256(json.dumps(pack['questions'], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    if args.publish or args.publish_draft:
        path = write_pack(pack, day)
    else:
        draft.parent.mkdir(parents=True, exist_ok=True)
        path = draft
        path.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'{"Published" if args.publish or args.publish_draft else "Drafted"} {day}: {path}')
    for i, q in enumerate(pack['questions'], 1):
        print(f'  {i}. [{q.get("family", "?")}] {q["prompt"]} ({len(q["answers"])} answers)')


if __name__ == '__main__':
    main()
