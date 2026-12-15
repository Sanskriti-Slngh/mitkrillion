#!/usr/bin/env python3
"""Experience-first questions: start from what MIT students live and write about, then find and verify answers.

The rest of the generator is data-first (take a sourced list, ask what its members share), which is
reliable but yields questions like "Name an MIT residential-life group". This pipeline goes the other
way, the way a person writes a good trivia question:

  0. ideas      question ideas: the owner's own list, editors' suggestions, and new ideas an LLM draws
                from random excerpts of student writing (admissions blogs, The Tech, H2GAMIT)
  1. sharpen    an LLM turns each idea into a crisp prompt with a clear rule for what counts (the same
                rule the live answer judge uses), the phrases students would write about it, and drops
                ideas whose answers cannot be checked ("a recurring student complaint")
  2. answers    an LLM lists candidate answers, obvious to obscure, reading excerpts of student writing
                found with those phrases (so it finds Lobdell and LaVerde's, not just famous names)
  3. verify     every candidate is checked by Liquid's d1.3 from evidence alone (never its memory): passages
                where students mention it together with the question's phrases ("free food", "Central
                Square"), else its Wikipedia article. A bare mention is not enough: it shows a place exists,
                not that it is in Central Square
  4. rank       rarity comes from how often students write about each answer (classify_depth)

Questions with at least MIN_ANSWERS verified answers are saved to data/proposals/discovered.json, become
candidate questions like any other, and still go through the editorial review (quality.py) before they
can be published. Players' correct answers that the list missed are caught by the answer judge (judge.py).

    python3 discover.py --run --budget 2          # ideas, sharpen, answers, verify (OpenAI if set, else Groq)
    python3 discover.py --show                    # saved questions and their answers
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import random
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SAVED = ROOT / 'data' / 'proposals' / 'discovered.json'
TRIED = ROOT / 'data' / 'proposals' / 'discovered-tried.json'
IDEAS_FILE = ROOT / 'data' / 'proposals' / 'question-ideas.txt'
MIN_ANSWERS = 8          # verified answers a question needs (a pack question needs 7 to fill its tiers)
MAX_CANDIDATES = 45
EXCERPTS = 30
SHARPEN_BATCH = 10
TOPICS = ('campus', 'food', 'culture', 'academics', 'clubs', 'people', 'cambridge', 'research', 'traditions', 'popculture')
FAMILY_OF_TOPIC = {'campus': 'lore', 'food': 'lore', 'culture': 'lore', 'traditions': 'lore', 'cambridge': 'lore',
                   'popculture': 'lore', 'academics': 'academics', 'research': 'academics', 'clubs': 'clubs', 'people': 'people'}

# Ideas from an outside review of the question bank (December 2026), added to the owner's own list.
REVIEW_IDEAS = [
    'Name an MIT class known by its nickname.', 'Name a place at MIT where students can get free food.',
    'Name somewhere MIT students go to study late at night.', 'Name a restaurant in Central Square.',
    'Name an MIT building known by a name instead of a number.', 'Name an MIT student performance group.',
    'Name an annual MIT tradition.', 'Name a place to get coffee near MIT.', 'Name an MIT-specific acronym.',
    'Name an MIT UROP funding program.', 'Name a competition MIT students participate in.',
    'Name something you can see from the Infinite Corridor.', 'Name a fictional character who attended MIT.',
    'Name a company founded by an MIT alum.', 'Name a country where you can do MISTI.',
    'Name an MIT physical education class.', 'Name an MIT building named after a person.',
    'Name a student-run publication at MIT.', 'Name a place at MIT where you can make things.',
]


def _llm():
    import propose_questions as pq
    provider = 'openai' if pq.api_key('openai') else 'groq'
    return pq, provider, pq.api_key(provider)


def _slug(text):
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def _load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    temp.replace(path)


# ---- 0. ideas ---------------------------------------------------------------------------------
def owner_ideas():
    """'Name …' lines from the owner's idea list (data/proposals/question-ideas.txt)."""
    try:
        text = IDEAS_FILE.read_text(encoding='utf-8')
    except OSError:
        return []
    return [m.strip() for m in re.findall(r'(Name [^\n]+?[.?])\s*$', text, flags=re.M)]


