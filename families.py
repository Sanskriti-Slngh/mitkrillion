"""Turn MIT sources into question candidates ("specs") and score them into questions.

A spec knows its answers up front, so the daily selector can reject repeats and
overlaps cheaply. Pageviews (the expensive part) are fetched only when a spec is
built into a question.

Scoring rule for every question: answers are ordered from most common to least
common, and the most common earn the fewest points. The single least common
answer is the Brass Rat (100).
"""
from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import re
import unicodedata
import urllib.parse

import corpus as corpus_module
import mit_bank
import mit_people

FAMILIES = ('people', 'clubs', 'lore', 'hacks', 'news', 'academics')
FAMILY_NAMES = {'people': 'MIT PEOPLE', 'clubs': 'CLUBS & STUDENT LIFE', 'lore': 'CAMPUS LORE',
                'hacks': 'HACKS', 'news': 'THIS WEEK AT MIT', 'academics': 'ACADEMICS'}
MAX_ANSWERS = 40
STOPWORDS = {'the', 'a', 'an', 'of', 'on', 'in', 'at', 'and', 'for', 'to', 'mit', 'with', 'from', 'by', 'is', 'as', 'into'}


@dataclasses.dataclass
class Entry:
    key: str                     # stable answer id, used for player statistics
    aliases: list                # first alias is the displayed answer
    url: str
    wiki: str | None = None      # English Wikipedia title for pageviews
    wiki_candidates: tuple = ()  # titles to try when the article is not known
    signal: float | None = None  # source familiarity: higher means more commonly known
    detail: str = ''
    familiarity: int | None = None  # how often MIT students write about it, in blog-post units (None: no corpus)
    written: str = ''             # e.g. "Mentioned in 12 MIT student blog posts and 3 Tech articles"
    count_aliases: tuple = ()     # aliases to count in the corpus, if not all of them (e.g. full names only)
    context_aliases: tuple = ()   # aliases that count only in posts mentioning a context phrase (a bare surname)
    context: tuple = ()           # e.g. every class number in the professor's course
    context_only: bool = False    # count only in documents mentioning a context phrase (slang: posts about MIT lingo)
    context_note: str = ''        # what those documents are about, for the answer detail ("about MIT lingo")
    members: int = 0              # verified players who list this club on their profile (profiles.club_counts)


@dataclasses.dataclass
class Spec:
    id: str
    family: str
    category: str
    prompt: str
    source_title: str
    source_url: str
    entries: list
    method: str                  # 'pageviews', 'signal' or 'order'
    scoring: str
    coverage: str
    exempt_overlap: bool = False  # weekly news questions are dated, so recurring tags are allowed
    depth: str = 'deep'           # 'everyday' or 'deep'; measured from the student corpus by classify_depth
    group: str = ''               # questions in one group (e.g. per-course professors) are spread across days


def normalize(value):
    value = unicodedata.normalize('NFKD', str(value).lower()).replace("'", '').replace('’', '')
    return re.sub(r'[^a-z0-9+πφ]+', ' ', value).strip()


def stable(text):
    return int(hashlib.sha256(text.encode()).hexdigest()[:8], 16)


def wiki_url(title):
    return 'https://en.wikipedia.org/wiki/' + urllib.parse.quote(title.replace(' ', '_'), safe='()_,\'-.')


# ---- aliases -------------------------------------------------------------
def person_aliases(label, article=None):
    out = [label]
    for name in (label, re.sub(r'\s*\(.*\)$', '', article or '')):
        if not name:
            continue
        out.append(name)
        parts = name.replace(',', '').split()
        core = [p for p in parts if p.rstrip('.') not in ('Jr', 'Sr', 'II', 'III', 'IV')]
        no_initials = [p for i, p in enumerate(core) if i in (0, len(core) - 1) or not re.match(r'^[A-Z]\.?$', p)]
        out.append(' '.join(no_initials))
        if len(core) >= 2:
            out.append(core[0] + ' ' + core[-1])
            out.append(core[-1])  # surname; dropped later if two answers share it
    return list(dict.fromkeys(a for a in out if len(normalize(a)) >= 3))


def title_aliases(title):
    base = re.sub(r'\s*\((?:[^)]*)\)$', '', title).strip()
    out = [base, title]
    for pattern in (r'^MIT\s+', r'^The\s+', r'\s+(?:at|of) (?:MIT|the Massachusetts Institute of Technology)$',
                    r'\s+at the Massachusetts Institute of Technology$'):
        short = re.sub(pattern, '', base, flags=re.I).strip()
        if short != base and (' ' in short or len(short) >= 7):  # "MIT Press" must not become "Press"
            out.append(short)
    acronym = re.search(r'\(([A-Z][A-Za-z0-9&]{1,9})\)', title)
    if acronym:
        out.append(acronym.group(1))
    return list(dict.fromkeys(a for a in out if len(normalize(a)) >= 2))


def hack_aliases(entry):
    title = entry['title'].strip(' .!"“”')
    out = title_aliases(title)
    if entry['text'] != entry['title'] and len(entry['text']) <= 90:
        out.append(entry['text'])
    slug = entry['slug'].rsplit('/', 1)[-1]
    words = re.sub(r'[_\-]+', ' ', slug).strip()
    if re.search(r'[a-z]{3}', words) and not re.match(r'^[0-9a-f]{8}$', slug):
        out.append(words)
    return list(dict.fromkeys(a for a in out if len(normalize(a)) >= 3))


# ---- people (Wikidata + Wikipedia pageviews) -------------------------------
PEOPLE_SCORING = ('Points follow measured fame: answers with the most English Wikipedia pageviews over the last '
                  '12 months score least, and the least viewed answer is the Brass Rat.')


def _person_entry(qid, info):
    aliases = person_aliases(info['label'], info['article'])
    return Entry(key='wd:' + qid, aliases=aliases, url=wiki_url(info['article']), wiki=info['article'],
                 signal=info.get('sitelinks', 0), count_aliases=tuple(a for a in aliases if ' ' in a.strip()) or tuple(aliases[:1]))


SPLIT_BY_BIRTH_YEAR = False   # "(born 1940 or later)" asks players to know birth years: off


