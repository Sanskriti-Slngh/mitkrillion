#!/usr/bin/env python3
"""A familiarity index of what MIT students actually write and read.

Krillion-style rarity needs to know how often each answer turns up in what people read
and write. Three public sources, each allowed by its site's robots.txt, stored as plain text
only (for counting; nothing is republished):

* admissions: the MIT Admissions blogs, about 8,000 posts written by students since 2004,
  through the site's public WordPress posts API, 100 at a time.
* thetech: The Tech, MIT's student newspaper: news, campus life, opinion, arts and sports.
  Its issue index lists every issue; each issue page lists its articles.
* h2gamit: How to Get Around MIT, the student-written guide (housing, hacking, activities,
  food, slang glossary and more), about 30 chapters on web.mit.edu.

An answer's familiarity is the number of documents that mention it (document frequency).

    python3 corpus.py                    # fetch what is new in every source (resumable)
    python3 corpus.py --source thetech   # one source only
    python3 corpus.py "baker house" "6.006"   # how many documents mention each phrase
"""
from __future__ import annotations

import collections
import gzip
import html as htmllib
import json
from pathlib import Path
import pickle
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent
CORPUS_DIR = ROOT / 'data' / 'corpus'
DOCS = CORPUS_DIR / 'admissions.jsonl.gz'
SOURCE_FILES = {'admissions': DOCS, 'thetech': CORPUS_DIR / 'thetech.jsonl.gz', 'h2gamit': CORPUS_DIR / 'h2gamit.jsonl.gz'}
INDEX = CORPUS_DIR / 'corpus.index.pickle.gz'
THE_TECH = 'https://thetech.com'
THE_TECH_FIRST_VOLUME = 126      # 2006 onward (volume 146 is 2026); older issues have few articles online
H2GAMIT = 'https://web.mit.edu/mniwheat/www/online_ver/'
API = 'https://mitadmissions.org/wp-json/wp/v2/posts?per_page=100&page={page}&_fields=id,date,link,title,content'
USER_AGENT = 'MITKrillion/3.0 (independent campus trivia game)'
DICTIONARY = Path('/usr/share/dict/words')


def normalize(value):
    value = unicodedata.normalize('NFKD', value.lower()).replace("'", '').replace('’', '')
    value = ''.join(c for c in value if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9+]+', ' ', value).strip()


def plain_text(rendered):
    text = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', rendered, flags=re.S)
    return ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', text)).split())


def _get(url, as_json=True):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json' if as_json else 'text/html'})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = response.read().decode('utf-8', errors='replace')
                return json.loads(body) if as_json else body
        except urllib.error.HTTPError as exc:
            if exc.code == 400 and as_json:  # past the last page
                return []
            if exc.code == 404 and not as_json:
                return ''
            if attempt == 3:
                raise
            time.sleep(float(exc.headers.get('Retry-After') or 5 * (attempt + 1)))
        except OSError:
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    return []


def _append(source, docs):
    """Add documents to a source's file (a gzip file may hold several members), and drop the stale index."""
    CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    with gzip.open(SOURCE_FILES[source], 'at', encoding='utf-8') as out:
        for d in docs:
            out.write(json.dumps(dict(d, source=source), ensure_ascii=False) + '\n')
    if INDEX.exists():
        INDEX.unlink()


def update(log=print, pause=2.0, sources=('admissions', 'h2gamit', 'thetech')):
    """Fetch what is new in each source."""
    total = 0
    for source in sources:
        total += {'admissions': update_admissions, 'h2gamit': update_h2gamit, 'thetech': update_thetech}[source](log=log)
    return total


def update_admissions(log=print, pause=2.0):
    """Fetch posts newer than the newest stored one (all of them on the first run)."""
    CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    docs = load_docs(('admissions',))
    known = {d['id'] for d in docs}
    added, page = [], 1
    while True:
        batch = _get(API.format(page=page))
        if not batch:
            break
        fresh = [p for p in batch if p['id'] not in known]
        for post in fresh:
            added.append({'id': post['id'], 'date': post['date'][:10], 'link': post['link'],
                          'title': plain_text(post['title']['rendered']), 'text': plain_text(post['content']['rendered'])})
        log(f'page {page}: {len(fresh)} new posts')
        if len(fresh) < len(batch):  # reached posts already stored (newest come first)
            break
        page += 1
        time.sleep(pause)
    if added:
        _append('admissions', sorted(added, key=lambda d: d['date']))
    log(f'admissions: {len(added)} new posts; {len(docs) + len(added)} in all')
    return len(added)


