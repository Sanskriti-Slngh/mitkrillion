#!/usr/bin/env python3
"""Public geographic data (OpenStreetMap) for questions about places in an area: "Name a restaurant in Central
Square", "Name a bar near Kendall". Two documented public services, used politely and cached:

* Nominatim turns an area name into coordinates (at most one request a second; cached 90 days);
* Overpass lists the named places of the requested kinds within a radius (cached 7 days).

Each place comes with its kind, address, distance from the area, OpenStreetMap link and, when mapped, its official
website: a candidate answer for discovery, and evidence of where it is.

    python3 places.py "Central Square, Cambridge, MA" amenity=restaurant amenity=cafe
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

from sources import USER_AGENT

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / 'data' / 'cache' / 'places'
NOMINATIM = 'https://nominatim.openstreetmap.org/search'
# The main Overpass instance is often busy; these public instances (listed on the OpenStreetMap wiki) are tried next.
OVERPASS = ('https://overpass-api.de/api/interpreter', 'https://overpass.private.coffee/api/interpreter',
            'https://overpass.kumi.systems/api/interpreter')
GEOCODE_DAYS = 90
NEARBY_DAYS = 7
DEFAULT_RADIUS = 500        # metres around the area's centre
MAX_RADIUS = 1500
MAX_PLACES = 80
# Only these OpenStreetMap keys may be asked for (the LLM proposes tags; nothing else reaches the query).
KEYS = ('amenity', 'shop', 'leisure', 'tourism', 'historic', 'craft', 'sport')
TAG = re.compile(r'^(%s)=([a-z_]+)$' % '|'.join(KEYS))
_LAST = {'nominatim': 0.0}
_LOCK = threading.Lock()


class PlacesUnavailable(OSError):
    """OpenStreetMap could not be reached (nothing is cached for it)."""


def _cached(kind, key, days, fetch):
    path = CACHE / kind / (hashlib.sha256(key.encode()).hexdigest()[:24] + '.json')
    try:
        if time.time() - path.stat().st_mtime < days * 86400:
            return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    if getattr(OFFLINE, 'on', False):
        raise NotCached(key)
    value = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    return value


class NotCached(LookupError):
    """Asked for cached data only, and there is none."""


OFFLINE = threading.local()           # OFFLINE.on: _cached never fetches (answer checks at submit time)


def _get(url, data=None, timeout=30):
    request = urllib.request.Request(url, data=data, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8'))
    except (OSError, ValueError) as exc:
        raise PlacesUnavailable(f'{urllib.parse.urlsplit(url).hostname}: {exc}') from exc


def geocode(area):
    """(lat, lon) of an area such as "Central Square, Cambridge, MA", or None."""
    def fetch():
        rows = _nominatim({'q': area, 'format': 'jsonv2', 'limit': 1})
        return [float(rows[0]['lat']), float(rows[0]['lon'])] if rows else None
    found = _cached('geocode', area.strip().lower(), GEOCODE_DAYS, fetch)
    return tuple(found) if found else None


def distance(a, b):
    """Metres between two (lat, lon) points."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


def clean_tags(tags):
    return [t for t in dict.fromkeys(str(t).strip().lower() for t in tags or []) if TAG.match(t)][:8]


def nearby(area, tags, radius=DEFAULT_RADIUS):
    """Named places of the given kinds (e.g. ["amenity=restaurant"]) around an area, closest first:
    [{"name", "kind", "address", "distance", "url", "website"}]. Empty if the area or tags are unknown."""
    tags = clean_tags(tags)
    centre = geocode(area) if tags and area else None
    if not centre:
        return []
    radius = max(100, min(int(radius or DEFAULT_RADIUS), MAX_RADIUS))
    around = f'(around:{radius},{centre[0]:.6f},{centre[1]:.6f})'
    parts = ''.join(f'nwr["{k}"="{v}"]["name"]{around};' for k, v in (t.split('=') for t in tags))
    query = f'[out:json][timeout:25];({parts});out center tags {MAX_PLACES * 3};'
    def fetch():
        for server in OVERPASS:
            try:
                return _get(server, data=urllib.parse.urlencode({'data': query}).encode()).get('elements', [])
            except PlacesUnavailable:
                continue
        return _nominatim_nearby(centre, radius, tags)    # every Overpass instance is down: Nominatim's type search
    rows = _cached('nearby', query, NEARBY_DAYS, fetch)
    out, seen = [], set()
    for row in rows:
        t = row.get('tags', {})
        point = (row.get('lat') or row.get('center', {}).get('lat'), row.get('lon') or row.get('center', {}).get('lon'))
        if not t.get('name') or None in point or t['name'].lower() in seen:
            continue
        seen.add(t['name'].lower())
        kind = next((f'{k}={t[k]}' for k in KEYS if f'{k}={t.get(k)}' in tags), '')
        street = ' '.join(x for x in (t.get('addr:housenumber'), t.get('addr:street')) if x) if t.get('addr:street') else ''
        address = ', '.join(x for x in (street, t.get('addr:city')) if x)
        out.append({'name': t['name'], 'kind': kind.split('=')[1].replace('_', ' ') if kind else '', 'address': address,
                    'distance': round(distance(centre, point)), 'website': t.get('website') or t.get('contact:website') or '',
                    'url': f'https://www.openstreetmap.org/{row["type"]}/{row["id"]}'})
    return sorted(out, key=lambda p: p['distance'])[:MAX_PLACES]


def _nominatim(params):
    with _LOCK:                           # Nominatim's policy: at most one request a second
        wait = 1.1 - (time.time() - _LAST['nominatim'])
        if wait > 0:
            time.sleep(wait)
        _LAST['nominatim'] = time.time()
    return _get(NOMINATIM + '?' + urllib.parse.urlencode(params))


def _nominatim_nearby(centre, radius, tags):
    """The same places from Nominatim (at most 40 per kind), in Overpass's shape."""
    dlat = radius / 111000
    dlon = radius / (111000 * math.cos(math.radians(centre[0])))
    box = f'{centre[1] - dlon},{centre[0] + dlat},{centre[1] + dlon},{centre[0] - dlat}'
    rows = []
    for tag in tags:
        key, value = tag.split('=')
        for r in _nominatim({'q': f'[{value.replace("_", " ")}]', 'format': 'jsonv2', 'limit': 40, 'viewbox': box,
                             'bounded': 1, 'extratags': 1, 'addressdetails': 1}):
            if r.get('category') != key or r.get('type') != value or not r.get('name'):
                continue
            address = r.get('address') or {}
            extra = r.get('extratags') or {}
            rows.append({'type': r.get('osm_type', 'node'), 'id': r.get('osm_id'), 'lat': float(r['lat']), 'lon': float(r['lon']),
                         'tags': {'name': r['name'], key: value, 'website': extra.get('website') or extra.get('contact:website') or '',
                                  'addr:housenumber': address.get('house_number', ''), 'addr:street': address.get('road', ''),
                                  'addr:city': address.get('city') or address.get('town') or ''}})
    return rows


def evidence_text(place, area):
    where = f' at {place["address"]}' if place['address'] else ''
    site = f' Its website: {place["website"]}.' if place['website'] else ''
    return (f'OpenStreetMap lists {place["name"]} as a {place["kind"] or "place"}{where}, '
            f'{place["distance"]} m from the centre of {area}.{site}')


if __name__ == '__main__':
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    for p in nearby(sys.argv[1], sys.argv[2:]):
        print(f'{p["distance"]:>5} m  {p["name"]}  ({p["kind"]}; {p["address"] or "no address"})  {p["website"]}')