def _people_pool(spec_id, people, prompt, source_url, family='people', category='MIT PEOPLE'):
    """One or two specs from a pool; large pools split into disjoint birth-year eras."""
    ranked = sorted(people.items(), key=lambda kv: (-kv[1].get('sitelinks', 0), kv[0]))
    specs = []

    def make(suffix, rows, prompt_text):
        rows = rows[:MAX_ANSWERS]
        if len(rows) >= 7:
            specs.append(Spec(id=spec_id + suffix, family=family, category=category, prompt=prompt_text,
                              source_title='Wikidata: MIT alumni and staff', source_url=source_url,
                              entries=[_person_entry(q, info) for q, info in rows], method='pageviews',
                              scoring=PEOPLE_SCORING,
                              coverage=f'Answers are the {min(len(rows), MAX_ANSWERS)} best-known matches on Wikidata; '
                                       'other real matches may be missing.'))
    born = [r for r in ranked if r[1].get('birth')]
    if SPLIT_BY_BIRTH_YEAR and len(ranked) >= 16 and len(born) >= 14:
        # Split into disjoint birth-year eras (2-4, by size) at decade boundaries; each era is its own question.
        years = sorted(info['birth'] for _, info in born)
        parts = max(2, min(4, len(born) // 25))
        cuts = sorted({round(years[len(years) * k // parts] / 10) * 10 for k in range(1, parts)})
        bounds = [None] + cuts + [None]
        eras = [(lo, hi, [r for r in born if (lo is None or r[1]['birth'] >= lo) and (hi is None or r[1]['birth'] < hi)])
                for lo, hi in zip(bounds, bounds[1:])]
        if all(len(rows) >= 7 for _, _, rows in eras):
            base = prompt.rstrip('.')
            for lo, hi, rows in eras:
                if lo is None:
                    make(f':before{hi}', rows, f'{base} (born before {hi}).')
                elif hi is None:
                    make(f':from{lo}', rows, f'{base} (born {lo} or later).')
                else:
                    make(f':{lo}-{hi}', rows, f'{base} (born {lo}–{hi - 1}).')
            return specs
    make(':all', ranked, prompt)
    return specs


def wikidata_link(query):
    return 'https://query.wikidata.org/#' + urllib.parse.quote(query)


def people_specs(src, day):
    people = src.mit_people()
    specs = []
    relations = {'alum': 'Name an MIT alum who {}.', 'staff': 'Name someone who worked at MIT (faculty or staff) and {}.'}
    for rel, template in relations.items():
        prop = 'P69' if rel == 'alum' else 'P108'
        nobel_pool = {q: i for q, i in people.items() if any(rel in i['awards'].get(a, ()) for a in mit_people.NOBELS)}
        query = f'SELECT ?person WHERE {{ ?person wdt:{prop} wd:Q49108; wdt:P166/wdt:P31* wd:Q7191. }}'
        specs += _people_pool(f'wd:{rel}:nobel', nobel_pool, template.format('won a Nobel Prize (any field)'), wikidata_link(query))
        for award, predicate in mit_people.AWARDS.items():
            pool = {q: i for q, i in people.items() if rel in i['awards'].get(award, ())}
            query = f'SELECT ?person WHERE {{ ?person wdt:{prop} wd:Q49108; wdt:P166 wd:{award}. }}'
            specs += _people_pool(f'wd:{rel}:{award}', pool, template.format(predicate), wikidata_link(query))
    for occ, noun in mit_people.OCCUPATIONS.items():
        pool = {q: i for q, i in people.items() if occ in i['occupations']}
        query = f'SELECT ?person WHERE {{ ?person wdt:P69 wd:Q49108; wdt:P106 wd:{occ}. }}'
        specs += _people_pool(f'wd:alum:occ:{occ}', pool, f'Name an MIT alum who became {noun}.', wikidata_link(query))
    countries = collections.defaultdict(dict)
    names = {}
    for q, info in people.items():
        for cid, cname in info['countries'].items():
            countries[cid][q] = info
            names[cid] = cname
    for cid, pool in countries.items():
        query = f'SELECT ?person WHERE {{ ?person wdt:P69 wd:Q49108; wdt:P27 wd:{cid}. }}'
        specs += _people_pool(f'wd:alum:country:{cid}', pool, f'Name an MIT alum who was a citizen of {names[cid]}.', wikidata_link(query))
    try:
        companies = src.mit_founded_companies()
        query = 'SELECT ?company WHERE { ?company wdt:P112/wdt:P69 wd:Q49108. }'
        ranked = sorted(companies.items(), key=lambda kv: (-kv[1]['sitelinks'], kv[0]))[:MAX_ANSWERS]
        entries = [Entry(key='wd:' + q, aliases=title_aliases(i['label']) + title_aliases(i['article']), url=wiki_url(i['article']),
                         wiki=i['article'], signal=i['sitelinks']) for q, i in ranked]
        if len(entries) >= 7:
            specs.append(Spec(id='wd:founded-companies', family='people', category='MIT FOUNDERS',
                              prompt='Name a company co-founded by an MIT alum.', source_title='Wikidata: companies founded by MIT alumni',
                              source_url=wikidata_link(query), entries=entries, method='pageviews', scoring=PEOPLE_SCORING,
                              coverage='Answers are the best-known companies on Wikidata with an MIT-educated founder.'))
    except (OSError, ValueError, KeyError):
        pass
    entries = [Entry(key='president:' + normalize(name), aliases=person_aliases(name, name), url=wiki_url(name), wiki=name)
               for name in mit_people.PRESIDENTS]
    specs.append(Spec(id='lore:presidents', family='people', category='MIT PRESIDENTS',
                      prompt='Name an MIT president.',
                      source_title='Wikipedia: presidents of MIT', source_url=mit_people.PRESIDENTS_SOURCE,
                      entries=entries, method='pageviews', scoring=PEOPLE_SCORING,
                      coverage='Acting and interim presidents are not included.'))
    return specs


# ---- hacks (IHTFP Hack Gallery) ---------------------------------------------
HACK_SOURCE = 'https://hacks.mit.edu/Hacks/by_year/chronology.html'
HACK_SCORING = ('Best-known hacks score least: the Gallery’s own “Best of” picks first, then hacks from the last four years '
                '(current students saw them), Great Dome hacks, and hacks Wikipedia’s MIT articles describe. Player answers '
                'refine this over time.')
# Extra keyword groupings the Gallery's location pages do not cover.
HACK_THEMES = [
    ('rivals', 'involving Harvard or Caltech', lambda t: 'harvard' in t or 'caltech' in t),
]


HACK_GENERIC = {'hack', 'hacks', 'issue', 'student', 'students', 'newspaper', 'magazine', 'building', 'lobby', 'banner',
                'center', 'outside', 'inside', 'front', 'appears', 'appeared', 'giant', 'great', 'memorial', 'campus'}


def hack_fame(entry, article, document_frequency, total, best_of=(), day=None):
    """Higher means better known. Best-of picks dominate; recent and Dome hacks follow; Wikipedia mentions break ties.
    Words shared by many hack titles (Lobby, banner) count for little."""
    import math
    words = [w for w in dict.fromkeys(normalize(entry['title']).split())
             if w not in STOPWORDS and w not in HACK_GENERIC and len(w) >= 4]
    mentions = sum(math.log(total / document_frequency[w]) for w in words if re.search(r'\b' + re.escape(w) + r'\b', article))
    score = min(mentions, 6) / 6  # 0..1
    if entry['url'] in best_of:
        score += 10
    if day and day.year - entry['year'] <= 4:
        score += 3
    if 'dome' in entry['text'].lower():
        score += 1.5
    return score


def hack_detail(entry, best_of, day):
    notes = [str(entry['year'])]
    if entry['url'] in best_of:
        notes.append('a Hack Gallery “Best of” pick')
    elif day and day.year - entry['year'] <= 4:
        notes.append('recent: current students saw it')
    return ' · '.join(notes) + ' · ' + entry['text'][:120]


def hack_specs(src, day):
    hacks = src.hacks()
    try:
        article = normalize(src.hack_article_text())
    except (OSError, ValueError, KeyError):
        article = ''

    try:
        best_of = src.hack_best_of()
    except OSError:
        best_of = set()
    document_frequency = collections.Counter(w for h in hacks for w in set(normalize(h['title']).split()))

    def entry(h):
        return Entry(key='hack:' + h['slug'], aliases=hack_aliases(h), url=h['url'],
                     signal=hack_fame(h, article, document_frequency, len(hacks), best_of, day),
                     detail=hack_detail(h, best_of, day))

    def spec(spec_id, prompt, rows):
        return Spec(id=spec_id, family='hacks', category='MIT HACKS', prompt=prompt,
                    source_title='IHTFP Hack Gallery chronology', source_url=HACK_SOURCE,
                    entries=[entry(h) for h in rows], method='signal', scoring=HACK_SCORING,
                    coverage='Answers follow the Hack Gallery’s own list; some hacks are listed under the year they were documented.')
    specs = []
    # By decade, not by year: "the 2000s" is something players can place; "1999" is not.
    by_decade = collections.defaultdict(list)
    for h in hacks:
        by_decade[h['year'] // 10 * 10].append(h)
    group = []
    for decade in sorted(by_decade):  # merge thin decades into one range
        group.append(decade)
        rows = [h for d in group for h in by_decade[d]]
        if len(rows) >= 8:
            label = f'the {group[0]}s' if len(group) == 1 else f'the {group[0]}s–{group[-1]}s'
            specs.append(spec(f'hacks:decades:{group[0]}-{group[-1]}', f'Name an MIT hack from {label}.', rows))
            group = []
    try:
        locations = src.hack_locations()
    except OSError:
        locations = {}
    by_url = {h['url']: h for h in hacks}
    for name, (url, links) in locations.items():
        rows = [by_url[u] for u in sorted(links) if u in by_url]
        if len(rows) >= 7:
            place = re.sub(r'^Hacks\s+', '', name).strip().replace('Weisner', 'Wiesner')  # the Gallery's spelling slip
            key = url.rsplit('/', 1)[-1].removesuffix('.html')
            question = spec(f'hacks:place:{key}', f'Name an MIT hack {place[0].lower() + place[1:]}.', rows)
            question.source_url = url
            specs.append(question)
    for key, phrase, test in HACK_THEMES:
        rows = [h for h in hacks if test(h['text'].lower())]
        if len(rows) >= 7:
            specs.append(spec(f'hacks:theme:{key}', f'Name an MIT hack {phrase}.', rows))
    return specs


# ---- clubs and student life (MIT Engage) ------------------------------------
CLUB_SCORING = ('Best-known groups score least: groups with their own Wikipedia article rank first (by pageviews), then '
                'groups by how many Wikipedia articles mention them. Player answers refine this over time.')
CLUB_TYPES = {
    'Club Sport': ('club-sport', 'Name an MIT club sport.', 'everyday'),
    'FSILG': ('fsilg', 'Name an FSILG (frat, sorority, or living group) at MIT.', 'everyday'),
    'Residential Life': ('reslife', 'Name an MIT residential-life group.', 'deep'),
    'Student Programming Board': ('programming', 'Name an MIT student programming board.', 'deep'),
}
# Everyday wording for MIT Engage's club categories; categories not listed keep the literal Engage wording.
CLUB_PROMPTS = {
    'Academic and Pre-Professional': 'Name an MIT academic or pre-professional club.',
    'Activism': 'Name an MIT activism or advocacy group.',
    'Arts': 'Name an MIT arts club.',
    'Athletics and Outdoors': 'Name an MIT athletics or outdoors club.',
    'Community Service': 'Name an MIT community service group.',
    'Cultural': 'Name an MIT cultural club.',
    'Education': 'Name an MIT education or teaching club.',
    'Games and Puzzles': 'Name an MIT games club.',
    'Hobbies and Special Interests': 'Name an MIT hobby club.',
    'Performance': 'Name an MIT performing group (dance, music, theater, a cappella).',
    'Religious and Spiritual': 'Name an MIT religious or spiritual group.',
    'Technology': 'Name an MIT tech club.',
}


def club_aliases(name):
    out = title_aliases(name)
    for pattern in (r'\s+(?:at|of|@)\s+MIT$', r'^MIT\s+', r'\s*-\s*.*$', r'\s*\(.*?\)\s*'):
        short = re.sub(pattern, ' ', name, flags=re.I).strip()
        if short != name and (' ' in short or len(short) >= 6):
            out.append(short)
    return list(dict.fromkeys(a for a in out if len(normalize(a)) >= 2))


def _club_entry(gid, name, url):
    base = re.sub(r'\s+(?:at|of|@)\s+MIT$', '', name, flags=re.I).strip()
    candidates = [name] + ([f'MIT {base}'] if not base.upper().startswith('MIT') else []) + [f'{base} (MIT)']
    return Entry(key='club:' + gid, aliases=club_aliases(name), url=url, wiki_candidates=tuple(dict.fromkeys(candidates)))


UMBRELLA = re.compile(r'(?i)\bcouncil\b|panhellenic')   # governing bodies are listed as FSILGs but are not houses


def club_specs(src, day):
    categories, types = src.club_filters()
    specs = []
    for cid, cname in categories.items():
        url, groups = src.clubs(category=cid)
        if len(groups) >= 7:
            everyday = cname in CLUB_PROMPTS
            specs.append(Spec(id=f'clubs:cat:{cid}', family='clubs', category='CLUBS & STUDENT LIFE',
                              prompt=CLUB_PROMPTS.get(cname, f'Name an MIT club in “{cname}”.'),
                              source_title=f'MIT Engage: {cname} groups', source_url=url,
                              entries=[_club_entry(g, n, url) for g, n, _ in groups], method='pageviews',
                              scoring=CLUB_SCORING, coverage='Answers follow MIT Engage’s current directory, which changes as groups register.',
                              depth='everyday' if everyday else 'deep', group='clubs'))
    for tid, tname in types.items():
        if tname not in CLUB_TYPES:
            continue
        key, prompt, depth = CLUB_TYPES[tname]
        url, groups = src.clubs(group_type=tid)
        if len(groups) >= 7:
            specs.append(Spec(id=f'clubs:type:{key}', family='clubs', category='CLUBS & STUDENT LIFE', prompt=prompt,
                              source_title=f'MIT Engage: {tname}', source_url=url,
                              entries=[_club_entry(g, n, url) for g, n, _ in groups
                                       if not (key == 'fsilg' and UMBRELLA.search(n))], method='pageviews',
                              scoring=CLUB_SCORING, coverage='Answers follow MIT Engage’s current directory, which changes as groups register.',
                              depth=depth, group='greek' if key == 'fsilg' else 'clubs'))
    members = player_clubs(src)[0]
    for spec in specs:
        for e in spec.entries:
            e.members = members.get(e.key, (None, None, 0))[2]
    return specs


# ---- clubs players list on their profiles ---------------------------------------
# Verified players can list their clubs (profiles.py). Only counts are used, never who: a club counts once
# profiles.CLUB_MIN_PLAYERS different players list it, and nothing counts until profiles.CLUB_MIN_PROFILES
# players have listed clubs. The counts make the MIT Engage club questions' rarity better (a club many
# players are in scores less), and once enough clubs qualify they make a question of their own.
PLAYER_CLUB_QUESTION_MIN = 10      # clubs needed for the players' club question (a new edition each time this doubles)
PLAYER_CLUB_SCORING = ('Clubs the most players list on their profiles score least (only counts are used, never who); '
                       'how often MIT students write about a club adds the rest.')


def player_clubs(src, base=None):
    """(matched, unmatched): clubs players list, matched to MIT Engage's directory where possible.
    matched: answer key -> (name, url, players); unmatched: [(name, players)]."""
    cached = getattr(src, '_player_clubs', None)
    if cached is not None and base is None:
        return cached
    import profiles
    counts = profiles.club_counts(base)
    matched, unmatched = {}, []
    if counts:
        directory = {}
        try:
            categories, types = src.club_filters()
            for params in [{'category': c} for c in categories] + [{'group_type': t} for t in types]:
                url, groups = src.clubs(**params)
                for gid, name, _ in groups:
                    for alias in club_aliases(name):
                        directory.setdefault(normalize(alias), ('club:' + gid, name, url))
        except (OSError, ValueError, KeyError, AttributeError):
            pass
        for club, players in counts.items():
            found = next((directory[normalize(a)] for a in [club] + club_aliases(club) if normalize(a) in directory), None)
            if found:
                key, name, url = found
                matched[key] = (name, url, matched.get(key, (None, None, 0))[2] + players)
            else:
                unmatched.append((club, players))
    result = (matched, unmatched)
    if base is None:
        try:
            src._player_clubs = result
        except AttributeError:
            pass
    return result


# ---- questions about players (only those who opted in to being an answer) ------------------
PEOPLE_QUESTION_MIN = 8      # opted-in players needed for one question (a new edition each time this doubles)
PEOPLE_SCORING = ('Answers are MIT Krillion players who chose to be answers. Until enough people have played it, '
                  'rarity is a guess; then it follows how often players name each person.')


def _person_aliases(name):
    words = name.split()
    out = [name]
    if len(words) >= 3:
        out.append(f'{words[0]} {words[-1]}')
    return list(dict.fromkeys(out))


def player_people_specs(src, day, base=None):
    """"Name a member of the Logarhythms", "Name someone who lives in Baker House", "Name someone in Course 6",
    "Name someone in the Class of 2027": from players who ticked "I'm happy to be an answer" on their profile.
    Players who did not tick it are never named. Nobody outside the game can confirm these answers, so the
    answer judge does not judge them (see judge.judges)."""
    import profiles
    pool = profiles.answer_pool(base)
    if not pool:
        return []
    matched, _ = player_clubs(src, base)
    canonical = {normalize(a): name for name, _url, _n in matched.values() for a in club_aliases(name)}
    groups = collections.defaultdict(dict)        # (kind, label) -> person key -> person
    for person in pool:
        for club in person['clubs']:
            label = canonical.get(normalize(club), club)
            groups[('club', label)][person['key']] = person
        if person['dorm']:
            groups[('dorm', person['dorm'])][person['key']] = person
        course = re.match(r'\s*(?:course\s*)?([0-9]{1,2}[A-Z]?|[A-Z]{2,4})\b', person['course'], flags=re.I)
        if course:
            groups[('course', course.group(1).upper())][person['key']] = person
        if person['year'] and person['role'] in ('undergrad', 'alum'):
            groups[('year', str(person['year']))][person['key']] = person
    prompts = {'club': 'Name a member of {}.', 'dorm': 'Name someone who lives in {}.',
               'course': 'Name someone in Course {}.', 'year': 'Name someone in the MIT Class of {}.'}
    specs = []
    for (kind, label), people in sorted(groups.items()):
        if len(people) < PEOPLE_QUESTION_MIN:
            continue
        people = sorted(people.values(), key=lambda p: p['key'])[:MAX_ANSWERS]
        edition = int(math.log2(len(people) / PEOPLE_QUESTION_MIN)) + 1
        entries = [Entry(key='player:' + p['key'], aliases=_person_aliases(p['name']), url='privacy.html', signal=0,
                         detail='An MIT Krillion player who chose to be an answer') for p in people]
        specs.append(Spec(id=f'players:people:{kind}:{normalize(label).replace(" ", "-")}:{edition}', family='people',
                          category='MIT PEOPLE', prompt=prompts[kind].format(label),
                          source_title='MIT Krillion players who chose to be answers', source_url='privacy.html',
                          entries=entries, method='signal', scoring=PEOPLE_SCORING,
                          coverage='Only players who ticked “I’m happy to be an answer” are listed; anyone else is not counted.',
                          depth='deep', group='players'))
    return specs


def player_club_specs(src, day, base=None):
    """"Name an MIT club or student group.", answered from the clubs players list. A club outside MIT
    Engage's directory counts only if MIT student writing mentions it too (so a joke entry cannot get in)."""
    matched, unmatched = player_clubs(src, base)
    corpus = src.corpus() if hasattr(src, 'corpus') else None
    engage = getattr(src, 'ENGAGE', 'https://engage.mit.edu/club_signup')
    entries = [Entry(key=key, aliases=club_aliases(name) or [name], url=url, signal=players, members=players)
               for key, (name, url, players) in matched.items()]
    for name, players in unmatched:
        if corpus and len(corpus.posts(name)) >= 2:
            entries.append(Entry(key='pclub:' + normalize(name).replace(' ', '-'), aliases=club_aliases(name) or [name],
                                 url=engage + '?view=all', signal=players, members=players))
    if len(entries) < PLAYER_CLUB_QUESTION_MIN:
        return []
    entries.sort(key=lambda e: (-e.members, e.key))
    entries = entries[:MAX_ANSWERS]
    edition = int(math.log2(len(entries) / PLAYER_CLUB_QUESTION_MIN)) + 1
    return [Spec(id=f'players:clubs:{edition}', family='clubs', category='CLUBS & STUDENT LIFE',
                 prompt='Name an MIT club or student group.',
                 source_title='Clubs MIT Krillion players list on their profiles (counts only)', source_url=engage + '?view=all',
                 entries=entries, method='signal', scoring=PLAYER_CLUB_SCORING,
                 coverage='Answers are clubs several verified players list. Any other real MIT club is judged when a player types it.',
                 depth='everyday', group='clubs')]


# ---- Greek life (Wikipedia's list of MIT fraternities and sororities) ----------
GREEK_SOURCE = 'https://en.wikipedia.org/wiki/List_of_Massachusetts_Institute_of_Technology_fraternities_and_sororities'
GREEK_SCORING = ('Points follow English Wikipedia pageviews of each national organization over the last 12 months: the best-known '
                 'names score least. Local groups without an article count as deeper cuts.')
GREEK_QUESTIONS = [
    ('greek:fraternities', ('Active fraternity chapters', 'Active cultural fraternity chapters'),
     'Name a frat at MIT.'),
    ('greek:sororities', ('Active sorority chapters', 'Active cultural sorority chapters'),
     'Name a sorority at MIT.'),
    ('greek:honor', ('Active honor society chapters',), 'Name an honor society with a chapter at MIT.'),
    ('greek:inactive', ('Inactive fraternity chapters', 'Inactive sorority chapters', 'Inactive historically cultural fraternity chapters',
                        'Inactive professional fraternity chapters'),
     'Name a frat or sorority that used to be at MIT.'),
]
GREEK_LETTERS = 'ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ'
GREEK_NAMES = ['alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta', 'eta', 'theta', 'iota', 'kappa', 'lambda', 'mu', 'nu', 'xi',
               'omicron', 'pi', 'rho', 'sigma', 'tau', 'upsilon', 'phi', 'chi', 'psi', 'omega']
GREEK_NICKNAME = re.compile(r'(?:[Cc]alled|known as|aka|known to its members as|also known as)\s+["“]([^"”]{2,30})["”]')


def parse_greek_line(line):
    """One list line, e.g. a bullet with Greek letters then a [[Chi Phi]] link -> (name, wiki title or None, aliases)."""
    body = re.sub(r'<ref[^>]*/>|<ref.*?</ref>', '', line, flags=re.S)
    letters = re.search(r'\{\{lang\|grc\|([^}]+)\}\}', body)
    if not letters and '[[' not in body:
        return None  # notes such as "National fraternity key societies"
    rest = body.split(' - ', 1)[1] if ' - ' in body else body.lstrip("* '")
    link = re.match(r"\s*(?:'')?\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", rest)
    if link:
        wiki = link.group(1).strip()
        name = (link.group(2) or link.group(1)).strip()
    else:
        wiki = None
        name = re.split(r',|\{\{', re.sub(r"'{2,}", '', rest), maxsplit=1)[0].strip()
    name = re.sub(r'\s*\((local|social)\)$', '', name).strip(" '")
    if not name or name.lower().startswith('national') or len(name) > 60:
        return None
    aliases = [name] + ([re.sub(r'\s*\(.*\)$', '', wiki)] if wiki else [])
    if letters:
        greek = letters.group(1).strip()
        aliases.append(greek)
        spelled = ' '.join(GREEK_NAMES[GREEK_LETTERS.index(ch)] for ch in greek) if all(ch in GREEK_LETTERS for ch in greek) else ''
        named_in_greek = all(w in GREEK_NAMES for w in normalize(name).split())
        if spelled and (not named_in_greek or spelled == normalize(name)):  # St. Anthony Hall -> "delta psi"
            aliases.append(spelled)
    for nickname in GREEK_NICKNAME.findall(body):
        aliases += [n.strip(' ,.;') for n in re.split(r'\s+or\s+', nickname)]
    aliases += re.findall(r'"(Fiji|Skullhouse|Pegis|Delts|Theta Deut)"', body)
    return name, wiki, list(dict.fromkeys(a for a in aliases if len(normalize(a)) >= 2))


def active_greek_names(sections, src):
    """Names of Greek groups active at MIT today: Wikipedia's active lists plus MIT Engage's FSILG directory."""
    names = set()
    for spec_id, headings, _ in GREEK_QUESTIONS:
        if spec_id in ('greek:fraternities', 'greek:sororities'):
            for heading in headings:
                for line in sections.get(heading, '').splitlines():
                    parsed = parse_greek_line(line) if line.startswith('*') else None
                    if parsed:
                        names |= {normalize(a) for a in parsed[2]}
    try:
        _, types = src.club_filters()
        fsilg = next((tid for tid, name in types.items() if name.upper() == 'FSILG'), None)
        if fsilg:
            names |= {normalize(name) for _, name, _ in src.clubs(group_type=fsilg)[1]}   # groups are (id, name, type)
    except (OSError, ValueError, KeyError, AttributeError):
        pass
    return names


_ACTIVE_GREEK = {}


def active_greek(entry, sections, src):
    """True if a group listed as former is active today under any of its names (Engage names may add
    "MIT" or a chapter name, so a full alias inside an active name counts)."""
    key = id(sections)
    if key not in _ACTIVE_GREEK:
        _ACTIVE_GREEK.clear()
        _ACTIVE_GREEK[key] = active_greek_names(sections, src)
    active = _ACTIVE_GREEK[key]
    aliases = {normalize(a) for a in entry.aliases if len(normalize(a)) >= 4}
    return any(a in active or any(f' {a} ' in f' {n} ' for n in active) for a in aliases)


OFFICIAL_GREEK = [  # (spec id, directory sections, prompt)
    ('greek:fraternities', ('Fraternities',), 'Name a frat at MIT.'),
    ('greek:sororities', ('Sororities',), 'Name a sorority at MIT.'),
    ('greek:dormant', ('Dormant/Closed Organizations',), 'Name an MIT frat or sorority that has closed or gone dormant.'),
]


def official_greek_aliases(name, wiki_aliases):
    """Spellings for a directory name: "Phi Gamma Delta (Fiji)" -> Phi Gamma Delta, Fiji; "Alpha Kappa Alpha Sorority, Inc"
    -> Alpha Kappa Alpha; three Greek words -> their initials (SAE, DKE); plus Wikipedia's spellings of the same group."""
    base = re.sub(r'\s*\([^)]*\)', '', name)
    base = re.sub(r'(?i),?\s*inc\.?$', '', base).strip()
    short = re.sub(r'(?i)\s+(sorority|fraternity|society|social fellowship)$', '', base).strip()
    aliases = [name, base, short] + re.findall(r'\(([^)]+)\)', name)
    words = normalize(short).split()
    if len(words) == 3 and all(w in GREEK_NAMES for w in words):
        aliases.append(''.join(w[0] for w in words).upper())
    aliases += wiki_aliases.get(normalize(short), [])
    return list(dict.fromkeys(a for a in aliases if a))


def greek_specs(src, day):
    sections = src.greek_sections()
    specs = []
    try:
        directory = src.fsilg_directory()
    except (OSError, ValueError, AttributeError):
        directory = {}
    if directory.get('Fraternities'):
        # MIT's own directory says what is active and what is dormant today; Wikipedia only adds spellings.
        wiki_aliases = {}
        for _, headings, _ in GREEK_QUESTIONS:
            for heading in headings:
                for line in sections.get(heading, '').splitlines():
                    parsed = parse_greek_line(line) if line.startswith('*') else None
                    if parsed:
                        for a in parsed[2]:
                            wiki_aliases.setdefault(normalize(parsed[0]), []).append(a)
        for spec_id, names, prompt in OFFICIAL_GREEK:
            entries = [Entry(key='greek:' + normalize(re.sub(r'\s*\([^)]*\)', '', n)), aliases=official_greek_aliases(n, wiki_aliases),
                             url=src.FSILG, detail=label) for section in names for n, label in directory.get(section, [])]
            if len(entries) >= 7:
                specs.append(Spec(id=spec_id, family='clubs', category='GREEK LIFE', prompt=prompt,
                                  source_title='MIT Division of Student Life: FSILG directory', source_url=src.FSILG,
                                  entries=entries, method='pageviews', scoring=GREEK_SCORING,
                                  coverage='Answers follow MIT Student Life’s current FSILG directory.',
                                  depth='everyday' if spec_id != 'greek:dormant' else 'deep', group='greek'))
        questions = [q for q in GREEK_QUESTIONS if q[0] == 'greek:honor']   # honor societies still come from Wikipedia
    else:
        questions = GREEK_QUESTIONS
    for spec_id, headings, prompt in questions:
        entries = []
        for heading in headings:
            for line in sections.get(heading, '').splitlines():
                parsed = parse_greek_line(line) if line.startswith('*') else None
                if parsed:
                    name, wiki, aliases = parsed
                    entries.append(Entry(key='greek:' + normalize(name), aliases=aliases,
                                         url=wiki_url(wiki) if wiki else GREEK_SOURCE, wiki=wiki))
        if spec_id == 'greek:inactive':
            entries = [e for e in entries if not active_greek(e, sections, src)]
        if len(entries) >= 7:
            everyday = spec_id in ('greek:fraternities', 'greek:sororities')
            specs.append(Spec(id=spec_id, family='clubs', category='GREEK LIFE', prompt=prompt,
                              source_title='Wikipedia: MIT fraternities and sororities', source_url=GREEK_SOURCE,
                              entries=entries, method='pageviews', scoring=GREEK_SCORING,
                              coverage='Answers follow Wikipedia’s list of MIT chapters, which may lag recent changes.',
                              depth='everyday' if everyday else 'deep', group='greek'))
    return specs


# ---- campus lore (Wikipedia student life + curated bank) --------------------
LORE_SCORING = 'Points follow English Wikipedia pageviews over the last 12 months: the most viewed answers score least.'
MIT_TITLE = re.compile(r'\bMIT\b|Massachusetts Institute of Technology')
BANK_FAMILY = {'WEST CAMPUS': 'lore', 'CENTRAL CAMPUS': 'lore', 'TECHX AND SIPB': 'clubs',
               'MIT RESEARCH': 'academics', 'MIT INSTITUTES': 'academics'}  # dorms, majors etc. moved to campus_bank


# Wikipedia categories turned into questions: (category, family, spec id, prompt).
WIKI_CATEGORIES = [
    ('Massachusetts Institute of Technology buildings and structures', 'lore', 'wiki:buildings',
     'Name an MIT building or landmark.'),
    ('Massachusetts Institute of Technology mass media', 'lore', 'wiki:media',
     'Name an MIT publication or media outlet.'),
    ('Massachusetts Institute of Technology software', 'academics', 'wiki:software',
     'Name software that came out of MIT.'),
    ('Massachusetts Institute of Technology schools, colleges, and departments', 'academics', 'wiki:departments',
     'Name an MIT school or department.'),
    ('Massachusetts Institute of Technology research institutes', 'academics', 'wiki:institutes',
     'Name an MIT research lab or institute.'),
    ('MIT Media Lab', 'academics', 'wiki:media-lab', 'Name a Media Lab project or spin-off.'),
    ('Lemelson–MIT Prize', 'people', 'wiki:lemelson', 'Name a winner of the Lemelson–MIT Prize for inventors.'),
]


def _wiki_spec(spec_id, family, prompt, titles, source_url, exclude=()):
    titles = [t for t in dict.fromkeys(titles) if not t.startswith('List of') and t not in exclude]
    entries = [Entry(key='wiki:' + t, aliases=title_aliases(t), url=wiki_url(t), wiki=t) for t in titles]
    if len(entries) < 7:
        return None
    return Spec(id=spec_id, family=family, category=FAMILY_NAMES[family], prompt=prompt, source_title='Wikipedia',
                source_url=source_url, entries=entries, method='pageviews', scoring=LORE_SCORING,
                coverage='Answers are limited to topics with their own English Wikipedia article in this category.')


def lore_specs(src, day):
    specs = []
    for category, family, spec_id, prompt in WIKI_CATEGORIES:
        try:
            titles = src.category_pages(category)
        except (OSError, ValueError, KeyError):
            continue
        spec = _wiki_spec(spec_id, family, prompt, titles, wiki_url('Category:' + category), exclude=(category,))
        if spec:
            specs.append(spec)
    try:
        links = [t for t in src.article_links('Traditions and student activities at MIT') if MIT_TITLE.search(t)]
        spec = _wiki_spec('wiki:traditions', 'lore', 'Name an MIT tradition, group, or institution.', links,
                          'https://en.wikipedia.org/wiki/Traditions_and_student_activities_at_MIT')
        if spec:
            specs.append(spec)
    except (OSError, ValueError, KeyError):
        pass
    return specs


def bank_specs(src=None, day=None):
    specs = []
    for category, prompt, url, rows in mit_bank.DATA:
        family = BANK_FAMILY.get(category)
        if not family:
            continue  # hack and Nobel lists are now generated from the Hack Gallery and Wikidata
        entries = [Entry(key='bank:' + normalize(row.split('|')[0]), aliases=row.split('|'), url=url) for row in rows]
        specs.append(Spec(id='bank:' + category, family=family, category=category, prompt=prompt, source_title='Source for ' + category,
                          source_url=url, entries=entries, method='order',
                          scoring='Editorial familiarity estimate (most familiar first) until enough players have answered.',
                          coverage='The list is a reviewed starting set and may not contain every valid answer.'))
    return specs


PLACE_WORDS = ('house', 'hall', 'library', 'center', 'lounge', 'lobby', 'room', 'court', 'cafe', 'café', 'building', 'lab')
STUDY_CONTEXT = (r'\b(?:study|studying|studied|pset|psets|psetting|homework|cram|cramming|problem sets?)\b'
                 r'(?: [a-z0-9]+){0,6}? (?:in|at) (?:the )?')
FUNCTION_WORDS = {'the', 'our', 'my', 'a', 'an', 'their', 'his', 'her', 'this', 'that', 'and', 'or', 'of', 'to', 'for', 'with',
                  'in', 'on', 'at', 'is', 'was', 'be', 'not', 'from', 'by', 'its', 'your', 'every', 'each', 'any', 'no'}
PLACE_FILLER = {'same', 'other', 'different', 'new', 'old', 'big', 'small', 'little', 'main', 'quiet', 'empty', 'whole', 'entire',
                'next', 'last', 'first', 'second', 'third', 'local', 'nearby', 'random', 'favorite', 'favourite', 'own', 'common',
                'dining', 'lecture', 'class', 'classroom', 'research', 'computer', 'biology', 'chemistry', 'physics', 'study'}
CAMPUS_SCORING = ('Points follow how many MIT student blog posts mention each answer: the most talked-about answers '
                  'score least. Player answers take over once enough people have played.')


def place_aliases(name, acronym=False):
    """'Burton Conner House' -> ['Burton Conner House', 'Burton Conner', 'BC']; 'Dunkin’ Donuts' -> [..., 'Dunkin’']."""
    out = [name]
    base = re.sub(r'\s*\((?:MBTA)\)$', '', re.sub(r'^(?:MIT|The)\s+', '', name)).strip()
    base = re.sub(r'\s+(?:House|Hall|Library|Café|Cafe|Pub|Marketplace|station|Donuts|Market)$', '', base, flags=re.I).strip()
    if base != name and (len(normalize(base)) >= 4 or ' ' in base):
        out.append(base)
    words = [w for w in re.split(r'[\s\-]+', base) if w]
    if acronym and len(words) >= 2 and all(w[:1].isupper() for w in words) and not any(w.isdigit() for w in words):
        out.append(''.join(w[0] for w in words))  # Burton Conner -> BC, East Campus -> EC
    return list(dict.fromkeys(out))


def _campus_spec(spec_id, family, category, prompt, source_title, source_url, entries, **extra):
    return Spec(id=spec_id, family=family, category=category, prompt=prompt, source_title=source_title, source_url=source_url,
                entries=entries, method='signal', scoring=CAMPUS_SCORING,
                coverage=extra.pop('coverage', f'Answers come from {source_title}.'), group=spec_id, **extra)


def campus_specs(src, day):
    """Everyday campus questions, each answer set taken from an MIT source."""
    specs = []
    try:
        rows = src.residences()
        specs.append(_campus_spec('campus:dorms', 'lore', 'CAMPUS LIFE', 'Name an MIT dorm.', 'MIT Housing: residences',
                                  'https://housing.mit.edu/residences',
                                  [Entry(key='place:' + normalize(n), aliases=place_aliases(n, acronym=True), url=u) for n, u in rows]))
    except (OSError, ValueError):
        pass
    try:
        url, names = src.dining_locations()
        names = [n for n in names if not re.match(r'(?i)(vending|contact|auxiliary|emergency|follow)', n)]
        specs.append(_campus_spec('campus:food', 'lore', 'CAMPUS LIFE', 'Name a place to eat on MIT’s campus.',
                                  'MIT Student Life: dining locations', url,
                                  [Entry(key='dining:' + normalize(n), aliases=place_aliases(n), url=url) for n in names]))
    except (OSError, ValueError):
        pass
    try:
        specs += gir_specs(src)
    except (OSError, ValueError, KeyError):
        pass
    try:
        specs += study_spot_specs(src)
    except (OSError, ValueError, KeyError):
        pass
    try:
        titles = src.category_pages('Red Line (MBTA) stations')
        specs.append(_campus_spec('campus:red-line', 'lore', 'CAMPUS LIFE', 'Name a stop on the Red Line.', 'Wikipedia: Red Line stations',
                                  wiki_url('Category:Red Line (MBTA) stations'),
                                  [Entry(key='wiki:' + t, aliases=place_aliases(t)[1:] + [t] if len(place_aliases(t)) > 1 else [t],
                                         url=wiki_url(t), wiki=t, count_aliases=(re.sub(r'\s*\(MBTA\)$', '', t),),
                                         context_aliases=(place_aliases(t)[-1] if len(place_aliases(t)) > 1 else t,),
                                         context=('red line', 'the t', 'mbta', 'subway', 'red line stop'))
                                   for t in titles
                                   if not t.startswith(('List of', 'Red Line'))]))
    except (OSError, ValueError, KeyError):
        pass
    return specs


def gir_specs(src):
    url, science, other = src.gir_requirements()
    titles = {}
    for course in ('3', '5', '7', '8', '18'):
        for row in src.catalog_subjects(course):
            titles.setdefault(row['code'], row['title'])
    entries = []
    for requirement, codes in science.items():
        aliases = [requirement, requirement + ' GIR']
        for code in codes:
            aliases += [code] + ([f'{code} {titles[code]}'] if code in titles else [])
        entries.append(Entry(key='gir:' + normalize(requirement), aliases=list(dict.fromkeys(aliases)), url=url,
                             detail='Satisfied by ' + ', '.join(codes)))
    for label in other:
        short = re.findall(r'\(([^)]+)\)', label)
        long = re.sub(r'\s*\([^)]*\)', '', label).strip()
        aliases = short + [long, re.sub(r'(?i)\s*requirement$', '', long)]
        entries.append(Entry(key='gir:' + normalize(label), aliases=list(dict.fromkeys(a for a in aliases if a)), url=url))
    return [_campus_spec('campus:gir', 'academics', 'ACADEMICS', 'Name a GIR.', 'MIT catalog: General Institute Requirements', url,
                         entries, coverage='Every subject or requirement the catalog lists as part of the GIRs.')]


GLOSSARY_FIT = Path(__file__).resolve().parent / 'data' / 'proposals' / 'glossary-fit.json'
LINGO_CONTEXT = ('slang', 'jargon', 'lingo', 'mitspeak', 'mit speak', 'vocabulary', 'glossary')
NEVER_ANSWERS = re.compile(r'fuck|shit|bate\b|boner|wank|\banal\b|cunt|bitch|toilet', re.I)  # a backstop to the fit check


def glossary_aliases(term):
    """Spellings to accept for a glossary term: quotes and trailing dashes dropped, "Engineer(s)" ->
    Engineer, Engineers; "Bubble [Effect]" -> Bubble Effect, Bubble. Blanks ("Quantum ___") give none."""
    term = re.sub(r'[“”"‘’]', '', term).strip().rstrip('-').strip()
    if '__' in term or len(normalize(term)) < 2:
        return []
    out = [re.sub(r'\s*\[([^\]]*)\]', r' \1', term).strip(), re.sub(r'\s*\[[^\]]*\]', '', term).strip()]
    if '(s)' in term:
        out = [term.replace('(s)', ''), term.replace('(s)', 's')]
    return list(dict.fromkeys(' '.join(a.split()) for a in out if a))


def countable_in_context(aliases):
    """Aliases to count in context. An acronym that spells an ordinary word (DUE, CAP, MEET) can't be told
    apart in lowercased text, so it is not counted."""
    return tuple(a for a in aliases if not (a.isupper() and normalize(a) in corpus_module.common_words()))


def slang_specs(src, day=None):
    """Name a piece of MIT slang: terms from the student-written H2GAMIT glossary. The glossary also
    lists generic and crude words, so a term counts only after the one-time LLM fit check
    (python3 propose_questions.py --glossary) kept it; without that check there is no question.
    Rarity: how often each term turns up in student posts and Tech articles about MIT lingo."""
    if not GLOSSARY_FIT.exists():
        return []
    fit = json.loads(GLOSSARY_FIT.read_text(encoding='utf-8'))
    url, rows = src.glossary()
    entries, seen = [], set()
    for term, definition in rows:
        aliases = glossary_aliases(term)
        key = normalize(aliases[0]) if aliases else ''
        if not aliases or fit.get(term) is not True or key in seen or NEVER_ANSWERS.search(term + ' ' + definition[:60]):
            continue
        seen.add(key)
        short = definition if len(definition) <= 140 else definition[:137].rsplit(' ', 1)[0] + '…'
        countable = countable_in_context(aliases)
        entries.append(Entry(key='slang:' + key, aliases=aliases, url=url, detail=short,
                             context_aliases=countable, context=LINGO_CONTEXT, context_only=True, context_note='about MIT lingo'))
    return [_campus_spec('h2gamit:slang', 'lore', 'MIT SLANG', 'Name a piece of MIT slang or jargon.',
                         'How to Get Around MIT (H2GAMIT) glossary', url, entries,
                         coverage='Terms from the student-written H2GAMIT glossary that MIT students would recognize as MIT slang, '
                                  'nicknames or jargon. Points follow how often students use each term when they write about MIT lingo.')]


def geography_specs(src, day=None):
    """Campus and Boston geography, each from its own source: public art, graduate residences, the
    bridges over the Charles past MIT, and where MISTI sends students. A failing source only drops
    its own question."""
    specs = []
    for build in (public_art_spec, grad_residence_spec, charles_bridge_spec, misti_spec):
        try:
            spec = build(src)
        except (OSError, ValueError, KeyError, IndexError, AttributeError):
            continue
        if spec and len(spec.entries) >= 7:
            specs.append(spec)
    return specs


ART_CONTEXT = ('sculpture', 'sculptures', 'public art', 'artwork', 'artworks', 'mural', 'list visual arts', 'list center', 'installation')


def public_art_spec(src):
    works = src.public_art()
    by_artist = collections.Counter(artist for _, artist, _, _ in works)
    entries = []
    for url, artist, title, year in works:
        if src.public_art_collection(url).lower() == 'architecture':
            continue   # buildings (Kresge, Baker House) are in the collection, but nobody calls a dorm a public artwork
        aliases = [title] + re.findall(r'\[([^\]]+)\]', title)               # La Grande Voile [The Big Sail]
        aliases.append(re.sub(r'\s*\[[^\]]*\]|\s*\([^)]*\)', '', title).strip())
        aliases += [re.sub(r'(?i)^the\s+', '', a) for a in list(aliases)]     # "The Big Sail" -> "Big Sail"
        if by_artist[artist] == 1:
            aliases += [artist, f'the {artist.split()[-1]}']                     # "the Calder", when the artist has one work here
        aliases = list(dict.fromkeys(a for a in aliases if len(normalize(a)) >= 3))
        # Titles are often everyday words ("Here-There", "Magic Number"): count them only where students write about
        # art. The artist's full name is distinctive, so it counts everywhere.
        titles = tuple(a for a in aliases if a != artist and not a.startswith('the '))
        entries.append(Entry(key='art:' + url.rsplit('/', 1)[-1], aliases=aliases, url=url, detail=f'{artist}, {year}',
                             count_aliases=(artist,),
                             context_aliases=titles, context=ART_CONTEXT))
    return _campus_spec('campus:public-art', 'lore', 'CAMPUS', 'Name a sculpture or public artwork on MIT’s campus.',
                        'MIT List Visual Arts Center: Public Art Collection', src.PUBLIC_ART, entries,
                        coverage='Works in MIT’s public art collection, without its buildings; the artist’s name counts when they '
                                 'have one work there.')


def grad_residence_spec(src):
    entries = [Entry(key='gradres:' + normalize(name), aliases=place_aliases(name), url=url)
               for name, url in src.graduate_residences()]
    return _campus_spec('campus:grad-residences', 'lore', 'CAMPUS', 'Name an MIT graduate residence.',
                        'MIT Graduate Housing', src.GRAD_HOUSING, entries,
                        coverage='Graduate residences listed by MIT Graduate Housing.')


def charles_bridge_spec(src):
    entries = []
    for name, title in src.charles_crossings():
        if re.search(r'(?i)tunnel|\bdam\b', name) and not re.search(r'(?i)bridge', name):
            continue   # a road under the river, or a dam, is not a bridge
        aliases = [re.sub(r'\s*\([^)]*\)', '', name).strip(), name]
        aliases += [m for m in re.findall(r'\((?:formerly\s+)?([^)]+)\)', name) if 'bridge' in m.lower()]
        if title:
            aliases += [title] + [r for r in src.wiki_redirects(title) if re.search(r'(?i)bridge|viaduct', r)]
        url = wiki_url(title) if title else 'https://en.wikipedia.org/wiki/List_of_crossings_of_the_Charles_River'
        entries.append(Entry(key='bridge:' + normalize(aliases[0]), aliases=list(dict.fromkeys(a for a in aliases if a)), url=url,
                             wiki=title))
    return _campus_spec('campus:charles-bridges', 'lore', 'BOSTON', 'Name a bridge over the Charles between Boston and Cambridge.',
                        'Wikipedia: List of crossings of the Charles River',
                        'https://en.wikipedia.org/wiki/List_of_crossings_of_the_Charles_River', entries,
                        coverage='Crossings of the Charles River Basin, from the harbor up to the Watertown Dam, as Wikipedia lists them.')


MISTI_CONTEXT = ('misti',)


def misti_spec(src):
    entries = []
    for name, url in src.misti_locations():
        parts = [p.strip() for p in re.split(r'\s*&\s*|\s+and\s+', re.sub(r'\s*\([^)]*\)', '', name)) if p.strip()]
        extra = re.findall(r'\(([^)]+)\)', name)                               # Jerusalem (MEET)
        for part in parts:
            aliases = list(dict.fromkeys([part] + extra))
            entries.append(Entry(key='misti:' + normalize(part), aliases=aliases, url=url,
                                 context_aliases=countable_in_context(aliases), context=MISTI_CONTEXT, context_only=True,
                                 context_note='about MISTI'))
    return _campus_spec('campus:misti', 'lore', 'MIT ABROAD', 'Name a country or region where MISTI sends MIT students.',
                        'MIT International Science and Technology Initiatives (MISTI)', src.MISTI, entries,
                        coverage='MISTI’s country and regional programs. Points follow how often students write about each one with MISTI.')


def study_spot_specs(src):
    """Any MIT library, lounge, campus building or dorm counts as a study spot. Rarity: how often
    students write about the place, with a bonus for posts that mention studying there."""
    corpus = src.corpus()
    if not corpus:
        return []
    candidates = {}
    _, libraries = src.library_locations()
    for name in libraries:
        candidates[normalize(name)] = (name, 'https://libraries.mit.edu/locations/', [])
    for name, url in src.residences():
        candidates.setdefault(normalize(name), (name, url, []))
    for title in src.category_pages('Massachusetts Institute of Technology buildings and structures'):
        if not title.startswith('List of'):
            name = re.sub(r'\s*\(.*\)$', '', title)
            candidates.setdefault(normalize(name), (name, wiki_url(title), []))
    # Lounges and rooms students name that no list has (the Banana Lounge, reading rooms, ...).
    for phrase in corpus.mine_after(r'\b', ('lounge', 'reading room', 'student center'), min_posts=5, max_words=2):
        if phrase.split()[0] in PLACE_FILLER or phrase.split()[0] in FUNCTION_WORDS:
            continue
        core = re.sub(r'^mits? ', '', phrase)
        owner = next((k for k in candidates if k.endswith(' ' + core) or k == core), None)
        if owner:
            candidates[owner][2].append(phrase)
        else:
            name = ' '.join(w.upper() if w == 'mit' else w.capitalize() for w in phrase.split())
            candidates[phrase] = (name, 'https://mitadmissions.org/blogs/', [])
    entries = []
    for key, (name, url, extra) in candidates.items():
        aliases = list(dict.fromkeys(place_aliases(name) + extra))
        studied = corpus.in_context(STUDY_CONTEXT, aliases)
        entries.append(Entry(key='place:' + key, aliases=aliases, url=url, signal=studied,
                             detail=f'{studied} post{"s" if studied != 1 else ""} mention studying there' if studied else ''))
    return [_campus_spec('campus:study-spots', 'lore', 'CAMPUS LIFE', 'Name a study spot at MIT.', 'MIT places students write about',
                         'https://libraries.mit.edu/locations/', entries,
                         coverage='Any MIT library, lounge, campus building or dorm counts; rarity comes from MIT student blog posts.')]


# ---- this week at MIT (MIT News RSS) -----------------------------------------
NEWS_SKIP = re.compile(r'^(Research|Faculty|Students|Staff|Profile|Community|Special events and guest speakers|Awards, honors and fellowships|'
                       r'Alumni/ae|Undergraduate|Graduate, postdoctoral|Classes and programs|Campus services|Announcements|'
                       r'President Sally Kornbluth|Funding|Grants)$|National|Foundation|Agency|DARPA|\((?:NSF|NIH|DOE|NASA|DoD)\)', re.I)
NEWS_UNIT = re.compile(r'School|Department|Laboratory|\bLab\b|Institute|Center|Centre|College|Program\b|Initiative|Office|'
                       r'Sloan|Media Lab|Broad|Whitehead|Koch|McGovern|Picower|\([A-Z]{2,}[a-z]?\)', re.I)


def news_specs(src, day):
    end = day - dt.timedelta(days=1)
    start = day - dt.timedelta(days=14)
    items = [i for i in src.news() if start.isoformat() <= i['date'] <= end.isoformat()]
    counts, latest = collections.Counter(), {}
    for item in sorted(items, key=lambda i: i['date']):
        for tag in item['tags']:
            if not NEWS_SKIP.search(tag):
                counts[tag] += 1
                latest[tag] = item['link']
    year, week, _ = day.isocalendar()
    span = f'{start:%b} {start.day}–{end:%b} {end.day}' if start.month != end.month else f'{start:%b} {start.day}–{end.day}'
    specs = []
    for kind, test, prompt in (
            ('topics', lambda t: not NEWS_UNIT.search(t), f'Name a research topic MIT News covered between {span}.'),
            ('units', lambda t: NEWS_UNIT.search(t), f'Name an MIT school, department, lab, or center featured in MIT News between {span}.')):
        tags = [t for t in counts if test(t)]
        tags.sort(key=lambda t: (-counts[t], t))
        entries = [Entry(key='news:' + normalize(t), aliases=title_aliases(t), url=latest[t], signal=counts[t],
                         detail=f'Tagged on {counts[t]} MIT News {"story" if counts[t] == 1 else "stories"}')
                   for t in tags[:MAX_ANSWERS]]
        if len(entries) >= 7:
            specs.append(Spec(id=f'news:{kind}:{year}-W{week:02d}', family='news', category='THIS WEEK AT MIT', prompt=prompt,
                              source_title='MIT News', source_url='https://news.mit.edu/', entries=entries, method='signal',
                              scoring='Points follow how many recent MIT News stories carried each tag: the most frequent tags score least.',
                              coverage='Answers are the topic tags MIT News applied to stories in this window.', exempt_overlap=True))
    return specs


# ---- academics (MIT catalog) ---------------------------------------------------
CATALOG_COURSES = ('1', '2', '4', '6', '7', '8', '10', '11', '12', '14', '15', '16', '17', '18', '22', '24')
CATALOG_SKIP = ('special', 'independent', 'non-classroom', 'thesis', 'career', 'graduate', 'advanced', 'research',
                'tutorial', 'executive', 'practice', 'fieldwork', 'internship')


def catalog_specs(src, day):
    sections = {}
    for course in CATALOG_COURSES:
        try:
            sections[course] = src.catalog(course)
        except (OSError, ValueError):
            continue
    heading_courses = collections.Counter(h for s in sections.values() for h in s)
    specs = []
    for course, by_heading in sections.items():
        for heading, rows in by_heading.items():
            rows = [r for r in dict.fromkeys(rows) if not re.match(r'(?i)(special (subject|studies|topics)|independent study|selected topics)', r[1])
                    and not re.search(r'\.(?:S|UR|TH|TA)', r[0]) and not SUBJECT_SKIP.match(r[1])]
            low = heading.lower()
            if any(w in low for w in CATALOG_SKIP) or heading_courses[heading] > 1 and 'undergraduate' not in low:
                continue
            if not 8 <= len(rows) <= 60:
                continue
            url = f'https://catalog.mit.edu/subjects/{course.lower()}/'
            rows.sort(key=lambda r: [int(x) if x.isdigit() else x for x in re.split(r'(\d+)', r[0])])
            entries = merge_same_title([Entry(key=f'subject:{code}', aliases=[f'{code} {title}', code, title], url=url,
                                              detail='Catalog order: lower numbers are usually the more commonly taken subjects')
                                        for code, title in rows])
            specs.append(Spec(id=f'catalog:{course}:{heading}', family='academics', category=f'COURSE {course}',
                              prompt=f'Name a Course {course} class in “{heading}”.',
                              source_title=f'MIT Course {course} catalog', source_url=url, entries=entries, method='order',
                              group='course', scoring='Catalog order estimate: lower-numbered subjects are usually more widely taken, so they score least.',
                              coverage='The answer set follows this catalog section and may change in future catalog editions.'))
    return specs


COURSE_NAMES = {'1': 'CEE', '2': 'MechE', '3': 'DMSE', '4': 'Architecture', '5': 'Chemistry', '6': 'EECS', '7': 'Biology',
                '8': 'Physics', '9': 'BCS', '10': 'ChemE', '11': 'DUSP', '12': 'EAPS', '14': 'Economics', '15': 'Sloan',
                '16': 'AeroAstro', '17': 'Political Science', '18': 'Math', '20': 'Biological Engineering',
                '21M': 'Music and Theater Arts', '21W': 'Writing', '22': 'Nuclear Science and Engineering',
                '24': 'Linguistics and Philosophy'}
# Course 6 renumbered its subjects in 2022; students still say the old numbers.
OLD_NUMBERS = {'6.100A': ['6.0001'], '6.100B': ['6.0002'], '6.1010': ['6.009'], '6.1020': ['6.031'],
               '6.1210': ['6.006'], '6.1200': ['6.042', '6.1200J'], '6.1220': ['6.046'], '6.1910': ['6.004'],
               '6.1800': ['6.033'], '6.3900': ['6.036'], '6.4100': ['6.034'], '6.1060': ['6.172'], '6.2000': ['6.002'],
               '6.3000': ['6.003'], '6.3700': ['6.041'], '6.1100': ['6.035'], '6.5840': ['6.824'], '6.1810': ['6.828', '6.S081'],
               '6.4400': ['6.837'], '6.7900': ['6.867'], '6.1400': ['6.045'], '6.5400': ['6.840']}
SUBJECT_SKIP = re.compile(r'(?i)^(special (subject|studies|topics)|independent (study|research)|selected topics|thesis|'
                          r'undergraduate (research|thesis|advanced project)|graduate thesis|research|practicum|internship|'
                          r'teaching|seminar in|reading|.*\bthesis\b|.*\bindependent\b|.*\bpre-thesis\b)')
INSTRUCTOR_PREFIX = re.compile(r'^(?:fall|spring|iap|summer|consult|information|contact|instructor)s?\s*:?\s*', re.I)
INSTRUCTOR_NAME = re.compile(r"^((?:[A-Z][a-z]?\.\s*(?:-\s*)?)+)\s*([A-Z][\w'’\-]+(?:\s+(?:[A-Z][\w'’\-]+|de|van|del|von|da|di|la|le|der))*)$")


def parse_instructors(text):
    """'Fall: A. Bell; Spring: J. V. Guttag, Staff' -> [('A.', 'Bell'), ('J. V.', 'Guttag')]."""
    names = []
    for part in re.split(r'[;,]|\s+and\s+', text or ''):
        part = INSTRUCTOR_PREFIX.sub('', part.strip()).strip()
        part = INSTRUCTOR_PREFIX.sub('', part).strip()
        match = INSTRUCTOR_NAME.match(part)
        if match:
            initials = ' '.join(re.findall(r'[A-Z][a-z]?\.', match.group(1)))
            names.append((initials, match.group(2)))
    return names


def instructor_aliases(initials, surname):
    first = initials.split()[0]
    return list(dict.fromkeys([f'{initials} {surname}', f'{first} {surname}', surname,
                               f'Professor {surname}', f'Prof. {surname}']))


def merge_same_title(classes):
    """Subjects that share a title (2.14 and 2.140 meet together; one is the graduate version) are one answer:
    either number or the title names it. Entries' aliases are [number + title, number, title, old numbers...]."""
    merged, order = {}, []
    for e in classes:
        title = normalize(e.aliases[2]) if len(e.aliases) > 2 else normalize(e.aliases[0])
        if title not in merged:
            merged[title] = e
            order.append(title)
            continue
        first = merged[title]
        display = f'{first.aliases[1]} / {e.aliases[1]} {e.aliases[2]}'
        first.aliases = list(dict.fromkeys([display] + first.aliases + e.aliases))   # every number and spelling still counts
        first.signal = max(first.signal or 0, e.signal or 0) if (first.signal is not None or e.signal is not None) else None
        first.count_aliases = tuple(dict.fromkeys(tuple(first.count_aliases) + tuple(e.count_aliases)))
        first.detail = (first.detail + ' · ' if first.detail else '') + f'Same class as {e.aliases[1]}'
    return [merged[t] for t in order]


TITLE_WORDS_SKIP = {'introduction', 'intro', 'seminar', 'seminars', 'special', 'subject', 'subjects', 'topics', 'topic', 'advanced',
                    'research', 'project', 'projects', 'thesis', 'undergraduate', 'graduate', 'fundamentals', 'principles',
                    'i', 'ii', 'iii', 'iv', 'the', 'of', 'and', 'in', 'for', 'to', 'a', 'an', 'with', 'on', 'at', 'from', 'mit',
                    'course', 'independent', 'study', 'studies', 'practicum', 'internship', 'reading', 'readings', 'selected',
                    'part', 'methods', 'applications', 'analysis', 'systems', 'science', 'engineering', 'theory', 'workshop'}


def _singular(word):
    """cities -> city, tissues -> tissue, class stays class."""
    return word[:-3] + 'y' if word.endswith('ies') else word[:-1] if word.endswith('s') and not word.endswith('ss') else word


def title_word_specs(course, name, url, classes, min_answers=8, max_share=0.4):
    """"Name a Course 20 class with "Biology" in its title": one per distinctive word that at least
    min_answers class titles share (but not most of the course, where it would say nothing)."""
    by_word = collections.defaultdict(list)
    for e in classes:
        title = e.aliases[2] if len(e.aliases) > 2 else e.aliases[0]
        for word in set(re.findall(r"[A-Za-z][A-Za-z'-]+", title)):
            if word.lower() not in TITLE_WORDS_SKIP and len(word) >= 4:
                by_word[word.capitalize()].append(e)
    # One question per stem: "Environment" and "Environmental", or "City" and "Cities", would be the same question
    # twice. The question accepts every word of the stem; its id keeps the most common word, as before.
    stems = collections.defaultdict(list)
    for word in by_word:
        stems[_singular(word.lower())[:6]].append(word)
    specs = []
    for words in sorted(stems.values()):
        main = min(words, key=lambda w: (-len(by_word[w]), len(w)))
        entries = list({e.key: e for w in sorted(words) for e in by_word[w]}.values())
        shown = sorted({w for w in words if not any(o != w and w.lower().startswith(o.lower()) for o in words)}, key=len)
        said = ' or '.join(f'“{w}”' for w in shown)
        word = main
        if min_answers <= len(entries) <= max_share * len(classes):
            specs.append(Spec(id=f'course:{course}:title:{word.lower()}', family='academics', category=f'COURSE {course}',
                              prompt=f'Name a Course {course} ({name}) class with {said} in its title.',
                              source_title=f'MIT catalog: Course {course} subjects', source_url=url, entries=list(entries),
                              method='signal', group='course-title',
                              scoring='Classes that many other classes require (so most students take them) score least; '
                                      'then undergraduate before graduate. Player answers refine this over time.',
                              coverage=f'Every Course {course} subject in this year’s catalog whose title includes {said}.'))
    return specs


def course_specs(src, day):
    """Everyday catalog questions: 'Name a Course 6 professor' and 'Name a Course 6 class'.

    Commonness comes from the catalog itself: a subject that many other subjects list as a
    prerequisite is one most students take, and its instructors are the ones most students know.
    """
    subjects = {}
    for course in COURSE_NAMES:
        try:
            subjects[course] = src.catalog_subjects(course)
        except (OSError, ValueError, AttributeError):
            continue
    prereq_count = collections.Counter(p for rows in subjects.values() for s in rows for p in s['prereqs'])
    specs = []
    for course, rows in subjects.items():
        name = COURSE_NAMES[course]
        url = f'https://catalog.mit.edu/subjects/{course.lower()}/'
        rows = [r for r in rows if not SUBJECT_SKIP.match(r['title']) and '.S' not in r['code'] and '.UR' not in r['code']
                and '.TH' not in r['code']]
        weight = {r['code']: (1 + prereq_count[r['code']]) * (2 if r['level'] == 'U' else 1) for r in rows}
        # Classes: the most-required undergraduate subjects first, then catalog order.
        classes = []
        for position, r in enumerate(dict((r['code'], r) for r in rows).values()):
            score = prereq_count[r['code']] * 10 + (5 if r['level'] == 'U' else 0) - position / 1000
            used_by = prereq_count[r['code']]
            classes.append(Entry(key=f'subject:{r["code"]}', aliases=[f'{r["code"]} {r["title"]}', r['code'], r['title']]
                                 + OLD_NUMBERS.get(r['code'], []), url=url, signal=score,
                                 count_aliases=tuple([r['code']] + OLD_NUMBERS.get(r['code'], [])),
                                 detail=(f'A prerequisite for {used_by} other subject{"s" if used_by != 1 else ""}' if used_by
                                         else ('Undergraduate subject' if r['level'] == 'U' else 'Graduate subject'))))
        classes = merge_same_title(classes)
        if len(classes) >= 7:
            specs.append(Spec(id=f'course:{course}:classes', family='academics', category=f'COURSE {course}',
                              prompt=f'Name a Course {course} ({name}) class. Number or title both count.',
                              source_title=f'MIT catalog: Course {course} subjects', source_url=url, entries=classes,
                              method='signal', depth='everyday', group='course',
                              scoring='Classes that many other classes require (so most students take them) score least; '
                                      'then undergraduate before graduate. Player answers refine this over time.',
                              coverage='Every subject in this year’s catalog for the course counts, old Course 6 numbers included.'))
        specs += title_word_specs(course, name, url, classes)
        # Professors: everyone the catalog lists as teaching a Course N subject.
        course_context = tuple(c for r in rows for c in [r['code']] + OLD_NUMBERS.get(r['code'], []))
        people, display, taught = collections.defaultdict(float), {}, collections.defaultdict(list)
        for r in rows:
            for initials, surname in parse_instructors(r['instructors']):
                key = f'{initials.split()[0]} {surname}'
                people[key] += weight[r['code']]
                if len(initials) > len(display.get(key, ('', ''))[0]):
                    display[key] = (initials, surname)
                display.setdefault(key, (initials, surname))
                taught[key].append(r['code'])
        surnames = collections.Counter(normalize(surname) for _, surname in display.values())

        def distinctive(surname):  # "Demaine" can be counted; "He", "Park" or a surname two instructors share cannot
            key = normalize(surname)
            return len(key) >= 4 and surnames[key] == 1 and key not in corpus_module.common_words()
        profs = []
        for key, score in people.items():
            initials, surname = display[key]
            codes = sorted(set(taught[key]), key=lambda c: -weight[c])
            profs.append(Entry(key=f'instructor:{course}:{normalize(key)}', aliases=instructor_aliases(initials, surname),
                               url=url, signal=score, context=course_context,
                               **({'count_aliases': (f'Professor {surname}', f'Prof {surname}'), 'context_aliases': (surname,)}
                                  if distinctive(surname) else {'count_aliases': (f'{initials} {surname}',)}), detail='Teaches ' + ', '.join(codes[:3]) + (' and more' if len(codes) > 3 else '')))
        if len(profs) >= 7:
            specs.append(Spec(id=f'course:{course}:professors', family='academics', category=f'COURSE {course}',
                              prompt=f'Name someone who teaches a Course {course} ({name}) class.', source_title=f'MIT catalog: Course {course} instructors',
                              source_url=url, entries=profs, method='signal', depth='everyday', group='course',
                              scoring='Instructors of the classes most students take (big, required undergraduate classes) score least; '
                                      'player answers refine this over time.',
                              coverage='Anyone the current catalog lists as teaching a Course ' + course + ' class counts. '
                                       'First name plus surname, initials, or surname alone all work.'))
    return specs


GENERATORS = {'people': [people_specs, player_people_specs], 'clubs': [club_specs, greek_specs, player_club_specs], 'lore': [lore_specs, campus_specs, slang_specs, geography_specs],
              'hacks': [hack_specs], 'news': [news_specs], 'academics': [catalog_specs, course_specs]}


# Which questions the game uses. Since 2026-12-15 the owner wants only experience-first questions (discover.py)
# and questions about players who opted in; the data-first generators (course catalog, Wikidata people, MIT
# Engage clubs, hacks, campus lore) and the pool-based LLM proposals are switched off but kept, so this can be undone.
DATA_SOURCE_QUESTIONS = False
PLAYER_GENERATORS = (player_people_specs, player_club_specs)


def all_specs(src, day, log=print):
    """Every candidate spec, grouped by family. A failing source only removes its own family members."""
    specs = collections.defaultdict(list)
    for family, generators in GENERATORS.items():
        for generator in generators:
            if not DATA_SOURCE_QUESTIONS and generator not in PLAYER_GENERATORS:
                continue
            try:
                for spec in generator(src, day):
                    spec.entries = [e for e in spec.entries if e.aliases]
                    if len(spec.entries) >= MIN_PACK_ANSWERS:
                        specs[spec.family].append(spec)
            except Exception as exc:  # noqa: BLE001 - one broken source must not stop the day
                log(f'Source for {family} unavailable: {type(exc).__name__}: {exc}')
    try:
        add_community_answers(specs)
    except (OSError, ValueError, KeyError) as exc:
        log(f'Community answers unavailable: {exc}')
    try:
        for spec in (proposal_specs(specs) if DATA_SOURCE_QUESTIONS else []):
            specs[spec.family].append(spec)
    except (OSError, ValueError, KeyError) as exc:
        log(f'Approved proposals unavailable: {exc}')
    try:
        for spec in discovered_specs():
            specs[spec.family].append(spec)
    except (OSError, ValueError, KeyError) as exc:
        log(f'Discovered questions unavailable: {exc}')
    corpus = src.corpus() if hasattr(src, 'corpus') else None
    if corpus:
        classify_depth(specs, corpus)
    return dict(specs)


PROPOSALS_APPROVED = Path(__file__).resolve().parent / 'data' / 'proposals' / 'approved.json'
COMMUNITY_ANSWERS = Path(__file__).resolve().parent / 'data' / 'community' / 'answers.json'


def add_community_answers(specs_by_family, path=None):
    """Answers players suggested and upvoted (community.py), added to the question they were suggested
    for. That makes them part of the answer pools future LLM-proposed questions draw from."""
    path = Path(path or COMMUNITY_ANSWERS)
    if not path.exists():
        return
    added = json.loads(path.read_text(encoding='utf-8'))
    for specs in specs_by_family.values():
        for spec in specs:
            keys = {e.key for e in spec.entries}
            for row in added.get(spec.id, []):
                if row['key'] in keys:
                    continue
                hits = (row.get('evidence') or {}).get('wikipedia') or 0
                spec.entries.append(Entry(key=row['key'], aliases=list(row['aliases']),
                                          url='https://en.wikipedia.org/w/index.php?search=' + urllib.parse.quote(row['text'] + ' MIT'),
                                          signal=hits, detail=f'Added by players ({row["upvotes"]} upvotes)'))



def proposal_specs(specs_by_family, path=None):
    """Approved LLM-proposed prompts (propose_questions.py). Each answer must still exist in today's
    sourced answer sets: entries are looked up by key, never taken from the LLM."""
    path = Path(path or PROPOSALS_APPROVED)
    if not path.exists():
        return []
    by_key = {}
    for specs in specs_by_family.values():
        for spec in specs:
            for e in spec.entries:
                by_key.setdefault(e.key, (e, spec))
    out = []
    for p in json.loads(path.read_text(encoding='utf-8')):
        found = [by_key[k] for k in p['answers'] if k in by_key]
        if len(found) < 7:
            continue
        pool_method = found[0][1].method if found[0][1].method != 'order' else 'signal'
        entries = [dataclasses.replace(e, aliases=list(dict.fromkeys(e.aliases + p.get('aliases', {}).get(e.key, []))))
                   for e, _ in found]
        out.append(Spec(id=p['id'], family=p.get('family', found[0][1].family), category=found[0][1].category, prompt=p['prompt'],
                        source_title=p.get('source_title') or found[0][1].source_title,
                        source_url=p.get('source_url') or found[0][1].source_url, entries=entries, method=pool_method,
                        scoring=found[0][1].scoring,
                        coverage='Prompt proposed with an LLM and approved by a person; every answer comes from '
                                 + (p.get('source_title') or found[0][1].source_title) + '.',
                        group='llm:' + p.get('pool', '')))
    return out


DISCOVERED = Path(__file__).resolve().parent / 'data' / 'proposals' / 'discovered.json'


def _checked_against(answer):
    record = answer.get('verification') or {}
    source = next((e.get('source') for e in record.get('evidence', []) if e.get('source')), None)
    if source:
        return f'Checked against {"its Wikipedia article" if source == "Wikipedia" else source}'
    return 'Checked against student writing' if 'mitadmissions' in answer.get('url', '') else 'Checked against Wikipedia'


def _add_judged_facts(qid, entries):
    """Answers the answer judge settled for this question, kept forever (verifier.facts_for): an accepted answer joins
    the list with its sources; a typo or nickname of a listed answer becomes one of its aliases."""
    try:
        import verifier
        facts = verifier.facts_for(qid)
    except Exception:  # noqa: BLE001 - no facts store: the list as discovered
        return
    norm = lambda t: ' '.join(re.sub(r"[^a-z0-9 ]", ' ', str(t).lower().replace('’', '').replace("'", '')).split())
    for fact in facts:
        detail = fact['detail']
        names = [n for n in dict.fromkeys([fact['name'], fact['typed']]) if n]
        known = next((e for e in entries if any(norm(a) in {norm(n) for n in names} for a in e.aliases)), None)
        if fact['verdict'] == 'LISTED' and known is None and isinstance(detail.get('listed'), int):
            known = next((e for e in entries if 0 <= detail['listed'] < len(entries) and e is entries[detail['listed']]), None)
        if known is not None:
            for n in names:
                if norm(n) not in {norm(a) for a in known.aliases}:
                    known.aliases.append(n)
            continue
        if fact['verdict'] != 'VALID':
            continue
        source = next((s for s in detail.get('sources') or [] if s.get('url')), {})
        entries.append(Entry(key=f'{qid}:judged:{fact["entity_key"]}', aliases=names, signal=0,
                             url=source.get('url') or 'https://mitadmissions.org/?s=' + urllib.parse.quote_plus(names[0]),
                             detail=f'Accepted by the answer judge on {fact["decided"]}'
                                    + (f' · {source.get("source")}: {source.get("title", "")[:60]}' if source else '')))


def discovered_specs(path=None):
    """Experience-first questions (discover.py): each answer was checked by the answer judge against student
    writing or its Wikipedia article. Rarity comes from how often students write about each one."""
    path = Path(path or DISCOVERED)
    if not path.exists():
        return []
    out = []
    for q in json.loads(path.read_text(encoding='utf-8')):
        entries = [Entry(key=a['key'], aliases=list(a['aliases']), signal=a.get('mentions', 0),
                         url=a.get('url') or 'https://mitadmissions.org/?s=' + urllib.parse.quote_plus(a['name']),
                         detail=_checked_against(a))
                   for a in q['answers'] if (a.get('verification') or {}).get('status', 'supported') == 'supported']
        _add_judged_facts(q['id'], entries)
        out.append(Spec(id=q['id'], family=q['family'], category=FAMILY_NAMES.get(q['family'], 'MIT'), prompt=q['prompt'],
                        source_title='MIT student writing and Wikipedia, each answer checked by an answer judge',
                        source_url='https://mitadmissions.org/blogs/', entries=entries, method='signal',
                        scoring='Answers MIT students write about most score least (admissions blogs, The Tech, H2GAMIT).',
                        coverage='Answers found from student writing and checked against evidence. Other correct answers '
                                 'are judged when a player types them.',
                        group='disc:' + q.get('topic', 'culture')))
    return out


# ---- familiarity: what MIT students actually write about -----------------------
FAMILIAR_POSTS = 3           # an answer this many student posts mention is common knowledge
EVERYDAY_MIN_FAMILIAR = 7    # a question is "everyday" when at least this many answers are common knowledge
BRASS_MIN_POSTS = 2          # the Brass Rat must be something at least a few students write about...
BRASS_MIN_RATE = 0.01        # ...or that at least 1% of players actually name


def classify_depth(specs_by_family, corpus):
    """Measure each answer's familiarity and mark each question everyday or deep, mechanically:
    a question is everyday when enough of its answers turn up in what MIT students write."""
    for specs in specs_by_family.values():
        for spec in specs:
            for e in spec.entries:
                aliases = list(e.count_aliases or e.aliases)
                e.familiarity = corpus.familiarity(aliases, e.context_aliases, e.context, e.context_only)
                e.written = corpus.describe(corpus.mentions(aliases, e.context_aliases, e.context, e.context_only))
                if e.context_only and e.written and e.context_note:
                    e.written += ' ' + e.context_note

            known = sum(1 for e in spec.entries if e.familiarity >= FAMILIAR_POSTS)
            spec.depth = 'everyday' if spec.family != 'news' and known >= EVERYDAY_MIN_FAMILIAR else 'deep'


# ---- building a question ------------------------------------------------------
def _rank_pct(values):
    """0 for the largest value, 1 for the smallest; ties share a rank."""
    order = sorted(set(values), reverse=True)
    position = {v: i / max(len(order) - 1, 1) for i, v in enumerate(order)}
    return [position[v] for v in values]


MIN_PACK_ANSWERS = 6   # answers a question needs; the answer judge accepts other correct ones during play


def assign_tiers(n):
    """Points for n answers ordered most common -> least common. Six answers get one FROSH instead of two."""
    if n < MIN_PACK_ANSWERS:
        raise ValueError(f'A prompt needs at least {MIN_PACK_ANSWERS} distinct answers')
    if n == 6:
        return [10, 30, 60, 60, 85, 100]
    extra = n - 7
    pset = 1 + extra // 3
    ihtfp = 2 + (extra + 1) // 3
    hack = n - 2 - pset - ihtfp - 1
    return [10] * 2 + [30] * pset + [60] * ihtfp + [85] * hack + [100]


def _dedupe(entries):
    """One answer per key; each alias may belong to one answer only (shared surnames etc. are dropped)."""
    entries = list({e.key: e for e in reversed(entries)}.values())[::-1]
    owners = collections.defaultdict(set)
    for i, e in enumerate(entries):
        for a in e.aliases:
            owners[normalize(a)].add(i)
    kept = []
    for e in entries:
        seen, aliases = set(), []
        for a in e.aliases:
            k = normalize(a)
            if k and k not in seen and len(owners[k]) == 1:
                seen.add(k)
                aliases.append(a)
        if aliases:
            kept.append(dataclasses.replace(e, aliases=aliases))
    return kept


def _names_match(name, title):
    """The article must be about the group: its distinctive words appear in the article title."""
    words = {w for w in normalize(name).split() if w not in STOPWORDS}
    return bool(words) and words <= set(normalize(title).split())


def build_question(spec, src, day, stats=None, extra_aliases=None, min_plays=25):
    stats = stats or {}
    import quality
    unsupported = quality.removed(spec)   # answers the evidence check could not support
    entries = [dataclasses.replace(e, aliases=list(e.aliases) + list((extra_aliases or {}).get(e.key, [])))
               for e in spec.entries if e.key not in unsupported]
    views = {}
    method_note = spec.method
    if spec.method == 'pageviews':
        lookup = [c for e in entries if not e.wiki for c in e.wiki_candidates]
        if lookup:
            resolved = src.resolve_titles(lookup)
            for e in entries:
                if not e.wiki:
                    e.wiki = next((resolved[c] for c in e.wiki_candidates if resolved.get(c) and MIT_TITLE.search(resolved[c])
                                   and _names_match(e.aliases[0], resolved[c])), None)
            shared = collections.Counter(e.wiki for e in entries if e.wiki and e.wiki_candidates)
            for e in entries:
                if e.wiki_candidates and shared[e.wiki] > 1:
                    e.wiki = None  # a redirect to a shared list page says nothing about this one group
        titles = [e.wiki for e in entries if e.wiki]
        views = src.pageviews(titles, day) if titles else {}
        if titles and all(views.get(t) is None for t in titles):
            method_note = 'sitelinks'  # pageviews unavailable: fall back to Wikidata sitelink counts
    if spec.family == 'clubs' and spec.method == 'pageviews':
        for e in entries:  # groups without their own article: count Wikipedia articles that mention them
            if not e.wiki:
                phrase = re.sub(r'\s+(?:at|of|@)\s+MIT$|^MIT\s+', '', e.aliases[0], flags=re.I).strip()
                try:
                    e.mentions = src.wiki_mentions(phrase)
                except (OSError, ValueError, KeyError):
                    e.mentions = None
    for index, e in enumerate(entries):
        if spec.method == 'order':
            e.signal = -index
        elif spec.method == 'pageviews':
            v = views.get(e.wiki) if e.wiki else None
            mentions = getattr(e, 'mentions', None)
            if v is not None:
                e.signal, e.detail = v + (1e9 if spec.family == 'clubs' else 0), f'{v:,} Wikipedia views in the last 12 months'
            elif mentions is not None:
                e.signal = mentions
                e.detail = f'Mentioned in {mentions:,} Wikipedia article{"" if mentions == 1 else "s"} (no article of its own)'
            elif method_note == 'sitelinks' and e.signal is not None:
                e.detail = f'Wikipedia in {int(e.signal)} languages (pageviews unavailable)'
            else:
                e.signal, e.detail = -1, e.detail or 'No English Wikipedia article: counted as a deeper cut'
        elif e.signal is None:
            e.signal = 0
    entries = _dedupe(entries)
    if any(e.familiarity is not None for e in entries) and spec.family != 'news':
        # Krillion-style: how often MIT students write about an answer decides most of its rank;
        # the source's own signal (pageviews, required classes, ...) breaks ties and adds the rest.
        fam = _rank_pct([e.familiarity or 0 for e in entries])
        sig = _rank_pct([e.signal or 0 for e in entries])
        common = {e.key: 0.7 * f + 0.3 * g for e, f, g in zip(entries, fam, sig)}
        if spec.method != 'signal' and any(e.members for e in entries):
            # Clubs players list on their profiles: how many are in a club is direct evidence of how well known it is.
            mem = _rank_pct([e.members for e in entries])
            common = {e.key: 0.5 * f + 0.2 * g + 0.3 * m for e, f, g, m in zip(entries, fam, sig, mem)}
        for e in entries:
            if e.familiarity:
                note = e.written or f'Mentioned in {e.familiarity:,} MIT student blog post{"" if e.familiarity == 1 else "s"}'
                e.detail = note + (' · ' + e.detail if e.detail else '')
        entries.sort(key=lambda e: (common[e.key], stable(spec.id + e.key)))
    else:
        entries.sort(key=lambda e: (-(e.signal or 0), stable(spec.id + e.key)))  # most common first
    for e in entries:
        if e.members:
            e.detail = f'Listed by {e.members} MIT Krillion players' + (' · ' + e.detail if e.detail else '')
    # Player statistics, where enough exist, replace the source estimate for that answer.
    n = len(entries)
    observed = {e.key: stats[e.key]['picked'] / stats[e.key]['offered'] for e in entries
                if stats.get(e.key, {}).get('offered', 0) >= min_plays}
    if observed:
        rank_obs = {k: i for i, k in enumerate(sorted(observed, key=lambda k: -observed[k]))}
        position = {e.key: (rank_obs[e.key] / max(len(observed) - 1, 1) if e.key in observed else i / max(n - 1, 1))
                    for i, e in enumerate(entries)}
        entries.sort(key=lambda e: (position[e.key], stable(spec.id + e.key)))
        for e in entries:
            if e.key in observed:
                e.detail = f'Named by {observed[e.key]:.0%} of players who saw it'
    points = assign_tiers(n)
    # The Brass Rat: not simply the most obscure answer, but the rarest one that at least a few
    # people actually know (a few student posts mention it, or enough players named it).
    deep_cuts = [e for e, p in zip(entries, points) if p >= 60]

    def known_by_some(e):
        if e.key in observed:
            return observed[e.key] >= BRASS_MIN_RATE
        return e.familiarity is None or e.familiarity >= BRASS_MIN_POSTS
    gems = [e for e in deep_cuts if known_by_some(e)]
    brass_note = ' The Brass Rat is the rarest answer that at least a few people actually know, not simply the most obscure one.'
    if not gems:
        # Nothing rare is known by a few: the rarest answer that anyone mentions at all, and the note says so.
        gems = [e for e in deep_cuts if e.key not in observed and (e.familiarity or 0) >= 1]
        brass_note = (' No answer here is both rare and known by several students, so the Brass Rat is the rarest answer '
                      'that students have mentioned at least once.' if gems else
                      ' No rare answer here is mentioned in student writing yet, so the Brass Rat is simply the rarest answer '
                      'on the list; player answers will refine it.')
    if gems and gems[-1] is not entries[-1]:
        entries.remove(gems[-1])
        entries.append(gems[-1])
    answers = []
    for e, p in zip(entries, points):
        meta = {'url': e.url, 'id': e.key, 'method': 'player-stats' if e.key in observed else method_note,
                'views': views.get(e.wiki) if e.wiki else None}
        if e.detail:
            meta['detail'] = e.detail
        answers.append([e.aliases, p, meta])
    return {'id': spec.id, 'family': spec.family, 'group': spec.group, 'depth': spec.depth, 'category': spec.category, 'prompt': spec.prompt, 'answers': answers,
            'source': {'title': spec.source_title, 'url': spec.source_url}, 'coverage': spec.coverage,
            'scoring': spec.scoring + brass_note}


def overlap(spec, past):
    """Fraction of a spec's answers already used (by id or display name) in a set of past fingerprints."""
    if not spec.entries:
        return 0.0
    hits = sum(1 for e in spec.entries if e.key in past or normalize(e.aliases[0]) in past)
    return hits / len(spec.entries)


def fingerprints(question_or_spec):
    """Answer identities used to detect repeats: stable ids plus normalized display names."""
    if isinstance(question_or_spec, Spec):
        return {e.key for e in question_or_spec.entries} | {normalize(e.aliases[0]) for e in question_or_spec.entries}
    keys = set()
    for aliases, _, meta in question_or_spec.get('answers', []):
        keys.add(normalize(aliases[0]))
        if isinstance(meta, dict) and meta.get('id'):
            keys.add(meta['id'])
    return keys