def _paragraphs(page, start, end):
    """Plain text of the <p> paragraphs between two markers of a page."""
    a = page.find(start)
    b = page.find(end, a + 1) if a >= 0 else -1
    part = page[a:b] if a >= 0 and b > a else page
    return ' '.join(plain_text(p) for p in re.findall(r'<p[^>]*>(.*?)</p>', part, flags=re.S))


def update_thetech(log=print, pause=1.0, first_volume=None):
    """Fetch articles of issues not yet read, newest volumes first. Resumable: each issue is saved
    as soon as it is read, so an interrupted run continues where it stopped."""
    first_volume = first_volume or THE_TECH_FIRST_VOLUME
    docs = load_docs(('thetech',))
    known_links = {d['link'] for d in docs}
    read_issues = {d.get('issue') for d in docs}
    index = _get(THE_TECH + '/issues', as_json=False)
    issues = sorted({(int(v), int(n)) for v, n in re.findall(r'href="/issues/(\d+)/(\d+)"', index) if int(v) >= first_volume},
                    reverse=True)
    added = 0
    for volume, number in issues:
        issue = f'{volume}/{number}'
        if issue in read_issues:
            continue
        time.sleep(pause)
        try:
            page = _get(f'{THE_TECH}/issues/{issue}', as_json=False)
        except OSError as exc:      # not recorded, so the next run tries this issue again
            log(f'Skipping issue {issue} for now: {exc}')
            continue
        links = sorted(set(re.findall(r'href="(/\d{4}/\d{2}/\d{2}/[^"#?]+)"', page)))
        batch = []
        for link in links:
            url = THE_TECH + link
            if url in known_links:
                continue
            time.sleep(pause)
            try:
                article = _get(url, as_json=False)
            except OSError as exc:   # one broken link (a dead redirect, say) must not stop the archive
                log(f'Skipping {url}: {exc}')
                continue
            title = re.search(r"<meta content='([^']*)' property='og:title'>", article) or re.search(r'<title>(.*?)</title>', article, re.S)
            section = re.search(r"class='article-sections'.*?href=\"/([a-z-]+)\"", article, re.S)
            text = _paragraphs(article, "class='article'", '</article>')
            if text:
                batch.append({'id': link, 'date': link[1:11].replace('/', '-'), 'link': url, 'issue': issue,
                              'section': section.group(1) if section else '',
                              'title': plain_text(title.group(1)).replace(' | The Tech', '') if title else '', 'text': text})
                known_links.add(url)
        # An issue with no new articles is still recorded, so it is not read again.
        _append('thetech', batch or [{'id': f'issue:{issue}', 'date': '', 'link': '', 'issue': issue, 'title': '', 'text': ''}])
        added += len(batch)
        log(f'The Tech volume {volume} issue {number}: {len(batch)} articles')
    log(f'thetech: {added} new articles')
    return added


def update_h2gamit(log=print, pause=1.0):
    """Fetch every chapter of How to Get Around MIT (replacing the stored copy: the guide is edited in place)."""
    start = _get(H2GAMIT + 'Housing_files/Housing.html', as_json=False)
    chapters = sorted({c for c in re.findall(r'href="\.\./([^"#]+\.html)"', start)} | {'Housing_files/Housing.html'})
    fresh = []
    for chapter in chapters:
        time.sleep(pause)
        url = H2GAMIT + urllib.parse.quote(chapter)
        page = _get(url, as_json=False)
        page = re.sub(r'<pre.*?</pre>', ' ', page, flags=re.S)        # the ASCII-art banner
        text = re.sub(r'[#%@*]{2,}[#%@* ]*', ' ', plain_text(page))
        text = text.split('reviewed in under 24 hours. Yes No', 1)[-1].strip()   # drop the chapter menu on every page
        title = chapter.split('/')[-1].rsplit('.', 1)[0]
        if len(text.split()) > 50:
            fresh.append({'id': chapter, 'date': '', 'link': url, 'title': f'H2GAMIT: {title}', 'text': text})
    if fresh:
        SOURCE_FILES['h2gamit'].unlink(missing_ok=True)
        _append('h2gamit', fresh)
    log(f'h2gamit: {len(fresh)} chapters')
    return len(fresh)


def load_docs(sources=None):
    """Stored documents of the given sources (all by default). Placeholders without text are skipped
    unless a single source is asked for (they mark issues already read)."""
    docs = []
    for source in sources or SOURCE_FILES:
        path = SOURCE_FILES[source]
        if path.exists():
            with gzip.open(path, 'rt', encoding='utf-8') as f:
                docs += [dict(json.loads(line), source=source) for line in f if line.strip()]
    return docs if sources else [d for d in docs if d['text']]


