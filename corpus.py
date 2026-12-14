#!/usr/bin/env python3
"""A familiarity index of what MIT students actually write.

Krillion-style rarity needs to know how often each answer turns up in what people read
and write. For MIT, that is the MIT Admissions blogs: about 8,000 posts written by
students since 2004, about dorms, classes, professors, clubs, food and everything else.
They are public, and mitadmissions.org's robots.txt allows reading them (only its search
pages are excluded). The posts are fetched through the site's public WordPress posts API,
100 at a time, and stored as plain text only.

An answer's familiarity is the number of posts that mention it (document frequency).

    python3 corpus.py            # fetch new posts (the first run fetches all, about 80 requests)
    python3 corpus.py "baker house" "6.006"   # how many posts mention each phrase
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
import urllib.request

ROOT = Path(__file__).resolve().parent
CORPUS_DIR = ROOT / 'data' / 'corpus'
DOCS = CORPUS_DIR / 'admissions.jsonl.gz'
INDEX = CORPUS_DIR / 'admissions.index.pickle.gz'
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


def _get(url):
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            if exc.code == 400:  # past the last page
                return []
            if attempt == 3:
                raise
            time.sleep(float(exc.headers.get('Retry-After') or 5 * (attempt + 1)))
        except OSError:
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    return []


def update(log=print, pause=2.0):
    """Fetch posts newer than the newest stored one (all of them on the first run)."""
    CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    docs = load_docs()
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
        docs = sorted(docs + added, key=lambda d: d['date'])
        with gzip.open(DOCS, 'wt', encoding='utf-8') as out:
            for d in docs:
                out.write(json.dumps(d, ensure_ascii=False) + '\n')
        if INDEX.exists():
            INDEX.unlink()
    log(f'{len(added)} new posts; {len(docs)} in the corpus')
    return len(added)


def load_docs():
    if not DOCS.exists():
        return []
    with gzip.open(DOCS, 'rt', encoding='utf-8') as f:
        return [json.loads(line) for line in f]


class Corpus:
    """Phrase document frequency over the stored posts, through a word -> posts index."""

    def __init__(self, docs=None):
        if docs is None and INDEX.exists():
            with gzip.open(INDEX, 'rb') as f:
                self.texts, self.postings = pickle.load(f)
        else:
            docs = load_docs() if docs is None else docs
            self.texts = [' ' + normalize(d.get('title', '') + ' ' + d['text']) + ' ' for d in docs]
            postings = collections.defaultdict(set)
            for i, text in enumerate(self.texts):
                for word in set(text.split()):
                    postings[word].add(i)
            self.postings = dict(postings)
            if docs and not INDEX.exists() and DOCS.exists():
                with gzip.open(INDEX, 'wb') as f:
                    pickle.dump((self.texts, self.postings), f, protocol=pickle.HIGHEST_PROTOCOL)
        self.size = len(self.texts)
        self._cache = {}
        self._context = {}

    def __bool__(self):
        return self.size > 0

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

    def familiarity(self, aliases, context_aliases=(), context=()):
        """Posts mentioning any distinctive alias of one answer. context_aliases (e.g. a bare surname)
        count only in posts that also mention one of the context phrases (e.g. a class in that course)."""
        hits = set()
        for alias in countable_aliases(aliases):
            hits |= self.posts(alias)
        if context_aliases and context:
            key = tuple(context)
            if key not in self._context:
                near = set()
                for phrase in context:
                    near |= self.posts(phrase)
                self._context[key] = near
            for alias in context_aliases:
                if len(normalize(alias)) >= 4 and normalize(alias) not in common_words():
                    hits |= self.posts(alias) & self._context[key]
        return len(hits)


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
    if len(sys.argv) > 1:
        corpus = Corpus()
        for phrase in sys.argv[1:]:
            print(f'{len(corpus.posts(phrase)):>6}  {phrase}')
    else:
        update()
