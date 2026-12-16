#!/usr/bin/env python3
"""Exact checks for answers whose correctness is a lookup, not a judgment. They run before the answer judge
(verifier.py) and decide only when the data is clear; anything else goes to the judge as before.

* "Name a stop on the MBTA Red Line": the MBTA's own station list per line (api-v3.mbta.com, public, cached 30 days).
  A station on the asked line is valid; a station only on other lines is invalid ("Government Center is on the
  Green and Blue Lines"); a name that is no station is left to the judge.
* "Name a restaurant / café / bar in Central Square": where OpenStreetMap puts the place (Nominatim, cached 30 days).
  A place of the asked kind within INSIDE metres of the square is valid; a place whose every location is farther than
  OUTSIDE metres is invalid ("Legal Sea Foods: nearest location 1.4 km from Central Square"); anything in between,
  of another kind, or not on the map is left to the judge.

    python3 exact_checks.py "Name a stop on the MBTA Red Line." "Government Center"
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parent
MBTA = ROOT / 'data' / 'cache' / 'mbta-stations.json'
MBTA_DAYS = 30
LINES = {'red': ['Red', 'Mattapan'], 'orange': ['Orange'], 'blue': ['Blue'],
         'green': ['Green-B', 'Green-C', 'Green-D', 'Green-E']}
INSIDE, OUTSIDE = 500, 800          # metres from the square's centre: in it / clearly not in it
SEARCH_BOX = 0.07                   # degrees around the square searched for the place (~7 km: Boston and Cambridge)
KINDS = {                           # question word -> OpenStreetMap kinds that count as it
    'restaurant': {'restaurant', 'fast_food', 'food_court'},
    'café': {'cafe'}, 'cafe': {'cafe'}, 'coffee shop': {'cafe'},
    'bar': {'bar', 'pub', 'biergarten', 'nightclub'}, 'pub': {'pub', 'bar'},
    'bakery': {'bakery'}, 'ice cream shop': {'ice_cream'},
}
STOP = re.compile(r'\b(?:stop|station)s?\b.*?\b(red|orange|blue|green) line\b', re.I)
PLACE = re.compile(r'^name an? (%s) (?:in|at) ((?:[a-z]+ )+square)\b' % '|'.join(map(re.escape, KINDS)), re.I)


def _norm(text):
    text = re.sub(r'[’\']', '', str(text).lower())
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text).split())


# ---- MBTA ------------------------------------------------------------------------------------------------------
def stations(offline=False):
    """{line: [station names]} from the MBTA's public API, cached. offline: the cached list only (even if old)."""
    try:
        if offline or time.time() - MBTA.stat().st_mtime < MBTA_DAYS * 86400:
            return json.loads(MBTA.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        if offline:
            raise
        pass
    from sources import USER_AGENT
    out = {}
    for line, routes in LINES.items():
        url = f'https://api-v3.mbta.com/stops?filter[route]={",".join(routes)}&fields[stop]=name'
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': USER_AGENT}), timeout=10) as r:
            out[line] = sorted({row['attributes']['name'] for row in json.load(r)['data']})
    MBTA.parent.mkdir(parents=True, exist_ok=True)
    MBTA.write_text(json.dumps(out, indent=1), encoding='utf-8')
    return out


def _station_keys(name):
    """What players type for a station: "Kendall/MIT" -> {"kendall mit", "kendall", "mit"}; "Harvard" also "harvard square"."""
    keys = {_norm(name)}
    for part in re.split(r'/', name):
        keys.add(_norm(part))
    for k in list(keys):
        keys.update({k + ' square', k + ' station', k + ' stop'})
    return {k for k in keys if k}


def _station(text, lines):
    """{line: station name} for every line with a station the typed text names."""
    typed = _norm(re.sub(r'\b(the|t|mbta)\b', ' ', str(text), flags=re.I))
    return {line: name for line, names in lines.items() for name in names if typed in _station_keys(name)}


def check_stop(question, answer, listed, offline=False):
    match = STOP.search(question['prompt'])
    if not match:
        return None
    line = match.group(1).lower()
    try:
        found = _station(answer, stations(offline))
    except (OSError, ValueError, KeyError):
        return None                       # the MBTA could not be reached: the judge decides
    if not found:
        return None
    source = [{'source': 'MBTA', 'url': f'https://www.mbta.com/schedules/{LINES[line][0]}/line', 'title': f'MBTA {line.title()} Line stops'}]
    if line in found:
        name = found[line]
        for i, other in enumerate(listed):
            if _station(other, {line: [name]}):
                return {'overall': 'LISTED', 'listed': i, 'name': name, 'reason': f'{name} is on the list', 'sources': source}
        return {'overall': 'VALID', 'name': name, 'reason': f'{name} is a {line.title()} Line station (MBTA)', 'sources': source}
    lines = ' and '.join(sorted(l.title() for l in found))
    return {'overall': 'INVALID', 'name': next(iter(found.values())),
            'reason': f'{next(iter(found.values()))} is on the {lines} Line, not the {line.title()} Line (MBTA)', 'sources': source}


# ---- places in a square ----------------------------------------------------------------------------------------
def _locations(answer, area):
    """[(name, kind, metres from the area's centre, OpenStreetMap url)] of places named like the answer near the area."""
    import places
    centre = places.geocode(f'{area}, Cambridge, MA') or places.geocode(f'{area}, MA')
    if not centre:
        return None
    box = f'{centre[1] - SEARCH_BOX},{centre[0] + SEARCH_BOX},{centre[1] + SEARCH_BOX},{centre[0] - SEARCH_BOX}'

    def fetch():
        return places._nominatim({'q': answer, 'format': 'jsonv2', 'limit': 10, 'viewbox': box, 'bounded': 1})
    rows = places._cached('named', f'{_norm(answer)}|{box}', MBTA_DAYS, fetch)
    words = set(_norm(answer).split()) - {'the', 'cafe', 'café', 'restaurant', 'bar'}
    out = []
    for r in rows:
        name = r.get('name') or ''
        if not name or not words or not words <= set(_norm(name).split()):     # the map's name must contain the answer's
            continue
        out.append((name, r.get('type', ''), round(places.distance(centre, (float(r['lat']), float(r['lon'])))),
                    f'https://www.openstreetmap.org/{r.get("osm_type", "node")}/{r.get("osm_id", "")}'))
    return sorted(out, key=lambda x: x[2])


def check_place(question, answer, listed, offline=False):
    match = PLACE.search(question['prompt'].strip())
    if not match:
        return None
    kind, area = match.group(1).lower(), match.group(2).strip().title()
    typed = set(_norm(answer).split()) - {'the', 'cafe', 'coffee', 'restaurant', 'bar'}
    if any(typed and (typed <= set(_norm(n).split()) or set(_norm(n).split()) - {'the', 'cafe', 'coffee'} <= typed)
           for n in listed if _norm(n)):
        return None                       # it names a listed answer ("Blue Bottle Coffee"): the list and judge decide
    import places
    places.OFFLINE.on = offline
    try:
        found = _locations(answer, area)
    except (OSError, places.NotCached):
        return None                       # OpenStreetMap could not be reached (or nothing cached): the judge decides
    finally:
        places.OFFLINE.on = False
    if not found:
        return None
    name, osm_kind, metres, url = found[0]
    source = [{'source': 'OpenStreetMap', 'url': url, 'title': f'{name} ({osm_kind.replace("_", " ")})'}]
    if metres > OUTSIDE:
        return {'overall': 'INVALID', 'name': name, 'sources': source,
                'reason': f'{name}: nearest location {metres / 1000:.1f} km from {area} (OpenStreetMap)'}
    inside = [f for f in found if f[2] <= INSIDE and f[1] in KINDS[kind]]
    if not inside:
        return None                       # near the edge, or mapped as another kind: the judge decides
    name, osm_kind, metres, url = inside[0]
    for i, other in enumerate(listed):
        if _norm(other) and (_norm(other) == _norm(name) or _norm(other) == _norm(answer)):
            return {'overall': 'LISTED', 'listed': i, 'name': name, 'reason': f'{name} is on the list', 'sources': source}
    return {'overall': 'VALID', 'name': name, 'sources': [{'source': 'OpenStreetMap', 'url': url, 'title': name}],
            'reason': f'{name}: a {osm_kind.replace("_", " ")} {metres} m from the centre of {area} (OpenStreetMap)'}


def tier(name):
    """A tier for an answer accepted by an exact check, from how often student writing names it."""
    import verifier
    return verifier.corpus_tier(name)


def check(question, answer, listed=(), offline=False):
    """A verdict like verifier.decide's ({"overall", "name", "reason", "sources", "basis", "tier"}) when an exact check
    applies and its data is clear, else None. offline: cached data only, no request (at submit time)."""
    for one in (check_stop, check_place):
        result = one(question, answer, list(listed), offline)
        if result:
            result['basis'] = 'exact check: ' + result['sources'][0]['source']
            if result['overall'] == 'VALID':
                result['tier'] = tier(result['name'])
            return result
    return None


if __name__ == '__main__':
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    print(json.dumps(check({'prompt': sys.argv[1]}, sys.argv[2]), indent=1, ensure_ascii=False))
