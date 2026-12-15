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
import collections
import concurrent.futures
import datetime as dt
import hashlib
import json
import random
import re

import places
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SAVED = ROOT / 'data' / 'proposals' / 'discovered.json'
TRIED = ROOT / 'data' / 'proposals' / 'discovered-tried.json'
IDEAS_FILE = ROOT / 'data' / 'proposals' / 'question-ideas.txt'
MIN_ANSWERS = 6          # verified answers a question needs (the answer judge accepts other correct ones in play)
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
    """OpenAI within its budgets, Groq past them or when OpenAI fails (propose_questions.ask, provider "auto")."""
    import propose_questions as pq
    return pq, 'auto', pq.api_key('auto')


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
          'questions whose answers are opinions. Prefer a clear category students talk about ("Name an MIT a cappella '
          'group", "Name a bar near Kendall", "Name an MIT dorm tradition") over a narrow property ("a spot known for '
          'spontaneous jams", "a building where cyclists can shower"): a category has many answers that student '
          'writing names together with it.')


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
    'obvious to obscure; it is fun to answer and compare. Prefer the plain category to a narrow property: sharpen "a '
    'spot known for spontaneous music jams" to "Name an MIT music group" or drop it, because answers must be shown by '
    'student writing that names them with the topic. Drop ideas whose answers are opinions or activities that '
    'cannot be checked ("a recurring complaint", "something students do to procrastinate"), that need one narrow year '
    'or detail, or that use administrative wording. For each kept idea give: prompt (starts with "Name", plain '
    'student language, ends with a period); what_counts (2-3 sentences: the real-world rule a judge uses for ANY '
    'typed answer, settling edge cases such as current vs former, on vs near campus, official vs nickname; never '
    'require a particular list or website; state no fact you are unsure of); phrases (3-6 short phrases MIT students '
    'would write when talking about this, used to search their writing, e.g. "free food", "late night", "p set"; '
    'lowercase words for the activity or topic, NEVER names of answers, places, groups or classes: for "Name a '
    'place students study late at night" give "study late", "all nighter", "pset", not "Hayden Library"); '
    'topic (one of: ' + ', '.join(TOPICS) + '); and, only when every answer is a place of some kind in one area: area '
    '(e.g. "Central Square, Cambridge, MA"), place_tags (OpenStreetMap tags for those kinds of places, e.g. '
    '["amenity=restaurant", "amenity=cafe"]; keys amenity, shop, leisure, tourism, historic, craft or sport) and '
    'radius (metres around the area\'s centre, 300-1500); otherwise area "" and place_tags []. Boston and Cambridge '
    'questions are welcome: Central Square, Kendall, Harvard Square, the North End, Chinatown and the T are familiar '
    'territory for MIT students.')


def _area(value):
    """An off-campus area such as "Central Square, Cambridge, MA". MIT's own campus is not an area: there the
    question's subject, not location, is what must be shown, and OpenStreetMap does not list dorm lounges."""
    area = str(value or '').strip()[:80]
    first = area.split(',')[0].lower()
    return '' if not area or 'mit' in first.split() or 'campus' in first else area


