#!/usr/bin/env python3
"""Propose new everyday questions with an LLM, Krillion-style: the LLM writes prompts, the facts come from data.

For each sourced answer pool (MIT Engage clubs, campus places, dining, a course's classes or
professors, hacks, ...) the LLM sees the pool's answer names and the prompts already used, and
proposes new prompts that pick out a subset, such as "Name an MIT club with a pun in its name" or
"Name a Course 6 class about machine learning". It answers with indices into the pool, so it
cannot invent answers. A second pass checks every chosen answer against its prompt and drops the
ones that don't fit. Proposals that are near-duplicates of past or existing prompts, or have fewer
than seven answers, are rejected automatically, and everything else is approved automatically
(use --review-first to hold proposals for a person instead). The server tops up the supply on its
own each day when unused everyday questions run low (top_up).

    python3 propose_questions.py                  # propose for a few pools (a handful of LLM calls)
    python3 propose_questions.py --pools 8        # more pools
    python3 propose_questions.py --review-first   # hold proposals in pending.json for review
    python3 propose_questions.py --review         # list pending proposals
    python3 propose_questions.py --approve ID ... # or --approve all
    python3 propose_questions.py --reject ID ...  # also removes an approved proposal not yet asked

Approved proposals join the daily rotation (families.proposal_specs). Rarity is still measured
from student posts and player answers, and a question still never repeats. Needs GROQ_API_KEY in
the environment or in .env; GROQ_MODEL overrides the model.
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
import threading
import time
import urllib.error
import urllib.request

import families
import generate_daily as gen
from sources import Sources

ROOT = Path(__file__).resolve().parent
PROPOSALS = ROOT / 'data' / 'proposals'
API = 'https://api.groq.com/openai/v1/chat/completions'
DEFAULT_MODEL = 'openai/gpt-oss-120b'
MAX_POOL = 400
MAX_SHOWN = 150      # answers shown per call: Groq's free tier allows 8,000 tokens a minute
PAUSE = 45           # seconds between pools, for the same limit
MAX_WAIT = 120       # a rate-limit wait longer than this means the daily cap: give up instead of sleeping
MIN_ANSWERS = 7


# OpenAI (OPENAI_API_KEY) does the work while its spending stays under OPENAI_DAILY_BUDGET and OPENAI_MONTHLY_BUDGET
# (dollars, in .env; defaults below); past either, or when an OpenAI call fails, Groq's free tier (GROQ_API_KEY) takes
# over. Every OpenAI call is written to data/ops/llm-spend.json, so the caps hold across restarts.
OPENAI_DAILY_BUDGET = 0.50
OPENAI_MONTHLY_BUDGET = 10.00
LEDGER = ROOT / 'data' / 'ops' / 'llm-spend.json'
_LEDGER_LOCK = threading.Lock()
LAST = {'provider': None, 'model': None}     # who answered the last call (for review records)
PROVIDERS = {
    'groq': {'api': API, 'key': 'GROQ_API_KEY', 'model_env': 'GROQ_MODEL', 'model': DEFAULT_MODEL},
    'openai': {'api': 'https://api.openai.com/v1/chat/completions', 'key': 'OPENAI_API_KEY', 'model_env': 'OPENAI_MODEL',
               'model': 'gpt-4.1-mini'},
}
USAGE = {'calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0}   # this process's LLM usage, for spending caps


def api_key(provider='groq'):
    if provider == 'auto':
        return api_key('openai') or api_key('groq')
    name = PROVIDERS[provider]['key']
    key = os.environ.get(name)
    env = ROOT / '.env'
    if not key and env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith(name + '='):
                key = line.split('=', 1)[1].strip().strip('"\'')
    return key or None


def model_for(provider='groq'):
    if provider == 'auto':
        provider = route()[0] or 'groq'
    settings = PROVIDERS[provider]
    import mailer
    return mailer.env().get(settings['model_env']) or settings['model']


def _budget(name, default):
    import mailer
    try:
        return float(mailer.env().get(name) or default)
    except ValueError:
        return default


def spent_openai(day=None):
    """(today's dollars, this month's dollars) of OpenAI spending, from the ledger."""
    day = day or time.strftime('%Y-%m-%d')
    try:
        ledger = json.loads(LEDGER.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        ledger = {}
    today = ledger.get(day, {}).get('dollars', 0.0)
    month = sum(v.get('dollars', 0.0) for d, v in ledger.items() if d[:7] == day[:7])
    return today, month


_PURPOSE = threading.local()
FORCED_PURPOSE = None      # set by benchmark scripts: every thread's spending is labelled this (never "judge")


class purpose:
    """Label this thread's OpenAI spending (e.g. "judge", "precheck"): the ledger keeps a total per label, so the
    answer judge's daily cost can be told apart from discovery's. The outermost label wins."""

    def __init__(self, name):
        self.name, self.outer = name, None

    def __enter__(self):
        self.outer = getattr(_PURPOSE, 'name', None)
        _PURPOSE.name = self.outer or self.name
        return self

    def __exit__(self, *exc):
        _PURPOSE.name = self.outer


def _label(row, dollars):
    name = FORCED_PURPOSE or getattr(_PURPOSE, 'name', None)
    if name:
        row.setdefault('by_purpose', {})[name] = round(row.get('by_purpose', {}).get(name, 0.0) + dollars, 6)


def spent_on(name, day=None):
    """Dollars of OpenAI spending labelled `name` on a day (default today)."""
    try:
        ledger = json.loads(LEDGER.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 0.0
    return (ledger.get(day or time.strftime('%Y-%m-%d'), {}).get('by_purpose') or {}).get(name, 0.0)


def _record(model, usage):
    import quality
    price_in, price_out = quality.PRICES.get(model, (5.00, 20.00))
    dollars = (usage.get('prompt_tokens', 0) * price_in + usage.get('completion_tokens', 0) * price_out) / 1e6
    with _LEDGER_LOCK:
        try:
            ledger = json.loads(LEDGER.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            ledger = {}
        row = ledger.setdefault(time.strftime('%Y-%m-%d'), {'calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'dollars': 0.0})
        row['calls'] += 1
        row['prompt_tokens'] += usage.get('prompt_tokens', 0)
        row['completion_tokens'] += usage.get('completion_tokens', 0)
        row['dollars'] = round(row['dollars'] + dollars, 6)
        _label(row, dollars)
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        temp = LEDGER.with_suffix('.tmp')
        temp.write_text(json.dumps(ledger, indent=1), encoding='utf-8')
        temp.replace(LEDGER)


def order():
    """Providers to try, in order: OpenAI while under both budgets, then Groq."""
    out = []
    if api_key('openai'):
        today, month = spent_openai()
        if today < _budget('OPENAI_DAILY_BUDGET', OPENAI_DAILY_BUDGET) and month < _budget('OPENAI_MONTHLY_BUDGET', OPENAI_MONTHLY_BUDGET):
            out.append('openai')
    if api_key('groq'):
        out.append('groq')
    return out


def record_cost(dollars, calls=1):
    """Add a fixed charge to today's OpenAI spending (web search calls are priced per call, not per token)."""
    with _LEDGER_LOCK:
        try:
            ledger = json.loads(LEDGER.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            ledger = {}
        row = ledger.setdefault(time.strftime('%Y-%m-%d'), {'calls': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'dollars': 0.0})
        row['calls'] += calls
        row['dollars'] = round(row['dollars'] + dollars, 6)
        _label(row, dollars)
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        temp = LEDGER.with_suffix('.tmp')
        temp.write_text(json.dumps(ledger, indent=1), encoding='utf-8')
        temp.replace(LEDGER)


def route():
    """(provider, key) that the next "auto" call goes to first, or (None, None)."""
    first = (order() or [None])[0]
    return first, api_key(first) if first else None


def ask(messages, key=None, model=None, attempts=4, provider='auto', effort=None, max_tokens=None):
    """One chat call; returns the parsed JSON reply. provider "auto": OpenAI within its budgets, else (or if the
    OpenAI call fails) Groq. effort: a reasoning model's reasoning_effort ("none" is fastest; default "low")."""
    if provider != 'auto':
        return _ask_one(messages, key, model, attempts, provider, effort, max_tokens)
    providers = order()
    if not providers:
        raise OSError('No LLM available: set OPENAI_API_KEY or GROQ_API_KEY in .env')
    error = None
    for name in providers:
        try:
            return _ask_one(messages, api_key(name), None, attempts, name)
        except OSError as exc:      # OpenAI down, out of credit or rate limited: Groq takes this call
            error = exc
    raise error


def _ask_one(messages, key, model=None, attempts=4, provider='groq', effort=None, max_tokens=None):
    """One chat call to one provider; returns the parsed JSON reply. Retries rate limits and malformed JSON."""
    use_format = True
    model = model or model_for(provider)
    reasoning = provider == 'groq' or model.startswith(('gpt-5', 'o1', 'o3', 'o4'))
    for attempt in range(attempts):
        payload = {'model': model, 'messages': messages, 'max_completion_tokens': max_tokens or 4000}
        if reasoning:
            payload['reasoning_effort'] = effort or 'low'     # reasoning models take no temperature
        else:
            payload['temperature'] = 0.2
        if provider == 'groq':
            payload['temperature'] = 0.6
        if use_format:
            payload['response_format'] = {'type': 'json_object'}
        request = urllib.request.Request(PROVIDERS[provider]['api'], data=json.dumps(payload).encode(), headers={
            'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json', 'User-Agent': 'MITKrillion/3.0'})
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                body = json.load(response)
            usage = body.get('usage') or {}
            USAGE['calls'] += 1
            USAGE['prompt_tokens'] += usage.get('prompt_tokens', 0)
            USAGE['completion_tokens'] += usage.get('completion_tokens', 0)
            LAST.update(provider=provider, model=model)
            if provider == 'openai':
                _record(model, usage)
            content = body['choices'][0]['message']['content'] or ''
            match = re.search(r'\{.*\}', content, re.S)
            return json.loads(match.group(0) if match else content)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode('utf-8', 'replace')[:300]
            wait = float(exc.headers.get('Retry-After') or 20 * (attempt + 1))
            if exc.code == 429 and wait > MAX_WAIT:
                # The daily request or token cap: waiting hours would stall the server's daily job.
                raise OSError(f'Groq daily limit reached (resets in about {wait / 3600:.1f} hours): {detail}') from exc
            if exc.code == 429 and attempt < attempts - 1:
                time.sleep(wait)
                continue
            if exc.code == 400 and 'json_validate_failed' in detail and attempt < attempts - 1:
                use_format = False  # parse the JSON out of a plain reply instead
                continue
            raise OSError(f'HTTP {exc.code}: {detail}') from exc
        except (ValueError, KeyError):
            if attempt == attempts - 1:
                raise
    return {}


# ---- answer pools ---------------------------------------------------------------
def pools(specs_by_family):
    """Sourced answer sets the LLM may filter: {pool id: (description, family, source spec, [entries])}."""
    specs = {s.id: s for ss in specs_by_family.values() for s in ss}
    out = {}

    def union(pool_id, description, family, members):
        members = [s for s in members if s]
        if not members:
            return
        entries = list({e.key: e for s in members for e in s.entries}.values())
        out[pool_id] = (description, family, members[0], entries[:MAX_POOL])
    union('slang', 'MIT slang, nicknames and jargon from the student-written H2GAMIT glossary, as "term — meaning"', 'lore',
          [specs.get('h2gamit:slang')])
    union('clubs', 'MIT student clubs and groups (MIT Engage directory)', 'clubs',
          [s for i, s in specs.items() if i.startswith('clubs:cat:')])
    union('places', 'MIT campus places: buildings, libraries, lounges, dorms, landmarks', 'lore',
          [specs.get('campus:study-spots'), specs.get('wiki:buildings'), specs.get('campus:dorms')])
    union('dining', 'places to eat on MIT’s campus (MIT dining locations)', 'lore', [specs.get('campus:food')])
    union('hacks', 'MIT hacks from the IHTFP Hack Gallery', 'hacks', [s for i, s in specs.items() if i.startswith('hacks:')])
    union('student-life', 'MIT student life, traditions, groups and institutions (Wikipedia)', 'lore',
          [specs.get('wiki:traditions'), specs.get('wiki:student-life')])
    union('greek', 'MIT fraternities, sororities and living groups', 'clubs',
          [specs.get('greek:fraternities'), specs.get('greek:sororities'), specs.get('clubs:type:fsilg')])
    for course in families.COURSE_NAMES:
        name = families.COURSE_NAMES[course]
        union(f'classes:{course}', f'MIT Course {course} ({name}) classes, as "number title"', 'academics',
              [specs.get(f'course:{course}:classes')])
    return out


SYSTEM = ('You write questions for MIT Krillion, a daily trivia game for MIT students and faculty. Each question is a short '
          'prompt like "Name a ___" that most MIT students could answer from everyday campus life, without looking anything '
          'up. Prompts are about MIT life itself (what things are, what they are for, where they are, what students do there), '
          'never about the data: no mention of Wikipedia, lists, titles, letters, spelling or word counts. '
          'You never invent answers: you may only choose answers from the numbered list you are given, by their numbers. '
          'Reply with JSON only.')


def shown(entries, limit=MAX_SHOWN):
    """The answers to show: the best-known first (by student mentions), at most `limit`."""
    return sorted(entries, key=lambda e: -(e.familiarity or 0))[:limit]


WITH_MEANING = {'slang'}   # pools whose terms mean little without their definition


def listing(entries, meaning=False):
    return '\n'.join(f'{i}. {e.aliases[0][:60]}' + (f' — {e.detail[:60]}' if meaning and e.detail else '') for i, e in enumerate(entries))


def propose_for_pool(pool_id, pool, avoid, key, per_pool=3):
    description, family, _, entries = pool
    listing_text = listing(entries, pool_id in WITH_MEANING)
    prompt = (f'Answer list: {description}.\n{listing_text}\n\n'
              f'Prompts already used or planned (do not repeat or paraphrase these):\n' + '\n'.join(f'- {p}' for p in avoid[:40]) +
              f'\n\nPropose up to {per_pool} NEW prompts. Each must pick out a clear subset of this list by a property students '
              'would recognise (a theme, a kind, a word in the name, what it is about, where it is), have at least 7 fitting '
              'answers in the list, and not be so broad that it is the whole list. Keep prompts under 70 characters and start '
              'with "Name". For each prompt list the numbers of EVERY answer in the list that fits, and optionally a few '
              'nicknames students really use for those answers.\n'
              'JSON format: {"questions": [{"prompt": "...", "answers": [numbers], "aliases": {"number": ["nickname"]}}]}')
    reply = ask([{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': prompt}], key)
    return reply.get('questions', []) if isinstance(reply, dict) else []


def verify(prompt, entries, key, meaning=False):
    """Second pass: keep only the answers the model confirms fit the prompt."""
    reply = ask([{'role': 'system', 'content': SYSTEM},
                 {'role': 'user', 'content': f'Prompt: "{prompt}"\nCandidate answers:\n{listing(entries, meaning)}\n\nWhich numbers truly fit the '
                                             'prompt? Be strict: drop anything doubtful. JSON: {"fit": [numbers]}'}], key)
    fit = reply.get('fit', []) if isinstance(reply, dict) else []
    return [entries[i] for i in fit if isinstance(i, int) and 0 <= i < len(entries)]


# ---- storage --------------------------------------------------------------------
def load(name):
    path = PROPOSALS / f'{name}.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else []


def save(name, rows):
    PROPOSALS.mkdir(parents=True, exist_ok=True)
    (PROPOSALS / f'{name}.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def all_prompts(specs_by_family, history):
    prompts = [q['prompt'] for _, q in history] + [s.prompt for ss in specs_by_family.values() for s in ss]
    prompts += [p['prompt'] for name in ('pending', 'approved', 'rejected') for p in load(name)]
    return prompts


# Words that only repeat what kind of thing an answer is: "an MIT club with “Club” in its name" says nothing.
GENERIC_NAME_WORDS = {'club', 'clubs', 'society', 'societies', 'group', 'groups', 'association', 'team', 'teams', 'organization',
                      'organizations', 'committee', 'council', 'mit', 'the', 'student', 'students', 'class', 'classes', 'hack', 'hacks'}


def check(prompt, answers, pool_entries, known_prompts, pool_id=''):
    """Automatic rejection reasons, or None."""
    if not re.match(r'^Name\b', prompt) or len(prompt) > 90:
        return 'prompt must start with "Name" and be short'
    # A word in a class title ("with “Energy” in its title") is about what the class covers; elsewhere titles and
    # spelling are about the data, not MIT.
    about_titles = r'\btitle|\bwords?\b' if not pool_id.startswith('classes:') else r'(?!x)x'
    if re.search(r'(?i)wikipedia|\blist(ed)?\b|\bletters?\b|starts? with|ends? with|\bspelled|word count|' + about_titles, prompt):
        return 'about the data, not about MIT'
    quoted = {w.lower() for w in re.findall(r'[“"‘\']([^”"’\']+)[”"’\']', prompt)}
    names = [gen.normalize_alias(a.aliases[0]) if hasattr(a, 'aliases') else gen.normalize_alias(str(a)) for a in answers]
    for word in GENERIC_NAME_WORDS & (quoted | {w.lower() for w in re.findall(r'[A-Za-z]+', prompt)}):
        if word in quoted or names and all(word in n.split() for n in names):
            return f'too simple: picks answers by the generic word “{word}” in their names'
    if len(answers) < MIN_ANSWERS:
        return f'only {len(answers)} answers fit'
    if len(answers) > 0.8 * len(pool_entries):
        return 'too broad: nearly the whole list'
    words = gen.prompt_words(prompt)
    if any(gen.similar(words, gen.prompt_words(p)) or gen.normalize_alias(p) == gen.normalize_alias(prompt) for p in known_prompts):
        return 'repeats or paraphrases an existing prompt'
    return None


def propose(count, log=print, auto_approve=True, src=None, specs=None):
    """Ask the LLM about `count` pools (least-used pools first). Returns how many proposals were kept."""
    key = api_key()
    if not key:
        raise RuntimeError('Set GROQ_API_KEY (environment or .env) to propose questions.')
    day = dt.date.today()
    src = src or Sources()
    specs = specs or families.all_specs(src, day, log=lambda m: None)
    history = gen.load_history(day + dt.timedelta(days=1))
    available = pools(specs)
    asked = collections.Counter(p['pool'] for p in load('pending') + load('approved') + load('rejected'))
    order = sorted(available, key=lambda pid: (asked[pid], pid.startswith('classes:'), random.random()))[:count]
    target = 'approved' if auto_approve else 'pending'
    kept, rejected, known = load(target), load('rejected'), all_prompts(specs, history)
    before = len(kept)
    for n, pool_id in enumerate(order):
        description, family, source_spec, entries = available[pool_id]
        entries = shown(entries, MAX_SHOWN * 2 // 3 if pool_id in WITH_MEANING else MAX_SHOWN)   # definitions cost tokens
        if n:
            time.sleep(PAUSE)
        log(f'Pool {pool_id} ({len(entries)} answers shown)')
        words = gen.prompt_words(description) | {w for e in entries[:20] for w in gen.prompt_words(e.aliases[0])}
        related = sorted(known, key=lambda p: -len(gen.prompt_words(p) & words))
        try:
            ideas = propose_for_pool(pool_id, (description, family, source_spec, entries), related, key)
        except (OSError, ValueError) as exc:
            log(f'  LLM call failed: {exc}')
            continue
        for idea in ideas:
            prompt = ' '.join(str(idea.get('prompt', '')).split())
            picked = [entries[i] for i in dict.fromkeys(idea.get('answers', [])) if isinstance(i, int) and 0 <= i < len(entries)]
            reason = check(prompt, picked, entries, known, pool_id)
            if not reason:
                time.sleep(PAUSE / 3)
                picked = verify(prompt, picked, key, pool_id in WITH_MEANING)
                reason = check(prompt, picked, entries, known, pool_id)
            if reason:
                log(f'  rejected: {prompt!r}: {reason}')
                if prompt:  # remembered, so the same idea is not proposed again
                    rejected.append({'id': 'llm:' + hashlib.sha256(prompt.lower().encode()).hexdigest()[:10], 'pool': pool_id,
                                     'prompt': prompt, 'answers': [], 'reason': reason, 'proposed': day.isoformat()})
                known.append(prompt)
                continue
            index = {i: e for i, e in enumerate(entries)}
            aliases = {}
            for number, names in (idea.get('aliases') or {}).items():
                e = index.get(int(number)) if str(number).isdigit() else None
                if e in picked and isinstance(names, list):
                    aliases[e.key] = [n.strip() for n in names if isinstance(n, str) and 2 < len(n.strip()) <= 40][:3]
            pid = 'llm:' + hashlib.sha256(prompt.lower().encode()).hexdigest()[:10]
            kept.append({'id': pid, 'pool': pool_id, 'family': family, 'prompt': prompt, 'answers': [e.key for e in picked],
                            'names': [e.aliases[0] for e in picked], 'aliases': aliases, 'source_title': source_spec.source_title,
                            'source_url': source_spec.source_url, 'model': os.environ.get('GROQ_MODEL', DEFAULT_MODEL),
                            'proposed': day.isoformat()})
            known.append(prompt)
            log(f'  {"approved" if auto_approve else "proposed"} {pid}: {prompt} ({len(picked)} answers)')
    save(target, kept)
    save('rejected', rejected)
    return len(kept) - before


def top_up(min_everyday=60, pools_per_run=8, log=print):
    """Run the proposer when fewer than min_everyday unused everyday questions remain. Used by the server once a day."""
    if not api_key():
        return 0
    day = dt.date.today()
    src = Sources()
    specs = families.all_specs(src, day, log=lambda m: None)
    fresh = gen.fresh_specs(specs, gen.load_history(day + dt.timedelta(days=1)))
    unused = sum(1 for ss in fresh.values() for s in ss if s.depth == 'everyday')
    if unused >= min_everyday:
        return 0
    log(f'{unused} unused everyday questions; asking the LLM for more')
    return propose(pools_per_run, log=log, src=src, specs=specs)


SLANG_PROMPT = 'Name a piece of MIT slang or jargon.'


def check_glossary(log=print, batch=90, pause=PAUSE):
    """Ask the LLM, once, which H2GAMIT glossary terms fit SLANG_PROMPT. It can only drop terms, never add
    them. The answers are saved in data/proposals/glossary-fit.json ({term: true or false}); terms
    already checked are not asked again."""
    key = api_key()
    if not key:
        raise SystemExit('GROQ_API_KEY is not set in .env')
    import families
    url, rows = Sources().glossary()
    path = families.GLOSSARY_FIT
    fit = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    todo = [(t, d) for t, d in rows if t not in fit]
    for start in range(0, len(todo), batch):
        if start:
            time.sleep(pause)
        part = todo[start:start + batch]
        listing = '\n'.join(f'{i}. {t} — {d[:70]}' for i, (t, d) in enumerate(part))
        reply = ask([{'role': 'system', 'content': SYSTEM},
                     {'role': 'user', 'content': f'Prompt: "{SLANG_PROMPT}"\nCandidate answers, from a student-written MIT glossary '
                                                 f'(term — meaning):\n{listing}\n\nWhich numbers would MIT students recognize as MIT-specific '
                                                 'slang, nicknames or jargon? Drop ordinary words used in their normal sense, generic '
                                                 'academic or administrative terms (professor, GPA, dean), things not specific to MIT, and '
                                                 'anything crude or offensive. Be strict. JSON: {"fit": [numbers]}'}], key)
        keep = {i for i in (reply.get('fit', []) if isinstance(reply, dict) else []) if isinstance(i, int)}
        for i, (term, _) in enumerate(part):
            fit[term] = i in keep
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fit, ensure_ascii=False, indent=1), encoding='utf-8')
        log(f'Checked {min(start + batch, len(todo))} of {len(todo)} glossary terms')
    log(f'{sum(fit.values())} of {len(fit)} glossary terms fit "{SLANG_PROMPT}"')
    return fit


def review():
    for p in load('pending'):
        print(f'{p["id"]}  [{p["pool"]}] {p["prompt"]}  ({len(p["answers"])} answers)')
        print('    ' + '; '.join(p['names'][:15]) + (' …' if len(p['names']) > 15 else ''))


def decide(ids, approve):
    pending = load('pending')
    chosen = [p for p in pending if 'all' in ids or p['id'] in ids]
    save('pending', [p for p in pending if p not in chosen])
    if not approve:  # an auto-approved proposal can be withdrawn too (published questions stay in history)
        approved = load('approved')
        chosen += [p for p in approved if p['id'] in ids]
        save('approved', [p for p in approved if p['id'] not in ids])
    target = 'approved' if approve else 'rejected'
    save(target, load(target) + chosen)
    print(f'{"Approved" if approve else "Rejected"} {len(chosen)} proposal(s).')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--pools', type=int, default=4)
    parser.add_argument('--review-first', action='store_true', help='hold proposals for review instead of approving them')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--review', action='store_true')
    group.add_argument('--approve', nargs='+')
    group.add_argument('--reject', nargs='+')
    group.add_argument('--glossary', action='store_true', help='check the H2GAMIT glossary terms for the slang question (one time)')
    args = parser.parse_args()
    if args.glossary:
        check_glossary()
    elif args.review:
        review()
    elif args.approve:
        decide(args.approve, True)
    elif args.reject:
        decide(args.reject, False)
    else:
        try:
            propose(args.pools, auto_approve=not args.review_first)
        except RuntimeError as exc:
            sys.exit(str(exc))


if __name__ == '__main__':
    main()