def corpus_excerpts(corpus, phrases=(), n=EXCERPTS, rng=None, width=260):
    """Short passages of student writing: around the phrases if given, else from random documents."""
    rng = rng or random.Random(0)
    out = []
    if phrases:
        import judge
        docs = set()
        for phrase in phrases:
            docs |= set(corpus.posts(phrase))
        for i in rng.sample(sorted(docs), min(n, len(docs))):
            text = corpus.texts[i]
            at = next((text.find(f' {judge.normalize(p)} ') for p in phrases if f' {judge.normalize(p)} ' in text), 0)
            out.append(text[max(0, at - width // 2):at + width // 2].strip())
    else:
        for i in rng.sample(range(corpus.size), min(n, corpus.size)):
            text = corpus.texts[i]
            at = rng.randrange(max(1, len(text) - width))
            out.append(text[at:at + width].strip())
    return out


IDEATE = ('Below are random excerpts of what MIT students write (admissions blogs and the student newspaper). Suggest '
          'question ideas for MIT Krillion, a daily trivia game for MIT students: each prompt starts with "Name" and has '
          'many specific correct answers, from ones every student knows to deep cuts (e.g. "Name a place at MIT where '
          'students can get free food", "Name an MIT class known by its nickname"). Draw on the experiences, places, '
          'traditions, foods, slang and activities in the excerpts. Avoid administrative categories, single years, and '
          'questions whose answers are opinions.')


RECENT_DAYS = 60
RECENT_EXCERPTS = 6      # of the 60 excerpts an ideation round reads: a small share, never a priority


def recent_excerpts(n=30, days=RECENT_DAYS, rng=None, width=260, docs=None):
    """Passages from student posts and Tech articles of the last `days` days."""
    import corpus as corpus_module
    rng = rng or random.Random(0)
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    try:
        docs = docs if docs is not None else corpus_module.load_docs(('admissions', 'thetech'))
    except (OSError, ValueError):
        return []
    fresh = [d['text'] for d in docs if d.get('text') and (d.get('date') or '') >= since]
    out = []
    for text in rng.sample(fresh, min(n, len(fresh))):
        at = rng.randrange(max(1, len(text) - width))
        out.append(' '.join(text[at:at + width].split()))
    return out


def ideate(corpus, count=30, log=print):
    """New question ideas drawn from random excerpts of student writing (one LLM request)."""
    pq, provider, key = _llm()
    if not key or not corpus:
        return []
    rng = random.Random(dt.date.today().toordinal())
    # Mostly the whole archive; a few recent passages are mixed in, since current events sometimes make good questions.
    recent = recent_excerpts(n=RECENT_EXCERPTS, rng=rng)
    excerpts = corpus_excerpts(corpus, n=60 - len(recent), rng=rng) + recent
    rng.shuffle(excerpts)
    reply = pq.ask([{'role': 'system', 'content': 'You invent questions for an MIT trivia game. Reply with JSON only.'},
                    {'role': 'user', 'content': IDEATE + f'\n\nGive {count} ideas.\n\nExcerpts:\n'
                     + '\n'.join(f'- {e}' for e in excerpts) + '\n\nJSON: {"ideas": ["Name ...", ...]}'}], key, provider=provider)
    ideas = [str(i).strip() for i in (reply.get('ideas', []) if isinstance(reply, dict) else []) if str(i).startswith('Name')]
    log(f'{len(ideas)} ideas drawn from student writing')
    return ideas


# ---- 1. sharpen -------------------------------------------------------------------------------
SHARPEN = (
    'You are the editor of MIT Krillion, a daily trivia game for MIT students: a prompt like "Name an MIT dorm", 25 '
    'seconds to type one answer, rarer correct answers score more. For each idea below, decide whether it makes a '
    'good question and, if so, sharpen it. A good question: an ordinary MIT student understands at once what counts; '
    'it has at least 15 specific, checkable correct answers (places, people, things, events, classes, groups) from '
    'obvious to obscure; it is fun to answer and compare. Drop ideas whose answers are opinions or activities that '
    'cannot be checked ("a recurring complaint", "something students do to procrastinate"), that need one narrow year '
    'or detail, or that use administrative wording. For each kept idea give: prompt (starts with "Name", plain '
    'student language, ends with a period); what_counts (2-3 sentences: the real-world rule a judge uses for ANY '
    'typed answer, settling edge cases such as current vs former, on vs near campus, official vs nickname; never '
    'require a particular list or website; state no fact you are unsure of); phrases (3-6 short phrases MIT students '
    'would write when talking about this, used to search their writing, e.g. "free food", "late night", "p set"); '
    'topic (one of: ' + ', '.join(TOPICS) + ').')


def sharpen(ideas, existing_prompts=(), log=print):
    """[{idea, keep, prompt, what_counts, phrases, topic, reason}] for each idea (one LLM request per batch)."""
    pq, provider, key = _llm()
    out = []
    for start in range(0, len(ideas), SHARPEN_BATCH):
        part = ideas[start:start + SHARPEN_BATCH]
        listing = '\n'.join(f'{n}. {idea}' for n, idea in enumerate(part, 1))
        taken = '\n'.join(f'- {p}' for p in list(existing_prompts)[:150])
        reply = pq.ask([{'role': 'system', 'content': 'Reply with JSON only.'},
                        {'role': 'user', 'content': SHARPEN + '\n\nAlso drop ideas that ask the same thing as one of the '
                         'questions the game already has:\n' + taken + '\n\nIdeas:\n' + listing
                         + '\n\nJSON: {"ideas": [{"n": 1, "keep": true, "prompt": "...", "what_counts": "...", '
                           '"phrases": ["..."], "topic": "...", "reason": "short, if dropped"}]}'}], key, provider=provider)
        rows = {r.get('n'): r for r in (reply.get('ideas', []) if isinstance(reply, dict) else []) if isinstance(r, dict)}
        for n, idea in enumerate(part, 1):
            row = rows.get(n) or {}
            keep = row.get('keep') is True and str(row.get('prompt', '')).startswith('Name')
            out.append({'idea': idea, 'keep': keep, 'prompt': str(row.get('prompt', '')).strip(),
                        'what_counts': str(row.get('what_counts', '')).strip()[:600],
                        'phrases': [str(p).strip() for p in (row.get('phrases') or []) if str(p).strip()][:6],
                        'topic': row.get('topic') if row.get('topic') in TOPICS else 'culture',
                        'reason': str(row.get('reason', ''))[:200]})
        log(f'  sharpened {min(start + SHARPEN_BATCH, len(ideas))} of {len(ideas)} ideas')
    return out


# ---- 2. candidate answers ---------------------------------------------------------------------
BRAINSTORM = (
    'List up to {n} specific correct answers to this MIT trivia question, from the ones every MIT student would say '
    'first to deep cuts few would know. Use the excerpts of student writing for MIT-specific answers, and what you '
    'know. Each answer is one specific thing (not a category), with its official name first and then the names '
    'students actually use (abbreviations, nicknames). Only list answers you believe satisfy the rule; they will be '
    'checked against evidence.')


def brainstorm(question, corpus, log=print):
    """[{"name", "aliases"}] candidates for a sharpened question (one LLM request)."""
    pq, provider, key = _llm()
    excerpts = corpus_excerpts(corpus, question['phrases'], rng=random.Random(question['prompt'])) if corpus else []
    reply = pq.ask([{'role': 'system', 'content': 'You know MIT very well. Reply with JSON only.'},
                    {'role': 'user', 'content': BRAINSTORM.format(n=MAX_CANDIDATES) + f'\n\nQuestion: {question["prompt"]}\n'
                     f'What counts: {question["what_counts"]}\n\nExcerpts of student writing:\n'
                     + '\n'.join(f'- {e}' for e in excerpts)
                     + '\n\nJSON: {"answers": [{"name": "...", "aliases": ["..."]}]}'}], key, provider=provider)
    seen, out = set(), []
    for row in (reply.get('answers', []) if isinstance(reply, dict) else []):
        if not isinstance(row, dict) or not str(row.get('name', '')).strip():
            continue
        name = str(row['name']).strip()[:80]
        import judge
        if judge.normalize(name) in seen:
            continue
        seen.add(judge.normalize(name))
        out.append({'name': name, 'aliases': [str(a).strip()[:60] for a in (row.get('aliases') or []) if str(a).strip()][:5]})
    return out[:MAX_CANDIDATES]


# ---- 3. verify --------------------------------------------------------------------------------
VERIFY_INSTRUCTIONS = (
    'Using ONLY the evidence given (not your memory), does it show that the answer satisfies the question under '
    'what_counts? For a place, the evidence must put it where the question says; for a property (free food, a '
    'nickname), the evidence must show that property. Answer no if the evidence does not show it, even if you think '
    'it might be true.')


NO_WIKIPEDIA = ('food', 'cambridge', 'culture')   # cafés, local spots and slang rarely have articles: student writing only
GENERIC_SHARE = 0.03   # a phrase in more than 3% of documents ("food", "restaurants") says nothing about a topic
NEAR = 250             # characters: the answer and the topic phrase must be this close to count as together


def specific_phrases(corpus, phrases):
    import judge
    return [p for p in phrases if judge.normalize(p) and 0 < len(corpus.posts(p)) <= GENERIC_SHARE * corpus.size]


def cooccurring(corpus, names, phrases, limit=3, width=360):
    """Passages of student writing where the answer appears close to one of the question's specific phrases
    ("free food", "central square"), closest first: ([snippets], how many documents)."""
    import judge
    keys = [judge.normalize(n) for n in names if len(judge.normalize(n)) >= 3]
    topics = [judge.normalize(p) for p in specific_phrases(corpus, phrases)]
    if not keys or not topics:
        return [], 0
    with_answer, with_topic = set(), set()
    for key in keys:
        with_answer |= set(corpus.posts(key))
    for topic in topics:
        with_topic |= set(corpus.posts(topic))
    close = []
    for i in with_answer & with_topic:
        text = corpus.texts[i]
        a = [m.start() for k in keys for m in re.finditer(f' {re.escape(k)} ', text)]
        t = [m.start() for k in topics for m in re.finditer(f' {re.escape(k)} ', text)]
        if a and t:
            gap, x, y = min((abs(x - y), x, y) for x in a for y in t)
            if gap <= NEAR:
                close.append((gap, i, (x + y) // 2))
    close.sort()
    out = [{'source': 'student writing', 'text': '…' + corpus.texts[i][max(0, mid - width // 2):mid + width // 2].strip() + '…'}
           for _, i, mid in close[:limit]]
    return out, len(close)


def verify(question, candidate, corpus, liquid_key):
    """{"valid": p, "mentions": {source: n}, "together": n, "wiki": title or None} for one candidate.
    Evidence: passages where students mention it together with the question's phrases, else its Wikipedia
    article. A bare mention shows a thing exists, not that it fits: "Cambridge Brewing" is written about,
    but in Kendall Square, not Central."""
    import judge
    import corpus as corpus_module
    names = [candidate['name']] + candidate['aliases']
    counts = {}
    for name in [candidate['name']] + corpus_module.countable_aliases(candidate['aliases']):   # never "boba" for Boba Guys
        _, n = judge.corpus_snippets(name)
        if n:
            counts = n
            break
    writing, together = cooccurring(corpus, names, question['phrases']) if corpus else ([], 0)
    articles = []
    if not together and question['topic'] not in NO_WIKIPEDIA:
        keywords = ' '.join(['MIT'] + [w for w in judge.normalize(question['prompt']).split() if w not in judge.KEYWORD_SKIP][:3])
        try:
            articles = [a for a in judge.wikipedia(candidate['name'], keywords) if a['source'].startswith('Wikipedia article')]
        except judge.EvidenceUnavailable:
            articles = []
    evidence = writing + articles
    if not evidence:
        return {'valid': 0.0, 'mentions': counts, 'together': 0, 'wiki': None}
    state = {'question': question['prompt'], 'what_counts': question['what_counts'], 'answer': candidate['name'],
             'other_names': candidate['aliases'], 'evidence': evidence}
    body = {'model': judge.model(), 'state': state, 'questions': {'valid': {'type': 'noul', 'instructions': VERIFY_INSTRUCTIONS}}}
    try:
        answers = judge.call(body, liquid_key)
    except OSError as exc:
        return {'valid': None, 'error': str(exc)[:120]}
    return {'valid': float((answers.get('valid') or {}).get('noul', 0) or 0), 'mentions': counts, 'together': together,
            'wiki': articles[0]['source'].split(': ', 1)[1] if articles else None}


def accepted(check):
    """Kept only if the evidence itself shows it fits: student writing that mentions it with the question's
    topic, or its own Wikipedia article, judged valid from that evidence alone."""
    import judge
    return (check.get('valid') or 0) >= judge.VALID_MIN and bool(check.get('together') or check.get('wiki'))


def verified_aliases(candidate, corpus):
    """Names to accept: the official name, plus aliases students actually write or that are part of the name."""
    import judge
    name = judge.normalize(candidate['name'])
    out = [candidate['name']]
    for alias in candidate['aliases']:
        a = judge.normalize(alias)
        if len(a) < 2 or a == name:
            continue
        if f' {a} ' in f' {name} ' or (corpus and corpus.posts(alias)):
            out.append(alias)
    return list(dict.fromkeys(out))


# ---- the pipeline -----------------------------------------------------------------------------
def dedupe(kept):
    """One answer per thing: "The Middle East Restaurant" and "The Middle East Restaurant and Nightclub"."""
    import judge
    plain = lambda c: re.sub(r'^the ', '', judge.normalize(c['name']))
    out = []
    for c, chk in sorted(kept, key=lambda pair: len(pair[0]['name'])):
        if not any(f' {plain(o)} ' in f' {plain(c)} ' for o, _ in out):
            out.append((c, chk))
    return out


def discover_one(question, corpus, liquid_key, log=print):
    """Answers for one sharpened question, verified; returns the saved question or None."""
    candidates = brainstorm(question, corpus, log)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        checks = list(pool.map(lambda c: verify(question, c, corpus, liquid_key), candidates))
    kept = dedupe([(c, chk) for c, chk in zip(candidates, checks) if accepted(chk)])
    errors = sum(1 for chk in checks if chk.get('valid') is None)
    log(f'  {question["prompt"]}  {len(kept)} of {len(candidates)} answers verified' + (f' ({errors} could not be checked)' if errors else ''))
    if len(kept) < MIN_ANSWERS:
        return None
    qid = 'disc:' + _slug(question['prompt'])
    entries = []
    for c, chk in kept:
        import judge
        key = f'{qid}:{judge.normalize(c["name"]).replace(" ", "-")[:40]}'
        url = (f'https://en.wikipedia.org/wiki/{chk["wiki"].replace(" ", "_")}' if chk.get('wiki')
               else 'https://mitadmissions.org/?s=' + re.sub(r'\s+', '+', c['name']))   # where students wrote about it
        entries.append({'key': key, 'name': c['name'], 'aliases': verified_aliases(c, corpus), 'url': url,
                        'mentions': sum((chk.get('mentions') or {}).values()), 'valid': round(chk['valid'], 2)})
    return {'id': qid, 'prompt': question['prompt'], 'what_counts': question['what_counts'], 'topic': question['topic'],
            'family': FAMILY_OF_TOPIC.get(question['topic'], 'lore'), 'idea': question['idea'],
            'made': dt.date.today().isoformat(), 'answers': entries}


def run(ideas=None, max_questions=None, log=print, budget_dollars=None):
    """Ideas -> sharpened questions -> verified answers, saved to data/proposals/discovered.json. Returns how many."""
    import judge
    import quality
    import families
    from sources import Sources
    pq, provider, key = _llm()
    liquid_key = judge.api_key()
    if not key or not liquid_key:
        raise SystemExit('discover.py needs an LLM key (OPENAI_API_KEY or GROQ_API_KEY) and LIQUID_API_KEY in .env')
    src = Sources()
    corpus = src.corpus()
    judge._CORPUS = corpus
    saved = _load(SAVED, [])
    tried = _load(TRIED, {})
    specs = families.all_specs(src, dt.date.today(), log=lambda m: None)
    existing = [s.prompt for ss in specs.values() for s in ss] + [q['prompt'] for q in saved]
    if ideas is None:
        ideas = owner_ideas() + REVIEW_IDEAS + ideate(corpus, log=log)
    ideas = [i for i in dict.fromkeys(ideas) if i not in tried]
    log(f'{len(ideas)} new ideas; sharpening with {provider} ({pq.model_for(provider)})')
    sharpened = sharpen(ideas, existing, log)
    for row in sharpened:
        tried[row['idea']] = {'keep': row['keep'], 'prompt': row['prompt'], 'reason': row['reason']}
    _save(TRIED, tried)
    kept = [q for q in sharpened if q['keep'] and q['prompt'] not in existing]
    log(f'{len(kept)} of {len(sharpened)} ideas make good questions; finding and verifying answers')
    made = 0
    within = lambda: budget_dollars is None or provider != 'openai' or quality.spent(pq.model_for(provider)) < budget_dollars
    for question in kept[:max_questions]:
        if not within():
            log('Budget reached; stopping')
            break
        try:
            found = discover_one(question, corpus, liquid_key, log)
        except OSError as exc:
            log(f'  {question["prompt"]}: stopped ({exc})')
            continue
        tried[question['idea']]['answers'] = len(found['answers']) if found else 0
        _save(TRIED, tried)
        if found:
            saved = [q for q in _load(SAVED, []) if q['id'] != found['id']] + [found]
            _save(SAVED, saved)
            rules = judge._load_rules()
            rules[found['id']] = {'prompt': found['prompt'], 'text': found['what_counts']}
            judge.RULES.parent.mkdir(parents=True, exist_ok=True)
            judge.RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=1), encoding='utf-8')
            made += 1
    log(f'Saved {made} new questions (about ${quality.spent(pq.model_for(provider)):.2f} of {provider} so far, '
        f'{pq.USAGE["calls"]} calls)')
    return made


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--show', action='store_true')
    parser.add_argument('--max', type=int, default=None, help='at most this many questions')
    parser.add_argument('--budget', type=float, default=2.0, help='stop at about this many dollars (OpenAI)')
    args = parser.parse_args()
    if args.run:
        run(max_questions=args.max, budget_dollars=args.budget)
    else:
        for q in _load(SAVED, []):
            print(f'{q["prompt"]}  [{q["id"]}, {len(q["answers"])} answers]\n   {q["what_counts"]}')
            print('   ' + '; '.join(f'{a["name"]} ({a["mentions"]})' for a in sorted(q['answers'], key=lambda a: -a['mentions'])))


if __name__ == '__main__':
    main()