def _radius(value):
    try:
        return max(300, min(int(value), 1500))
    except (TypeError, ValueError):
        return 500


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
                           '"phrases": ["..."], "topic": "...", "area": "", "place_tags": [], "radius": 500, '
                           '"reason": "short, if dropped"}]}'}], key, provider=provider)
        rows = {r.get('n'): r for r in (reply.get('ideas', []) if isinstance(reply, dict) else []) if isinstance(r, dict)}
        for n, idea in enumerate(part, 1):
            row = rows.get(n) or {}
            keep = row.get('keep') is True and str(row.get('prompt', '')).startswith('Name')
            out.append({'idea': idea, 'keep': keep, 'prompt': str(row.get('prompt', '')).strip(),
                        'what_counts': str(row.get('what_counts', '')).strip()[:600],
                        'phrases': [str(p).strip() for p in (row.get('phrases') or []) if str(p).strip()][:6],
                        'topic': row.get('topic') if row.get('topic') in TOPICS else 'culture',
                        'area': _area(row.get('area')),
                        'place_tags': places.clean_tags(row.get('place_tags')),
                        'radius': _radius(row.get('radius')),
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
    excerpts = corpus_excerpts(corpus, search_phrases(question, corpus), rng=random.Random(question['prompt'])) if corpus else []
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


# ---- 2b. candidates from sources, not from memory ---------------------------------------------
# The brainstorm only finds what the LLM recalls. These find answers it may never have heard of: names that keep
# turning up near the question's phrases in student writing, places of the right kind in the right area on
# OpenStreetMap, and answers players typed that the judge accepted. All are verified the same way.
WRITING_CANDIDATES = 25
WRITING_DOCS = 400          # documents read for one question
WINDOW = 300                # characters either side of a question phrase
WORD = r"(?:[A-Z][\w'’&\-]*(?:\.\w+)*|\d+[\w'’]*)"      # "bb.q" keeps its dot; a sentence's full stop ends a name
NAME = re.compile(WORD + r"(?:[ \t]+(?:(?:of|the|and|de|la|du|&|at|on)[ \t]+)?" + WORD + "){0,4}")
CONTRACTION = re.compile(r"[’'](?:ll|re|ve|d|m)$", re.I)
NOT_NAMES = {'mit', 'i', 'the', 'a', 'cambridge', 'boston', 'massachusetts', 'ma', 'usa', 'us', 'america', 'january',
             'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november',
             'december', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday', 'iap', 'ok',
             'professor', 'prof', 'dr', 'mr', 'ms', 'mrs', 'course', 'class', 'freshman', 'freshmen', 'sophomore',
             'junior', 'senior', 'students', 'student', 'campus', 'tech', 'the tech', 'ive', 'im', 'id', 'ill', 'its',
             'mits', 'previous', 'next', 'am', 'pm', 'asian', 'indian', 'american', 'chinese', 'mexican', 'italian',
             'japanese', 'korean', 'thai', 'french', 'english', 'harvard', 'red line', 'mbta', 'mass ave',
             'massachusetts avenue', 'cpw', 'jan', 'feb', 'mar', 'apr', 'jun', 'jul', 'aug', 'sep', 'sept', 'oct',
             'nov', 'dec', 'urop', 'firehose', 'edit', 'update', 'ps', 'tl dr', 'lol', 'omg'}
STARTERS = {'once', 'when', 'and', 'but', 'so', 'if', 'then', 'having', 'here', 'heres', 'here’s', "here's", 'there',
            'this', 'that', 'these', 'those', 'after', 'before', 'while', 'also', 'my', 'our', 'we', 'you', 'they',
            'he', 'she', 'it', 'as', 'in', 'on', 'at', 'for', 'with', 'from', 'to', 'by', 'or', 'not', 'just', 'what',
            'why', 'how', 'where', 'who', 'yes', 'no', 'oh', 'well', 'now', 'today', 'tonight', 'every', 'some', 'all',
            'google', 'youtube', 'facebook', 'instagram'}
TIME_OR_NUMBER = re.compile(r'^(?:\d+\s*)+(?:am|pm|st|nd|rd|th|s)?$|^\d+\s*(?:am|pm)\b')


def writing_candidates(question, corpus, limit=WRITING_CANDIDATES):
    """Capitalised names that appear within a few sentences of the question's specific phrases in several
    documents of student writing, most documents first: [{"name", "aliases", "from"}]."""
    import judge
    import corpus as corpus_module
    if not corpus:
        return []
    phrases = specific_phrases(corpus, evidence_phrases(question, corpus) if _clean_area(question) else search_phrases(question, corpus))
    docs = set()
    for phrase in phrases:
        docs |= set(corpus.posts(phrase))
    if not docs:
        return []
    chosen = random.Random(question['prompt']).sample(sorted(docs), min(WRITING_DOCS, len(docs)))
    texts = corpus_module.raw_texts(chosen)
    pattern = re.compile('|'.join(r'\b' + r'\W+'.join(map(re.escape, judge.normalize(p).split())) + r'\b' for p in phrases), re.I)
    topic = {judge.normalize(w) for p in phrases for w in p.split()} | {judge.normalize(w) for w in question['prompt'].split()}
    common = corpus_module.common_words()
    found, spelled = {}, {}
    for i, text in texts.items():
        names = set()
        for m in pattern.finditer(text):
            window = text[max(0, m.start() - WINDOW):m.end() + WINDOW]
            for n in NAME.finditer(window):
                name = re.sub(r"^(?:the|a|an)\s+|(?:\s+\d+)+$|[\s.,'’-]+$", '', n.group(0), flags=re.I).strip()
                if CONTRACTION.search(name) or re.search(r'(?:^|\s)I(?:\s|$)', name) or name.split()[0].lower() in STARTERS:
                    continue
                key = judge.normalize(name)
                words = key.split()
                if (not words or key in NOT_NAMES or len(key) < 3 or all(w in topic or w in NOT_NAMES for w in words)
                        or TIME_OR_NUMBER.match(key) or not any(len(w) >= 3 and w.isalpha() for w in words)
                        or words[0] in NOT_NAMES and len(words) == 2
                        or (len(words) == 1 and (words[0] in common or words[0].isdigit()))):
                    continue
                names.add(key)
                spelled.setdefault(key, {}).setdefault(name, 0)
                spelled[key][name] += 1
        for key in names:
            found[key] = found.get(key, 0) + 1
    ranked = sorted((k for k, n in found.items() if n >= 2), key=lambda k: (-found[k], k))
    out = []
    for key in ranked:
        if any(f' {key} ' in f' {o} ' or f' {o} ' in f' {key} ' for o in (judge.normalize(c['name']) for c in out)):
            continue                      # "Toscanini" and "Toscanini's Ice Cream": one candidate
        out.append({'name': max(spelled[key], key=spelled[key].get), 'aliases': [], 'from': 'student writing'})
        if len(out) >= limit:
            break
    return out


def place_candidates(question):
    """Places of the question's kinds in its area, from OpenStreetMap (questions about an area only)."""
    import places
    if not _clean_area(question) or not question.get('place_tags'):
        return [], []
    try:
        found = places.nearby(question['area'], question['place_tags'], question.get('radius'))
    except places.PlacesUnavailable:
        return [], []
    return [{'name': p['name'], 'aliases': [], 'from': 'OpenStreetMap'} for p in found], found


# ---- what players answered on questions already played -----------------------------------------
PLAYED_LIMIT = 15          # recent played questions read for ideas
SIMILAR = 0.34             # content-word overlap that makes two prompts "similar"


def content_words(prompt):
    import judge
    return {w[:-1] if len(w) > 4 and w.endswith('s') else w
            for w in judge.normalize(prompt).split() if w not in PROMPT_SKIP and len(w) > 2}


def similar(a, b):
    x, y = content_words(a), content_words(b)
    return bool(x and y) and len(x & y) / len(x | y) >= SIMILAR


def played_questions(today=None, stats_dir=None, community_dir=None, limit=PLAYED_LIMIT):
    """Questions already played, most recent first, with what players answered: correct answers the lists missed
    (accepted by the judge), the listed answers players picked most, and answers players suggested.
    [{"prompt", "accepted", "picked", "suggested"}]. Only answer texts, never who gave them."""
    import answer_stats
    import community
    import judge
    today = (today or dt.date.today()).isoformat()
    stats = answer_stats.load_stats(stats_dir)
    out = []
    for path in sorted((ROOT / 'data' / 'packs-v2').glob('*.json'), reverse=True):
        if path.stem >= today:
            continue
        try:
            pack = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        accepted = {}
        for prompt, _typed, verdict in judge.accepted(pack, stats_dir):
            if verdict.get('kind') == 'new' and verdict.get('name'):
                accepted.setdefault(prompt, []).append(verdict['name'])
        suggestions = answer_stats._read_json(community._path(pack['date'], community_dir), {}).get(pack['id'], {})
        for index, q in enumerate(pack['questions']):
            picks = sorted(((stats.get(answer_stats.answer_key(a), {}).get('picked', 0), a[0][0]) for a in q['answers']),
                           reverse=True)
            row = {'prompt': q['prompt'], 'accepted': list(dict.fromkeys(accepted.get(q['prompt'], [])))[:15],
                   'picked': [name for n, name in picks if n > 0][:10],
                   'suggested': [r['text'] for r in suggestions.get(str(index), {}).values()
                                 if len(r.get('up', [])) >= len(r.get('down', []))][:10]}
            if row['accepted'] or row['picked'] or row['suggested']:
                out.append(row)
        if len(out) >= limit:
            break
    return out[:limit]


def player_candidates(prompt, played=None, stats_dir=None):
    """Answers players gave on played questions with this or a similar prompt ("Name a restaurant in Central
    Square" feeds "Name a coffee shop near Central Square"): the judge-accepted ones and players' suggestions.
    They are candidates only; each is verified like any other."""
    played = played_questions(stats_dir=stats_dir) if played is None else played
    out = []
    for q in played:
        if q['prompt'] == prompt or similar(prompt, q['prompt']):
            out += [{'name': name, 'aliases': [], 'from': 'players'} for name in q['accepted'] + q['suggested']]
    return out


PLAYED_IDEAS = ('These MIT Krillion questions were already played. Under each are answers players gave: correct '
                'answers our list missed (accepted by the answer judge), the listed answers they picked most, and '
                'answers they suggested. Suggest new questions these answers point to: a narrower category many of '
                'them share (many bubble tea shops among "Name a restaurant in Central Square" -> "Name a bubble tea '
                'shop near MIT"), a related category students clearly know, or the same idea from another angle. Each '
                'prompt starts with "Name", is a clear category students talk about, and must not repeat a question '
                'listed here.')


def player_ideas(played, count=10, log=print):
    """New question ideas drawn from what players answered on played questions (one LLM request)."""
    pq, provider, key = _llm()
    if not key or not played:
        return []
    listing = '\n\n'.join(f'"{q["prompt"]}"' + ''.join(f'\n  {label}: ' + '; '.join(q[k]) for k, label in
                            (('accepted', 'accepted, not on our list'), ('picked', 'picked most'), ('suggested', 'suggested'))
                            if q[k]) for q in played)
    reply = pq.ask([{'role': 'system', 'content': 'You invent questions for an MIT trivia game. Reply with JSON only.'},
                    {'role': 'user', 'content': PLAYED_IDEAS + f'\n\nGive up to {count} ideas.\n\n{listing}'
                     + '\n\nJSON: {"ideas": ["Name ...", ...]}'}], key, provider=provider)
    ideas = [str(i).strip() for i in (reply.get('ideas', []) if isinstance(reply, dict) else []) if str(i).startswith('Name')]
    log(f'{len(ideas)} ideas drawn from what players answered')
    return ideas[:count]


def merge_candidates(*groups):
    """One candidate per thing across sources: the first spelling wins (the brainstorm's official names come
    first), the others become aliases."""
    import judge
    plain = lambda name: re.sub(r'^the ', '', judge.normalize(name))
    out = []
    for group in groups:
        for c in group:
            key = plain(c['name'])
            if not key:
                continue
            same = next((o for o in out if plain(o['name']) == key or any(plain(a) == key for a in o['aliases'])
                         or (len(key) >= 6 and (f' {key} ' in f' {plain(o["name"])} ' or f' {plain(o["name"])} ' in f' {key} '))), None)
            if same:
                same['aliases'] = list(dict.fromkeys(same['aliases'] + [c['name']] + c['aliases']))[:8]
                same['from'] = ', '.join(dict.fromkeys(same.get('from', 'LLM').split(', ') + [c.get('from', 'LLM')]))
            else:
                out.append(dict(c, aliases=list(c['aliases']), **{'from': c.get('from', 'LLM')}))
    return out


# ---- 3. verify --------------------------------------------------------------------------------
VERIFY_INSTRUCTIONS = (
    'Using ONLY the evidence given (not your memory), does it show that the answer satisfies the question under '
    'what_counts? For a place, the evidence must put it where the question says; for a property (free food, a '
    'nickname), the evidence must show that property. Answer no if the evidence does not show it, even if you think '
    'it might be true.')




def place_record(question, candidate):
    """The OpenStreetMap place this candidate names, among the question's nearby places, or None."""
    import judge
    plain = lambda name: re.sub(r'^the |s$', '', judge.normalize(name))
    names = {plain(n) for n in [candidate['name']] + candidate['aliases'] if len(plain(n)) >= 3}
    return next((p for p in question.get('nearby') or [] if plain(p['name']) in names), None)
GENERIC_SHARE = 0.03   # a phrase in more than 3% of documents ("food", "restaurants") says nothing about a topic
NEAR = 250             # characters: the answer and the topic phrase must be this close to count as together


def _clean_area(question):
    return _area(question.get('area'))


def evidence_phrases(question, corpus=None):
    """Phrases that put an answer in the question's subject. For a question about places in an area, the
    property being checked is location, so only the area's own name counts ("Central Square"), never "coffee shop"
    (unless the area's name is too common in student writing to place anything, like "MIT campus")."""
    area = _clean_area(question).split(',')[0].strip()
    if area and (corpus is None or specific_phrases(corpus, [area])):
        return [area]
    return topic_phrases(question, corpus)


NAMEISH = re.compile(r'(?<!^)\b[A-Z]|\d|^[A-Z]\S*$|^[A-Z][a-z]+ [A-Z]')   # "Hayden Library", "6.001", "WMBR"
PROMPT_SKIP = {'name', 'mit', 'an', 'a', 'the', 'that', 'which', 'where', 'who', 'is', 'are', 'can', 'you', 'your', 'of',
               'on', 'in', 'at', 'to', 'for', 'or', 'and', 'by', 'with', 'students', 'student', 'campus', 'commonly',
               'often', 'regularly', 'usually', 'known', 'well', 'one', 'something', 'someone', 'place', 'places', 'has'}


def topic_phrases(question, corpus=None):
    """The question's topic phrases, never answers: the editor's phrases minus anything that looks like a name
    (an LLM often lists guessed answers here, and evidence near an answer's rival says nothing). If fewer than two
    are left, phrases from the prompt's own words that student writing actually uses ("study late", "late at night")."""
    import judge
    given = [p for p in question.get('phrases') or [] if p.strip() and not NAMEISH.search(p.strip())]
    if corpus:
        given = specific_phrases(corpus, given)
    if len(given) >= 2 or not corpus:
        return given
    words = [w for w in judge.normalize(question['prompt']).split() if w not in PROMPT_SKIP]
    grams = [' '.join(words[i:i + n]) for n in (3, 2) for i in range(len(words) - n + 1)]
    return list(dict.fromkeys(given + specific_phrases(corpus, grams)))[:6]


def search_phrases(question, corpus=None):
    """Phrases used to find candidates in student writing: the area's name first, then the topic phrases."""
    area = _clean_area(question).split(',')[0].strip()
    return list(dict.fromkeys(([area] if area else []) + topic_phrases(question, corpus)))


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
    out = [{'source': 'student writing', 'text': '…' + corpus.texts[i][max(0, mid - width // 2):mid + width // 2].strip() + '…',
            'doc': i} for _, i, mid in close[:limit]]
    return out, len(close)


VALIDATOR_VERSION = 1       # what an answer's verification record was made by (raise it when verify() changes)
SOURCE_LABELS = {'admissions': 'MIT Admissions blog', 'thetech': 'The Tech', 'h2gamit': 'How to Get Around MIT'}


def provenance(item, corpus):
    """One evidence passage as stored with an answer: where it is and what it says."""
    if 'doc' in item and corpus is not None and hasattr(corpus, 'document'):
        doc = corpus.document(item['doc'])
        return {'source': SOURCE_LABELS.get(doc['source'], doc['source']), 'source_url': doc['url'], 'title': doc['title'],
                'published': doc['date'], 'evidence_text': item['text']}
    title = item['source'].split(': ', 1)[1] if ': ' in item['source'] else ''
    if item['source'].startswith('OpenStreetMap'):
        return {'source': 'OpenStreetMap', 'source_url': item['url'], 'title': title, 'published': '',
                'evidence_text': item['text'], 'website': item.get('website', '')}
    return {'source': 'Wikipedia', 'source_url': 'https://en.wikipedia.org/wiki/' + title.replace(' ', '_') if title else '',
            'title': title, 'published': '', 'evidence_text': item['text']}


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
    # Evidence by what is being checked: student writing about the question's subject; for a place in an area,
    # its OpenStreetMap record (kind, address, distance, website); and, when neither shows anything, its
    # Wikipedia article, on any topic (an article must carry the name, so a café without one costs one lookup).
    writing, together = cooccurring(corpus, names, evidence_phrases(question, corpus)) if corpus else ([], 0)
    place = place_record(question, candidate)
    mapped = [{'source': 'OpenStreetMap: ' + place['name'], 'text': places.evidence_text(place, question['area']),
               'url': place['url'], 'website': place['website']}] if place else []
    articles = []
    if not together and not mapped:
        keywords = ' '.join(['MIT'] + [w for w in judge.normalize(question['prompt']).split() if w not in judge.KEYWORD_SKIP][:3])
        try:
            articles = [a for a in judge.wikipedia(candidate['name'], keywords) if a['source'].startswith('Wikipedia article')]
        except judge.EvidenceUnavailable:
            articles = []
    evidence = writing + mapped + articles
    if not evidence:
        return {'valid': 0.0, 'mentions': counts, 'together': 0, 'wiki': None, 'evidence': []}
    state = {'question': question['prompt'], 'what_counts': question['what_counts'], 'answer': candidate['name'],
             'other_names': candidate['aliases'],
             'evidence': [{k: v for k, v in e.items() if k in ('source', 'text')} for e in evidence]}
    body = {'model': judge.model(), 'state': state, 'questions': {'valid': {'type': 'noul', 'instructions': VERIFY_INSTRUCTIONS}}}
    try:
        answers = judge.call(body, liquid_key)
    except OSError as exc:
        return {'valid': None, 'error': str(exc)[:120]}
    return {'valid': float((answers.get('valid') or {}).get('noul', 0) or 0), 'mentions': counts, 'together': together,
            'wiki': articles[0]['source'].split(': ', 1)[1] if articles else None, 'mapped': bool(mapped),
            'evidence': [provenance(e, corpus) for e in evidence]}   # exactly what the judge was shown


def accepted(check):
    """Kept only if the evidence itself shows it fits: student writing that mentions it with the question's
    topic, or its own Wikipedia article, judged valid from that evidence alone."""
    import judge
    return (check.get('valid') or 0) >= judge.VALID_MIN and bool(check.get('together') or check.get('wiki') or check.get('mapped'))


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


def verification_record(check, today=None):
    """An answer's audit trail: the passage(s) it was accepted on, where they are, how sure the judge was,
    when, and by which version of the check. Its url is the actual post, article or Wikipedia page."""
    evidence = [e for e in check.get('evidence', []) if e.get('evidence_text')][:3]
    return {'url': next((e['source_url'] for e in evidence if e.get('source_url')), ''), 'valid': round(check['valid'], 2),
            'verification': {'status': 'supported' if accepted(check) else 'unsupported',
                             'confidence': round(check['valid'], 2),
                             'method': ', '.join(m for m, used in (('student writing', check.get('together')),
                                                                  ('OpenStreetMap', check.get('mapped')),
                                                                  ('Wikipedia article', check.get('wiki'))) if used),
                             'evidence': evidence, 'verified_at': (today or dt.date.today()).isoformat(),
                             'validator_version': VALIDATOR_VERSION}}


def discover_one(question, corpus, liquid_key, log=print):
    """Answers for one sharpened question, verified; returns the saved question or None."""
    found_in_places, nearby_places = place_candidates(question)
    candidates = merge_candidates(brainstorm(question, corpus, log), found_in_places,
                                  writing_candidates(question, corpus), player_candidates(question['prompt']))
    question = dict(question, nearby=nearby_places)
    sources = collections.Counter(src for c in candidates for src in c['from'].split(', '))
    log(f'  {question["prompt"]}  {len(candidates)} candidates (' + ', '.join(f'{n} from {k}' for k, n in sources.items()) + ')')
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
        entries.append(dict({'key': key, 'name': c['name'], 'aliases': verified_aliases(c, corpus), 'found_by': c.get('from', 'LLM')},
                            **verification_record(chk), mentions=sum((chk.get('mentions') or {}).values())))
    return {'id': qid, 'prompt': question['prompt'], 'what_counts': question['what_counts'], 'topic': question['topic'],
            'phrases': question.get('phrases', []), 'area': question.get('area', ''),
            'place_tags': question.get('place_tags', []), 'radius': question.get('radius'),
            'family': FAMILY_OF_TOPIC.get(question['topic'], 'lore'), 'idea': question['idea'],
            'made': dt.date.today().isoformat(), 'answers': entries}


# ---- the idea queue (data/proposals/discovered-tried.json) -----------------------------------
# Each idea has a status. Only "verified" and "rejected" are final; everything else waits for a later run, so an
# idea that was sharpened but not reached today (the daily job verifies 4 a day), or that hit a network error,
# is never lost.
PROPOSED = 'proposed'     # not sharpened yet (or the sharpening reply skipped it)
QUEUED = 'queued'         # sharpened into a good question; waiting for its answers to be found and verified
RETRY = 'retry'           # finding answers failed for a temporary reason (network, rate limit); tried again later
VERIFIED = 'verified'     # saved to discovered.json
REJECTED = 'rejected'     # dropped by the editor, a duplicate, too few verified answers, or failed MAX_ATTEMPTS times
MAX_ATTEMPTS = 3


def status(row):
    """An idea's status (rows saved before statuses existed are read from what they hold)."""
    if row.get('status'):
        return row['status']
    if 'answers' in row:
        return VERIFIED if row['answers'] >= MIN_ANSWERS else REJECTED
    return REJECTED if row.get('keep') is False else PROPOSED


def queue(tried):
    """Ideas waiting for answers, oldest first (temporary failures after fresh ones of the same day)."""
    waiting = [(row.get('since', ''), row.get('status') == RETRY, idea) for idea, row in tried.items()
               if status(row) in (QUEUED, RETRY) and row.get('prompt')]
    return [idea for *_, idea in sorted(waiting)]


def run(ideas=None, max_questions=None, log=print, budget_dollars=None):
    """Ideas -> sharpened questions -> verified answers, saved to data/proposals/discovered.json. Returns how many.
    Works through the queue first; new ideas are only drawn (and sharpened) when the queue is shorter than
    max_questions, so no idea is sharpened twice or dropped unprocessed."""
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
    today = dt.date.today().isoformat()
    for row in tried.values():
        row['status'] = status(row)
    specs = families.all_specs(src, dt.date.today(), log=lambda m: None)
    existing = [s.prompt for ss in specs.values() for s in ss] + [q['prompt'] for q in saved]
    wanted = max_questions if max_questions is not None else float('inf')

    # 1. New ideas, only when the queue cannot fill this run. Recorded before sharpening, so a crash loses none.
    if ideas is not None or len(queue(tried)) < wanted:
        if ideas is not None:
            fresh = [(i, 'given') for i in ideas]
        else:
            fresh = ([(i, 'owner list') for i in owner_ideas()] + [(i, 'reviewer examples') for i in REVIEW_IDEAS]
                     + [(i, 'student writing') for i in ideate(corpus, log=log)]
                     + [(i, 'player answers') for i in player_ideas(played_questions(), log=log)])
        for idea, origin in fresh:
            if idea not in tried:
                tried[idea] = {'status': PROPOSED, 'since': today, 'origin': origin}
        _save(TRIED, tried)
    # 2. Sharpen whatever is still only proposed.
    proposed = [i for i, row in tried.items() if row['status'] == PROPOSED]
    if proposed and (ideas is not None or len(queue(tried)) < wanted):
        log(f'{len(proposed)} ideas to sharpen with {pq.route()[0]} ({pq.model_for(provider)})')
        taken = set(existing) | {tried[i].get('prompt') for i in queue(tried)}
        for row in sharpen(proposed, existing, log):
            if not row['prompt'] and not row['reason']:   # the reply skipped this idea: it stays proposed, twice at most
                skipped = tried[row['idea']]['sharpen_skips'] = tried[row['idea']].get('sharpen_skips', 0) + 1
                if skipped >= 2:
                    tried[row['idea']].update(status=REJECTED, reason='the editor never answered for this idea')
                continue
            fields = {k: row.get(k) for k in ('prompt', 'what_counts', 'phrases', 'topic', 'area', 'place_tags', 'radius', 'reason')}
            if not row['keep']:
                tried[row['idea']].update(fields, status=REJECTED)
            elif row['prompt'] in taken:
                tried[row['idea']].update(fields, status=REJECTED, reason='the game already has this question')
            else:
                tried[row['idea']].update(fields, status=QUEUED, keep=True)
                taken.add(row['prompt'])
        _save(TRIED, tried)
    waiting = queue(tried)
    log(f'{len(waiting)} questions waiting for answers; verifying up to {min(len(waiting), wanted)}')

    # 3. Find and verify answers for the oldest waiting questions.
    made = 0
    within = lambda: budget_dollars is None or pq.spent_openai()[0] < budget_dollars   # (past it, calls go to Groq anyway)
    for idea in waiting[:max_questions]:
        if not within():
            log('Budget reached; stopping (the rest stay queued)')
            break
        row = tried[idea]
        if row['prompt'] in existing:
            row.update(status=REJECTED, reason='the game already has this question')
            _save(TRIED, tried)
            continue
        question = dict({k: row.get(k) for k in ('prompt', 'what_counts', 'phrases', 'topic', 'area', 'place_tags', 'radius')},
                        idea=idea)
        try:
            found = discover_one(question, corpus, liquid_key, log)
        except (OSError, ValueError) as exc:
            row['attempts'] = row.get('attempts', 0) + 1
            row.update(status=RETRY if row['attempts'] < MAX_ATTEMPTS else REJECTED, error=str(exc)[:160])
            log(f'  {row["prompt"]}: stopped ({exc}); ' + ('will retry' if row['status'] == RETRY else 'giving up'))
            _save(TRIED, tried)
            continue
        row['answers'] = len(found['answers']) if found else 0
        row['status'] = VERIFIED if found else REJECTED
        if not found:
            row['reason'] = f'fewer than {MIN_ANSWERS} answers could be verified'
        _save(TRIED, tried)
        if found:
            saved = [q for q in _load(SAVED, []) if q['id'] != found['id']] + [found]
            _save(SAVED, saved)
            existing.append(found['prompt'])
            rules = judge._load_rules()
            rules[found['id']] = {'prompt': found['prompt'], 'text': found['what_counts']}
            judge.RULES.parent.mkdir(parents=True, exist_ok=True)
            judge.RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=1), encoding='utf-8')
            made += 1
    log(f'Saved {made} new questions; {len(queue(tried))} still queued '
        + f'({pq.USAGE["calls"]} LLM calls; OpenAI today ${pq.spent_openai()[0]:.2f}, this month ${pq.spent_openai()[1]:.2f})')
    return made


def reverify(question_id, log=print, phrases=None, settings=None):
    """Check every answer of a saved question again and store fresh evidence (for an answer players dispute,
    an old verification, or a question saved before evidence was kept). Answers the evidence no longer
    supports are marked unsupported and leave the game. Returns (supported, unsupported)."""
    import judge
    from sources import Sources
    liquid_key = judge.api_key()
    if not liquid_key:
        raise SystemExit('reverify needs LIQUID_API_KEY in .env')
    saved = _load(SAVED, [])
    q = next((q for q in saved if q['id'] == question_id), None)
    if q is None:
        raise SystemExit(f'No saved question {question_id}')
    corpus = Sources().corpus()
    judge._CORPUS = corpus
    if phrases is None and not q.get('phrases'):
        idea = q.get('idea') or q['prompt']
        known = _load(TRIED, {}).get(idea, {}).get('phrases')
        phrases = known or (sharpen([q['prompt']], (), log=lambda m: None) or [{}])[0].get('phrases') or []
    q['phrases'] = phrases if phrases is not None else q['phrases']
    answers = {judge.normalize(a['name']) for a in q['answers']}
    usable = [p for p in q['phrases'] or [] if judge.normalize(p) and judge.normalize(p) not in answers]
    if len(usable) < 2:
        # Phrases made after the fact can be empty or just answers ("Baker House" for a dorm question): checking
        # against them would mark real answers unsupported, so the question is left exactly as it was.
        log(f'{q["prompt"]}: skipped, no usable search phrases ({q["phrases"]})')
        return None
    for k in ('area', 'place_tags', 'radius'):
        if not q.get(k) and (settings or {}).get(k):
            q[k] = settings[k]
    question = {'prompt': q['prompt'], 'what_counts': q['what_counts'], 'phrases': q['phrases'], 'topic': q['topic'],
                'area': q.get('area', ''), 'place_tags': q.get('place_tags', []), 'radius': q.get('radius')}
    if question['area'] and question['place_tags']:
        try:
            question['nearby'] = places.nearby(question['area'], question['place_tags'], question['radius'])
        except places.PlacesUnavailable:
            question['nearby'] = []
    candidates = [{'name': a['name'], 'aliases': [x for x in a['aliases'] if x != a['name']]} for a in q['answers']]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        checks = list(pool.map(lambda c: verify(question, c, corpus, liquid_key), candidates))
    good = bad = 0
    for answer, check in zip(q['answers'], checks):
        if check.get('valid') is None:
            log(f'  {answer["name"]}: could not be checked ({check.get("error")}); kept as it was')
            continue
        answer.update(verification_record(check))
        answer['mentions'] = sum((check.get('mentions') or {}).values()) or answer.get('mentions', 0)
        if answer['verification']['status'] == 'supported':
            good += 1
        else:
            bad += 1
            log(f'  {answer["name"]}: no longer supported (confidence {answer["verification"]["confidence"]})')
    _save(SAVED, saved)
    log(f'{q["prompt"]}: {good} supported, {bad} unsupported')
    return good, bad


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--show', action='store_true')
    parser.add_argument('--max', type=int, default=None, help='at most this many questions')
    parser.add_argument('--budget', type=float, default=2.0, help='stop at about this many dollars (OpenAI)')
    parser.add_argument('--reverify', metavar='ID', nargs='+', help='check a saved question\'s answers again ("all" for every one)')
    parser.add_argument('--queue', action='store_true', help='show the idea queue')
    args = parser.parse_args()
    if args.run:
        run(max_questions=args.max, budget_dollars=args.budget)
    elif args.reverify:
        saved = _load(SAVED, [])
        ids = [q['id'] for q in saved] if args.reverify == ['all'] else args.reverify
        # Questions saved before phrases were kept: their search phrases come from one batched sharpening pass.
        missing = [q for q in saved if q['id'] in ids and not q.get('phrases')]
        found = {row['idea']: row for row in sharpen([q['prompt'] for q in missing])} if missing else {}
        for qid in ids:
            q = next((q for q in saved if q['id'] == qid), {})
            row = found.get(q.get('prompt')) or {}
            reverify(qid, phrases=q.get('phrases') or row.get('phrases'), settings=row)
    elif args.queue:
        tried = _load(TRIED, {})
        counts = collections.Counter(status(r) for r in tried.values())
        print(', '.join(f'{k}: {n}' for k, n in counts.most_common()))
        for idea in queue(tried):
            print(f'  [{tried[idea].get("status") or status(tried[idea])}] {tried[idea]["prompt"]}')
    else:
        for q in _load(SAVED, []):
            print(f'{q["prompt"]}  [{q["id"]}, {len(q["answers"])} answers]\n   {q["what_counts"]}')
            print('   ' + '; '.join(f'{a["name"]} ({a["mentions"]})' for a in sorted(q['answers'], key=lambda a: -a['mentions'])))


if __name__ == '__main__':
    main()