def raw_texts(indices):
    """{index: original text (title + body, capitalisation kept)} for documents of the index, read one at a time
    (the index keeps only normalised text). Indices follow load_docs(): every source in order, empty ones skipped."""
    wanted, out, i = set(indices), {}, 0
    if not wanted:
        return out
    for source in SOURCE_FILES:
        path = SOURCE_FILES[source]
        if not path.exists():
            continue
        with gzip.open(path, 'rt', encoding='utf-8') as f:
            for line in f:
                if not line.strip():
                    continue
                doc = json.loads(line)
                if not doc.get('text'):
                    continue
                if i in wanted:
                    out[i] = (doc.get('title') or '') + '. ' + doc['text']
                    if len(out) == len(wanted):
                        return out
                i += 1
    return out


# How a mention counts toward familiarity, in "blog post" units:
# * an MIT Admissions blog post: 1;
# * a Tech article: 1, scaled down if The Tech's archive is bigger than the blogs (so neither source
#   dominates by size alone; never scaled up, so a partly fetched archive does not count extra);
# * H2GAMIT: a fixed bonus if any chapter mentions it (the guide has few, long pages).
H2GAMIT_BONUS = 3
SOURCE_NAMES = {'admissions': ('MIT student blog post', 'MIT student blog posts'),
                'thetech': ('Tech article', 'Tech articles'), 'h2gamit': ('H2GAMIT', 'H2GAMIT')}


class Corpus:
    """Phrase document frequency over the stored documents, through a word -> documents index."""

    def __init__(self, docs=None):
        loaded = None
        if docs is None and INDEX.exists():
            with gzip.open(INDEX, 'rb') as f:
                loaded = pickle.load(f)
        if loaded and len(loaded) == 4:
            self.texts, self.postings, self.sources, self.meta = loaded
        else:
            from_disk = docs is None   # only an index of the stored documents is saved (never one given by a caller)
            docs = load_docs() if docs is None else docs
            self.sources = [d.get('source', 'admissions') for d in docs]
            self.texts = [' ' + normalize(d.get('title', '') + ' ' + d['text']) + ' ' for d in docs]
            # Where each document is, so evidence can name the actual post or article: (link, date, title).
            self.meta = [(d.get('link', ''), d.get('date', ''), d.get('title', '')) for d in docs]
            postings = collections.defaultdict(set)
            for i, text in enumerate(self.texts):
                for word in set(text.split()):
                    postings[word].add(i)
            self.postings = dict(postings)
            if from_disk and docs:      # also replaces an index saved in an older format
                partial = INDEX.with_name(INDEX.name + '.partial')
                with gzip.open(partial, 'wb') as f:
                    pickle.dump((self.texts, self.postings, self.sources, self.meta), f, protocol=pickle.HIGHEST_PROTOCOL)
                partial.replace(INDEX)  # atomic: a reader never sees half an index
        self.size = len(self.texts)
        self.source_sizes = collections.Counter(self.sources)
        self._cache = {}
        self._context = {}

    def __bool__(self):
        return self.size > 0

    def document(self, i):
        """Where document i comes from: {"source", "url", "date", "title"}."""
        link, date, title = self.meta[i] if i < len(self.meta) else ('', '', '')
        return {'source': self.sources[i], 'url': link, 'date': date, 'title': title}

    def posts(self, phrase):
        """Ids of posts containing the phrase as whole words."""
        key = normalize(phrase)
        if key not in self._cache:
            words = key.split()
            if not words or any(w not in self.postings for w in words):
                self._cache[key] = frozenset()
            else:
                candidates = set.intersection(*(self.postings[w] for w in sorted(words, key=lambda w: len(self.postings[w]))))
                needle = f' {key} '
                self._cache[key] = frozenset(i for i in candidates if len(words) == 1 or needle in self.texts[i])
        return self._cache[key]

    def mine_after(self, context, head_words, min_posts=3, max_words=3):
        """Phrases ending in one of head_words that follow a context pattern, e.g. "studying in the
        <banana lounge>": {phrase: posts}. Used to discover answers students use but no list has."""
        pattern = re.compile(context + r'((?:[a-z0-9]+ ){0,%d}?(?:%s))\b' % (max_words - 1, '|'.join(map(re.escape, head_words))))
        found = collections.defaultdict(set)
        for i, text in enumerate(self.texts):
            for phrase in pattern.findall(text):
                words = phrase.split()
                while words and words[0] in ('my', 'our', 'their', 'his', 'her', 'a', 'an', 'this', 'that', 'some', 'one'):
                    words = words[1:]
                if len(words) >= 2:
                    found[' '.join(words)].add(i)
        return {phrase: len(posts) for phrase, posts in found.items() if len(posts) >= min_posts}

    def in_context(self, context, aliases):
        """Posts where a distinctive alias directly follows the context pattern."""
        hits = set()
        for alias in countable_aliases(aliases):
            key = normalize(alias)
            pattern = re.compile(context + re.escape(key) + r'\b')
            hits |= {i for i in self.posts(key) if pattern.search(self.texts[i])}
        return len(hits)

    def familiarity(self, aliases, context_aliases=(), context=(), only_context=False):
        """How familiar one answer is, in blog-post units (see H2GAMIT_BONUS above)."""
        counts = self.mentions(aliases, context_aliases, context, only_context)
        blogs, tech = self.source_sizes.get('admissions', 0), self.source_sizes.get('thetech', 0)
        scale = min(1.0, blogs / tech) if blogs and tech else 1.0
        return counts.get('admissions', 0) + round(counts.get('thetech', 0) * scale) + (H2GAMIT_BONUS if counts.get('h2gamit') else 0)

    def describe(self, counts):
        """"Mentioned in 12 MIT student blog posts, 30 Tech articles and H2GAMIT"."""
        parts = [(f'{n:,} ' if source != 'h2gamit' else '') + SOURCE_NAMES.get(source, (source, source))[n != 1]
                 for source, n in counts.items() if n]
        return 'Mentioned in ' + (', '.join(parts[:-1]) + ' and ' + parts[-1] if len(parts) > 1 else parts[0]) if parts else ''

    def mentions(self, aliases, context_aliases=(), context=(), only_context=False):
        """Documents per source mentioning any distinctive alias of one answer. context_aliases (e.g. a
        bare surname) count only in documents that also mention one of the context phrases (e.g. a
        class in that course). only_context: count nothing outside the context, and count ordinary
        words there too (slang such as "tool" or "punt" is ordinary English elsewhere)."""
        hits = set()
        for alias in ([] if only_context else countable_aliases(aliases)):
            hits |= self.posts(alias)
        if context_aliases and context:
            key = tuple(context)
            if key not in self._context:
                near = set()
                for phrase in context:
                    near |= self.posts(phrase)
                self._context[key] = near
            for alias in context_aliases:
                if only_context and len(normalize(alias)) >= 3 or len(normalize(alias)) >= 4 and normalize(alias) not in common_words():
                    hits |= self.posts(alias) & self._context[key]
        if only_context:   # context counting is for answers taken from H2GAMIT itself: its pages would mention every one
            hits = {i for i in hits if self.sources[i] != 'h2gamit'}
        counts = collections.Counter(self.sources[i] for i in hits)
        return {source: counts[source] for source in SOURCE_NAMES if counts[source]}


