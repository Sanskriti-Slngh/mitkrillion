"""Fetch and parse MIT question sources, with a polite on-disk cache.

Every network call goes through `Sources.fetch`, which caches responses under
`data/cache/` with a per-source time-to-live. A stale cached copy is used when a
source is unreachable, so generation keeps working through short outages.

Sources:
  * IHTFP Hack Gallery chronology (hacks.mit.edu)
  * MIT Engage student-group directory (engage.mit.edu)
  * Wikidata query service (MIT alumni and faculty, their awards and occupations)
  * Wikipedia (MIT student-life articles, the MIT hacks article, page existence)
  * Wikimedia pageviews (measured familiarity of any Wikipedia-backed answer)
  * MIT News RSS feed (news.mit.edu)
  * MIT course catalog (catalog.mit.edu)
"""
from __future__ import annotations

import datetime as dt
import hashlib
from html.parser import HTMLParser
import html as htmllib
import json
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / 'data' / 'cache'
# Wikimedia asks automated clients to name a contact (https://meta.wikimedia.org/wiki/User-Agent_policy).
USER_AGENT = 'MITKrillion/3.0 (independent campus trivia game; https://github.com/Sanskriti-Slngh/mitkrillion)'
MIT = 'Q49108'

HOUR = 3600
DAY = 24 * HOUR


# Prerequisites written as GIR names, counted as the usual subject for that requirement.
GIR_PHRASES = {'Physics I (GIR)': '8.01', 'Physics II (GIR)': '8.02', 'Calculus I (GIR)': '18.01',
               'Calculus II (GIR)': '18.02', 'Biology (GIR)': '7.012', 'Chemistry (GIR)': '5.111'}


class CatalogParser(HTMLParser):
    """Collect (subject number, title) rows under each catalog section heading, plus per-subject
    details: level (U or G), instructors and the subject numbers named in its prerequisites."""

    FIELDS = {('h2', 'sectionhead'): 'section', ('h4', 'courseblocktitle'): 'title',
              ('span', 'courseblockterms'): 'terms', ('span', 'courseblockprereq'): 'prereq',
              ('p', 'courseblockinstructors'): 'instructors'}

    def __init__(self, course):
        super().__init__(convert_charrefs=True)
        self.course = course
        self.capture = None  # (tag, field, nesting depth)
        self.text = []
        self.section = None
        self.sections = {}
        self.subjects = []   # dicts: code, title, section, level, instructors, prereqs
        self.current = None

    def handle_starttag(self, tag, attrs):
        if self.capture:
            if tag == self.capture[0]:
                self.capture = (tag, self.capture[1], self.capture[2] + 1)
            return
        classes = dict(attrs).get('class', '').split()
        for (want_tag, want_class), field in self.FIELDS.items():
            if tag == want_tag and want_class in classes and (field in ('section', 'title') or self.current):
                self.capture, self.text = (tag, field, 1), []
                return

    def handle_data(self, data):
        if self.capture:
            self.text.append(data)

    def handle_endtag(self, tag):
        if not self.capture or tag != self.capture[0]:
            return
        tag, field, depth = self.capture
        if depth > 1:
            self.capture = (tag, field, depth - 1)
            return
        text = ' '.join(''.join(self.text).split())
        self.capture = None
        if field == 'section':
            self.section = text
            self.sections.setdefault(text, [])
            self.current = None
        elif field == 'title':
            self.current = None
            match = re.match(r'^(' + re.escape(self.course) + r'\.[A-Za-z0-9.]+)(?:\[[^\]]+\])?\s+(.+)$', text)
            if match:
                code, title = match.groups()
                if len(title) <= 120:
                    if not self.section:  # some course pages have no section headings
                        self.section = 'Subjects'
                        self.sections.setdefault(self.section, [])
                    self.sections[self.section].append((code, title))
                    self.current = {'code': code, 'title': title, 'section': self.section, 'level': '',
                                    'instructors': '', 'prereqs': []}
                    self.subjects.append(self.current)
        elif field == 'terms':
            self.current['level'] = text[:1] if text[:1] in 'UG' else ''
        elif field == 'prereq':
            codes = re.findall(r'\b((?:\d{1,2}[A-Z]?|[A-Z]{2,4})\.[A-Z0-9]{1,6}(?:\.[A-Z0-9]+)?)', text)
            codes += [code for phrase, code in GIR_PHRASES.items() if phrase in text]
            self.current['prereqs'] = list(dict.fromkeys(re.sub(r'(?<=\d)J$', '', c) for c in codes))
        elif field == 'instructors':
            self.current['instructors'] = text


def parse_hacks(page):
    """Return hack entries from the Hack Gallery chronology page."""
    entries = []
    parts = re.split(r'<a name="(\d{4})"></a>', page)
    for i in range(1, len(parts), 2):
        year = int(parts[i])
        body = parts[i + 1].split('<hr')[0]
        for li in re.findall(r'<li>(.*?)</li>', body, re.S):
            text = ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', '', li)).split())
            if not text:
                continue
            link = re.search(r'<a href="(https://hacks\.mit\.edu/Hacks/by_year/[^"]+)">(.*?)</a>', li, re.S)
            if link:
                url = link.group(1)
                title = ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', '', link.group(2))).split())
                slug = url.rstrip('/').split('/by_year/')[-1]
            else:
                url = 'https://hacks.mit.edu/Hacks/by_year/chronology.html'
                title = text
                slug = f'{year}/' + hashlib.sha1(text.encode()).hexdigest()[:8]
            entries.append({'year': year, 'title': title, 'text': text, 'url': url, 'slug': slug})
    return entries


def parse_engage(page):
    """Return [(group id, name, group type)] from an Engage club listing page."""
    groups = []
    for item in re.findall(r'<li[^>]*class="[^"]*list-group-item[^"]*"[^>]*>(.*?)</li>', page, re.S):
        gid = re.search(r'name="clubs" value="(\d+)"', item)
        name = re.search(r'<h2 class="media-heading[^"]*"[^>]*>\s*<a[^>]*>(.*?)</a>', item, re.S)
        kind = re.search(r'<p class="h5 media-heading grey-element">\s*(.*?)\s*</p>', item, re.S)
        if gid and name:
            groups.append((gid.group(1), ' '.join(htmllib.unescape(name.group(1)).split()),
                           ' '.join(htmllib.unescape(kind.group(1)).split()) if kind else ''))
    return groups


def parse_engage_filters(page):
    """Return ({category id: name}, {group type id: name}) from the Engage listing."""
    select = page[page.find('select_category_tags'):]
    select = select[:select.find('</select>')]
    categories = {k: htmllib.unescape(v.strip()) for k, v in re.findall(r'<option[^>]*value="(\d+)"[^>]*>\s*([^<]+)', select)}
    types = {k: ' '.join(htmllib.unescape(v).split()) for k, v in re.findall(r'group_type=(\d+)[^>]*>([^<]+)', page)}
    types.pop('9999', None)
    return categories, types


def parse_news(xml_text):
    root = ET.fromstring(xml_text)
    items = []
    for item in root.iter('item'):
        date = item.findtext('pubDate') or ''
        try:
            published = dt.datetime.strptime(date.strip(), '%a, %d %b %Y %H:%M:%S %z').date()
        except ValueError:
            continue
        items.append({'title': (item.findtext('title') or '').strip(), 'link': (item.findtext('link') or '').strip(),
                      'date': published.isoformat(),
                      'tags': [c.text.strip() for c in item.findall('category') if c.text and c.text.strip()]})
    return items