_COMMON_WORDS = None


def common_words():
    global _COMMON_WORDS
    if _COMMON_WORDS is None:
        try:
            _COMMON_WORDS = {w.strip() for w in DICTIONARY.read_text().splitlines() if w.strip().islower()}
        except OSError:
            _COMMON_WORDS = set()
        _COMMON_WORDS |= {'next', 'random', 'new', 'tool', 'lab', 'rest', 'hass', 'hack', 'ring', 'tim', 'go', 'ai', 'cs', 'ee'}
    return _COMMON_WORDS


def countable_aliases(aliases):
    """Aliases specific enough to count: phrases, numbers like 6.006, and words that are not
    ordinary English (so "Baker House" counts, but plain "baker" or "random" does not)."""
    out = []
    for alias in aliases:
        key = normalize(alias)
        words = key.split()
        if not words or len(key) < 3 or any(len(w) == 1 and w.isalpha() for w in words):
            continue  # 'a bell' (an initial plus a surname) would match ordinary text
        if len(words) > 1 or any(c.isdigit() for c in key) or (key not in common_words() and len(key) >= 4):
            out.append(alias)
    return out or [a for a in aliases[:1] if not any(len(w) == 1 and w.isalpha() for w in normalize(a).split())]


if __name__ == '__main__':
    if len(sys.argv) > 2 and sys.argv[1] == '--source':
        update(sources=tuple(sys.argv[2].split(',')))
    elif len(sys.argv) > 1:
        corpus = Corpus()
        for phrase in sys.argv[1:]:
            print(f'{len(corpus.posts(phrase)):>6}  {phrase}')
    else:
        update()