class Sources:
    """Live data sources. Tests substitute a subclass that returns fixtures."""

    def __init__(self, cache_dir=CACHE, offline=False):
        self.cache_dir = Path(cache_dir)
        self.offline = offline
        self._lock = threading.Lock()
        self._last = {}

    # ---- transport -----------------------------------------------------
    def fetch(self, url, ttl, data=None, accept='*/*', min_interval=0.4):
        key = hashlib.sha256((url + '\n' + (data or '')).encode()).hexdigest()
        path = self.cache_dir / key[:2] / key
        if path.exists() and (self.offline or time.time() - path.stat().st_mtime < ttl):
            return path.read_text(encoding='utf-8')
        if self.offline:
            raise OSError(f'offline and not cached: {url}')
        host = urllib.parse.urlsplit(url).hostname
        error = None
        for attempt in range(4):
            with self._lock:  # Space out requests to each host.
                wait = self._last.get(host, 0) + min_interval - time.time()
                if wait > 0:
                    time.sleep(wait)
                self._last[host] = time.time()
            body = data.encode() if data is not None else None
            req = urllib.request.Request(url, data=body, headers={'User-Agent': USER_AGENT, 'Accept': accept})
            if body is not None:
                req.add_header('Content-Type', 'application/x-www-form-urlencoded')
            try:
                with urllib.request.urlopen(req, timeout=90) as response:
                    text = response.read().decode('utf-8', errors='replace')
                break
            except urllib.error.HTTPError as exc:
                error = exc
                if exc.code == 404:
                    raise
                if exc.code in (429, 500, 502, 503, 504):
                    retry = exc.headers.get('Retry-After', '') if exc.headers else ''
                    time.sleep(min(int(retry), 60) if retry.isdigit() else 5 * (attempt + 1))
                    continue
                raise
            except OSError as exc:
                error = exc
                time.sleep(1 + attempt)
        else:
            if path.exists():  # A stale copy beats no question.
                return path.read_text(encoding='utf-8')
            raise OSError(f'fetch failed for {url}: {error}')
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(text, encoding='utf-8')
        tmp.replace(path)
        return text

    def sparql(self, query, ttl=30 * DAY):
        text = self.fetch('https://query.wikidata.org/sparql', ttl,
                          data=urllib.parse.urlencode({'query': query, 'format': 'json'}),
                          accept='application/sparql-results+json', min_interval=1.0)
        return json.loads(text)['results']['bindings']

    def wiki_api(self, ttl=14 * DAY, **params):
        params.update(format='json', formatversion='2')
        url = 'https://en.wikipedia.org/w/api.php?' + urllib.parse.urlencode(params)
        return json.loads(self.fetch(url, ttl, min_interval=1.5))

    # ---- Hack Gallery --------------------------------------------------
    def hacks(self):
        return parse_hacks(self.fetch('https://hacks.mit.edu/Hacks/by_year/chronology.html', 7 * DAY))

    def hack_best_of(self):
        """Hack page URLs the Gallery staff list as "Best of the Gallery"."""
        page = self.fetch('https://hacks.mit.edu/Hacks/misc/best_of.html', 30 * DAY)
        return set(re.findall(r'href="(https://hacks\.mit\.edu/Hacks/by_year/\d{4}/[^"]+)"', page))

    def hack_locations(self):
        """{location name: (page url, set of hack page urls)} from the Gallery's by-location index."""
        index = self.fetch('https://hacks.mit.edu/Hacks/by_location/', 30 * DAY)
        out = {}
        for url, name in re.findall(r'<a href="(https://hacks\.mit\.edu/Hacks/by_location/[^"]+\.html)">([^<]+)</a>', index):
            try:
                page = self.fetch(url, 30 * DAY)
            except OSError:
                continue
            out[htmllib.unescape(name)] = (url, set(re.findall(r'href="(https://hacks\.mit\.edu/Hacks/by_year/\d{4}/[^"]+)"', page)))
        return out

    def hack_article_text(self):
        """Plain text of Wikipedia's MIT hacks and traditions articles (fame signal for hacks)."""
        text = []
        for title in ('Hacks at the Massachusetts Institute of Technology', 'Traditions and student activities at MIT'):
            data = self.wiki_api(action='query', prop='extracts', explaintext=1, redirects=1, titles=title)
            text += [page.get('extract', '') for page in data['query']['pages']]
        return '\n'.join(text)

    # ---- Engage student groups -----------------------------------------
    ENGAGE = 'https://engage.mit.edu/club_signup'

    def club_filters(self):
        return parse_engage_filters(self.fetch(self.ENGAGE + '?view=all', 14 * DAY))

    def clubs(self, category=None, group_type=None):
        params = {'view': 'all'}
        if category:
            params['category_tags'] = category
        if group_type:
            params['group_type'] = group_type
        url = self.ENGAGE + '?' + urllib.parse.urlencode(params)
        return url, parse_engage(self.fetch(url, 14 * DAY))

    # ---- Wikipedia -----------------------------------------------------
    def resolve_titles(self, titles):
        """Map each candidate title to its existing enwiki article title (after redirects) or None."""
        result = {}
        titles = list(dict.fromkeys(t for t in titles if t))
        for i in range(0, len(titles), 50):
            batch = titles[i:i + 50]
            data = self.wiki_api(action='query', redirects=1, titles='|'.join(batch))['query']
            mapping = {t: t for t in batch}
            for kind in ('normalized', 'redirects'):
                for row in data.get(kind, []):
                    for source, target in mapping.items():
                        if target == row['from']:
                            mapping[source] = row['to']
            existing = {p['title'] for p in data.get('pages', []) if not p.get('missing') and not p.get('invalid')}
            for source, target in mapping.items():
                result[source] = target if target in existing else None
        return result

    def wiki_mentions(self, phrase):
        """How many English Wikipedia articles contain the exact phrase together with "MIT"."""
        data = self.wiki_api(ttl=30 * DAY, action='query', list='search', srsearch=f'"{phrase}" MIT', srlimit=1, srinfo='totalhits', srprop='')
        return data['query']['searchinfo']['totalhits']

    GREEK_LIST = 'List of Massachusetts Institute of Technology fraternities and sororities'

    def greek_sections(self):
        """{section heading: wikitext} for each Active/Inactive section of Wikipedia's list of MIT fraternities and sororities."""
        data = self.wiki_api(ttl=14 * DAY, action='parse', page=self.GREEK_LIST, prop='sections', redirects=1)
        out = {}
        for section in data['parse']['sections']:
            heading = re.sub(r'<[^>]+>|\[.*?\]', '', section['line']).strip()
            if heading.startswith(('Active', 'Inactive')):
                out[heading] = self.wiki_api(ttl=14 * DAY, action='parse', page=self.GREEK_LIST, prop='wikitext',
                                             section=section['index'], redirects=1)['parse']['wikitext']
        return out

    def category_pages(self, category):
        data = self.wiki_api(action='query', list='categorymembers', cmlimit=500, cmnamespace=0, cmtitle='Category:' + category)
        return [m['title'] for m in data['query']['categorymembers']]

    def article_links(self, title):
        data = self.wiki_api(action='parse', page=title, prop='links', redirects=1)
        return [l['title'] for l in data['parse']['links'] if l.get('ns') == 0 and l.get('exists')]

    def pageviews(self, titles, day):
        """Twelve full months of enwiki user pageviews per title, ending the month before `day`."""
        end = day.replace(day=1) - dt.timedelta(days=1)
        start = (end.replace(day=1) - dt.timedelta(days=330)).replace(day=1)
        span = f'{start:%Y%m}01/{end:%Y%m%d}'

        def one(title):
            path = urllib.parse.quote(title.replace(' ', '_'), safe='')
            url = f'https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/{path}/monthly/{span}'
            try:
                items = json.loads(self.fetch(url, 30 * DAY, accept='application/json', min_interval=0.05))['items']
                return title, sum(item['views'] for item in items)
            except (OSError, ValueError, KeyError):
                return title, None
        with ThreadPoolExecutor(max_workers=6) as pool:
            return dict(pool.map(one, list(dict.fromkeys(titles))))

    # ---- Wikidata people -----------------------------------------------
    def mit_people(self):
        """Notable MIT alumni and staff with selected awards and occupations, plus their details."""
        rel = f'{{ ?p wdt:P69 wd:{MIT}. BIND("alum" AS ?rel) }} UNION {{ ?p wdt:P108 wd:{MIT}. BIND("staff" AS ?rel) }}'
        from mit_people import AWARDS, OCCUPATIONS
        award_values = ' '.join('wd:' + q for q in AWARDS)
        occ_values = ' '.join('wd:' + q for q in OCCUPATIONS)
        awards = self.sparql(f'SELECT ?p ?rel ?a WHERE {{ {rel} ?p wikibase:sitelinks ?s. FILTER(?s >= 6) ?p wdt:P166 ?a. VALUES ?a {{ {award_values} }} }}')
        occupations = self.sparql(f'SELECT ?p ?o WHERE {{ ?p wdt:P69 wd:{MIT}; wikibase:sitelinks ?s. FILTER(?s >= 8) ?p wdt:P106 ?o. VALUES ?o {{ {occ_values} }} }}')
        countries = self.sparql(f'SELECT ?p ?c ?cLabel WHERE {{ ?p wdt:P69 wd:{MIT}; wikibase:sitelinks ?s. FILTER(?s >= 10) ?p wdt:P27 ?c. FILTER(?c != wd:Q30) SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }} }}')
        people = {}

        def person(uri):
            return people.setdefault(uri.rsplit('/', 1)[-1], {'awards': {}, 'occupations': set(), 'countries': {}})
        for row in awards:
            person(row['p']['value'])['awards'].setdefault(row['a']['value'].rsplit('/', 1)[-1], set()).add(row['rel']['value'])
        for row in occupations:
            person(row['p']['value'])['occupations'].add(row['o']['value'].rsplit('/', 1)[-1])
        for row in countries:
            person(row['p']['value'])['countries'][row['c']['value'].rsplit('/', 1)[-1]] = row['cLabel']['value']
        ids = sorted(people)
        for i in range(0, len(ids), 200):
            values = ' '.join('wd:' + q for q in ids[i:i + 200])
            # Real people only (instance of human): Wikidata also says fictional characters like Tony Stark went to MIT.
            rows = self.sparql(f'SELECT ?p ?pLabel ?s ?article ?birth WHERE {{ VALUES ?p {{ {values} }} ?p wdt:P31 wd:Q5; wikibase:sitelinks ?s. '
                               '?article schema:about ?p; schema:isPartOf <https://en.wikipedia.org/>. OPTIONAL { ?p wdt:P569 ?birth } '
                               'SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } }')
            for row in rows:
                info = people[row['p']['value'].rsplit('/', 1)[-1]]
                info['label'] = row['pLabel']['value']
                info['sitelinks'] = int(row['s']['value'])
                info['article'] = urllib.parse.unquote(row['article']['value'].rsplit('/wiki/', 1)[-1]).replace('_', ' ')
                if 'birth' in row and re.match(r'^-?\d{4}', row['birth']['value']):
                    info.setdefault('birth', int(row['birth']['value'][:4]))
        return {q: info for q, info in people.items() if 'article' in info and not re.match(r'^Q\d+$', info.get('label', ''))}

    def mit_founded_companies(self):
        rows = self.sparql(f'SELECT DISTINCT ?c ?cLabel ?s ?article WHERE {{ ?c wdt:P112 ?f. ?f wdt:P69 wd:{MIT}. '
                           '?c wdt:P31/wdt:P279? wd:Q4830453; wikibase:sitelinks ?s. ?article schema:about ?c; '
                           'schema:isPartOf <https://en.wikipedia.org/>. SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } }')
        out = {}
        for row in rows:
            q = row['c']['value'].rsplit('/', 1)[-1]
            out[q] = {'label': row['cLabel']['value'], 'sitelinks': int(row['s']['value']),
                      'article': urllib.parse.unquote(row['article']['value'].rsplit('/wiki/', 1)[-1]).replace('_', ' ')}
        return out

    # ---- MIT News ------------------------------------------------------
    def news(self):
        return parse_news(self.fetch('https://news.mit.edu/rss/feed', 6 * HOUR))

    # ---- Catalog -------------------------------------------------------
    def _catalog(self, course):
        cached = getattr(self, '_catalogs', None)
        if cached is None:
            cached = self._catalogs = {}
        if course not in cached:
            parser = CatalogParser(course)
            parser.feed(self.fetch(f'https://catalog.mit.edu/subjects/{course.lower()}/', 30 * DAY))
            cached[course] = parser
        return cached[course]

    # ---- everyday campus lists (MIT's own pages) --------------------------
    FSILG = 'https://studentlife.mit.edu/fsilg'

    def fsilg_directory(self):
        """MIT Student Life's official FSILG directory: {section: [(name, label)]}, sections such as
        "Fraternities", "Sororities", "Independent Living Groups" and "Dormant/Closed Organizations".
        Each item reads "Name – IFC" (the council or kind after the dash)."""
        page = self.fetch(self.FSILG, 7 * DAY)
        clean = lambda value: ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', value)).split())
        out = {}
        for heading, body in re.findall(r'<h[23] class="acc__heading">.*?bg-underline">(.*?)</span>.*?<div class="acc__content">(.*?)</div>',
                                        page, re.S):
            items = []
            for item in re.findall(r'<li>(.*?)</li>', body, re.S):
                name, _, label = clean(item).partition(' – ')
                if name:
                    items.append((name.strip(), label.strip()))
            out[clean(heading)] = items
        return out

    PUBLIC_ART = 'https://listart.mit.edu/art-artists/public-art'

    def public_art(self, max_pages=12):
        """MIT's public art collection (MIT List Visual Arts Center): [(url, artist, title, year)].
        Each work is a card: the artist in the card title, "Title, Year" in its subtitle."""
        text = lambda value: ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', value)).split())
        works, seen = [], set()
        for page in range(max_pages):
            listing = self.fetch(f'{self.PUBLIC_ART}?page={page}', 30 * DAY)
            cards = re.findall(r'<a href="(/art-artists/[a-z0-9-]+)"[^>]*card--collection-item__link.*?card__title__inner">(.*?)</span>'
                               r'.*?card__subtitle[^>]*>(.*?)</div>', listing, re.S)
            fresh = [c for c in cards if c[0] not in seen]
            if not fresh:
                break
            for href, artist, subtitle in fresh:
                seen.add(href)
                match = re.match(r'(.*?),\s*(\d{4}(?:\s*[/–-]\s*\d{2,4})?)$', text(subtitle))
                # A work reads "Title, 1965". A news card names the artist in its headline: not a work.
                if match and text(artist).lower() not in match.group(1).lower():
                    works.append(('https://listart.mit.edu' + href, text(artist), match.group(1).strip(), match.group(2)))
        return works

    def public_art_collection(self, url):
        """Which part of the public art collection a work belongs to (for example "Architecture"), from its own page."""
        page = self.fetch(url, 30 * DAY)
        found = re.search(r'field--name-field-collection[^>]*>(.*?)</div>', page, re.S)
        return ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', found.group(1))).split()) if found else ''

    MISTI = 'https://misti.mit.edu/programs'

    def misti_locations(self):
        """MISTI's country and regional programs, from its Locations menu: [(name, url)]."""
        page = self.fetch(self.MISTI, 30 * DAY)
        start = page.find('view-programs-menu')
        if start < 0:
            return []
        end = page.find('id="nav-menu-', start)   # the next menu panel
        return [(' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', label)).split()), urllib.parse.urljoin(self.MISTI, href))
                for href, label in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', page[start:end], re.S)]

    GRAD_HOUSING = 'https://graduatehousing.mit.edu/'

    def graduate_residences(self):
        """MIT graduate residences: the pages MIT Graduate Housing links with "Details": [(name, url)]."""
        page = self.fetch(self.GRAD_HOUSING, 30 * DAY)
        links = re.findall(r'href="(https://graduatehousing\.mit\.edu/[a-z0-9-]+/)"[^>]*>(.*?)</a>', page, re.S)
        clean = lambda label: ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', label)).split())
        details = {url for url, label in links if clean(label).startswith('Details')}
        names = {}
        for url, label in links:
            if url in details and clean(label) and not clean(label).startswith('Details'):
                names.setdefault(url, clean(label))
        return [(name, url) for url, name in names.items()]

    def charles_crossings(self):
        """Crossings of the Charles River Basin, from the harbor up to the Watertown Dam, from Wikipedia's
        list of crossings (which runs from the mouth upstream): [(name, Wikipedia title or None)]."""
        text = self.wiki_api(action='parse', page='List of crossings of the Charles River', prop='wikitext')['parse']['wikitext']
        start = text.find('{|')
        table = text[start:text.find('\n|}', start)]
        out = []
        for row in table.split('\n|-')[1:]:
            cells = [c for c in re.split(r'\n\|', '\n' + row.strip()) if c.strip() and not c.lstrip().startswith('!')]
            cells = [c for c in cells if not re.match(r'\s*(?:rowspan[^|]*\|\s*)?\[\[File:', c)]
            if not cells:
                continue
            cell = re.sub(r'<ref[^>]*/>|<ref.*?</ref>', '', cells[0], flags=re.S)
            cell = re.sub(r'^\s*(?:rowspan|colspan|style|align)[^|]*\|', '', cell)
            targets = re.findall(r'\[\[([^|\]]+)', cell)   # the link naming the crossing, not e.g. the transit line it carries
            link = next((t for t in targets if re.search(r'(?i)bridge|viaduct|dam|footbridge', t)), targets[0] if targets else None)
            name = re.sub(r'\[\[(?:[^|\]]*\|)?([^\]]*)\]\]', r'\1', cell)
            name = ' '.join(re.sub(r"'{2,3}|\{\{[^}]*\}\}", '', name).split())
            if not name or 'px' in name:
                continue
            out.append((name, link.strip() if link else None))
            if name.lower().startswith('watertown dam'):   # the head of the basin
                break
        return out

    def wiki_redirects(self, title):
        """Other names Wikipedia redirects to an article (for example a bridge's nickname)."""
        data = self.wiki_api(ttl=30 * DAY, action='query', titles=title, prop='redirects', rdlimit='100', redirects='1')
        return [r['title'] for p in data.get('query', {}).get('pages', []) for r in p.get('redirects', [])
                if ':' not in r['title']]   # not user drafts or other namespaces

    GLOSSARY = 'https://web.mit.edu/mniwheat/www/online_ver/Glossary/Glossary.html'

    def glossary(self):
        """MIT slang and jargon from the How to Get Around MIT glossary (student-written): (url, [(term, definition)]).
        Each entry is a table row: the term in the first cell, its definition in the next."""
        page = self.fetch(self.GLOSSARY, 30 * DAY)
        text = lambda cell: ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', cell)).split())
        rows = []
        for row in re.findall(r'<tr[^>]*>(.*?)</tr>', page, re.S):
            cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)
            if len(cells) >= 2 and text(cells[0]):
                rows.append((text(cells[0]), text(' '.join(cells[1:]))))
        return self.GLOSSARY, rows

    def residences(self):
        """Undergraduate residences from MIT Housing: [(name, url)]."""
        page = self.fetch('https://housing.mit.edu/residences', 7 * DAY)
        out = {}
        for slug, label in re.findall(r'href="/residences/([a-z0-9-]+)"[^>]*>(.*?)</a>', page, re.S):
            label = ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', label)).split())
            name = label if 3 <= len(label) <= 40 else slug.replace('-', ' ').title()
            out.setdefault(slug, (name, f'https://housing.mit.edu/residences/{slug}'))
        return list(out.values())

    def dining_locations(self):
        """Places to eat from MIT Student Life's dining locations page: [name]."""
        url = 'https://studentlife.mit.edu/dining/dining-locations/'
        page = self.fetch(url, 7 * DAY)
        skip = {'hours', 'location', 'payments accepted', 'filter', 'results', 'breadcrumb menu', 'back link'}
        names = [' '.join(htmllib.unescape(re.sub(r'<[^>]+>', '', h)).split())
                 for h in re.findall(r'<h[2-4][^>]*>(.*?)</h[2-4]>', page, re.S)]
        return url, list(dict.fromkeys(n for n in names if n and n.lower() not in skip and len(n) <= 50))

    def gir_requirements(self):
        """The GIR table from the MIT catalog: {requirement: [subject numbers]} plus the non-subject requirements."""
        url = 'https://catalog.mit.edu/mit/undergraduate-education/general-institute-requirements/'
        page = self.fetch(url, 30 * DAY)
        text = ' '.join(htmllib.unescape(re.sub(r'<[^>]+>', ' ', re.sub(r'<(script|style).*?</\1>', ' ', page, flags=re.S))).split())
        start = text.find('Science Requirement')
        text = text[start:text.find('Departmental Program', start)] if start >= 0 else ''
        science = {}  # requirement name -> subjects that satisfy it; "Physics (8.01 ...; and 8.02 ...)" is two requirements
        for name, body in re.findall(r'(Chemistry|Physics|Mathematics|Biology) \(([^)]*)\)', text):
            parts = [re.findall(r'\b\d{1,2}\.\d{2,4}[A-Z]?\b', part) for part in re.split(r';\s*and\b|;', body)]
            parts = [codes for codes in parts if codes]
            for codes in parts:
                phrase = next((ph for ph, code in GIR_PHRASES.items() if code in codes), None)
                label = phrase.replace(' (GIR)', '') if phrase and len(parts) > 1 else name
                science[label] = codes
        other = [label for label in ('Humanities, Arts, and Social Sciences (HASS)', 'communication-intensive (CI-H)',
                                     'Restricted Electives in Science and Technology (REST)', 'Laboratory Requirement',
                                     'Physical Education Requirement', 'Swimming requirement') if label.lower() in text.lower()]
        return url, science, other

    def library_locations(self):
        url = 'https://libraries.mit.edu/locations/'
        page = self.fetch(url, 7 * DAY)
        names = re.findall(r'>\s*([A-Z][A-Za-z&’\' ]+ Library|Distinctive Collections)\s*<', page)
        return url, list(dict.fromkeys(' '.join(n.split()) for n in names))

    def corpus(self):
        """What MIT students write (the MIT Admissions blogs), for familiarity counts. Empty if not built yet."""
        if getattr(self, '_corpus', None) is None:
            import corpus as corpus_module
            try:
                self._corpus = corpus_module.Corpus()
            except (OSError, ValueError, EOFError):
                self._corpus = corpus_module.Corpus(docs=[])
        return self._corpus

    def catalog(self, course):
        return self._catalog(course).sections

    def catalog_subjects(self, course):
        """Per-subject details (level, instructors, prerequisite numbers) for one course."""
        return self._catalog(course).subjects
