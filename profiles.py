"""Opt-in player profiles, verified with an @mit.edu email.

A player can add themselves: display name, role, class year, course, living group, clubs, and
(optionally, hidden unless they choose to show them) social links. Nothing is collected from other
sites. Verification: a 6-digit code is emailed to their @mit.edu address; entering it proves the
address and signs this browser in.

Stored in data/profiles/ (never served over HTTP):

* the email address itself is not stored: profiles are keyed by an HMAC of it (with a secret key
  kept in data/profiles/secret.key), enough to recognise the same person signing in again;
* codes are stored hashed, expire after 15 minutes, allow 5 attempts, and at most 3 are sent per
  address per hour;
* sessions are random tokens, stored hashed;
* deleting a profile removes the profile, its sessions and any pending code.

Email is sent over SMTP using SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD and MAIL_FROM
from the environment or .env. Without them the code is printed in the server's terminal instead
(for local testing only; the web page never shows it).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
import urllib.parse

import mailer

ROOT = Path(__file__).resolve().parent
PROFILES = ROOT / 'data' / 'profiles'
LOCK = threading.Lock()
CODE_TTL = 15 * 60
MAX_ATTEMPTS = 5
MAX_CODES_PER_HOUR = 3
EMAIL = re.compile(r'^[a-z0-9._%+-]{1,64}@mit\.edu$')
ROLES = ('undergrad', 'grad', 'alum', 'staff', 'faculty', 'other')
# Version 2 of the consent text covers showing dorm and clubs on the profile others open from the
# leaderboard. Profiles saved under version 1 (course and year only) show only that until re-saved.
CONSENT_VERSION = 2
SOCIAL_HOSTS = {'linkedin': ('linkedin.com',), 'instagram': ('instagram.com',), 'github': ('github.com',), 'website': None}


class ProfileError(ValueError):
    """A problem to show the player."""


def _read(name, default, base=None):
    try:
        return json.loads((Path(base or PROFILES) / name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def _write(name, value, base=None):
    import answer_stats
    answer_stats._write_json(Path(base or PROFILES) / name, value)


def _secret(base=None):
    path = Path(base or PROFILES) / 'secret.key'
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32))
        os.chmod(path, 0o600)
    return bytes.fromhex(path.read_text().strip())


def _mac(value, base=None):
    return hmac.new(_secret(base), value.encode(), hashlib.sha256).hexdigest()


def clean_email(email):
    email = str(email or '').strip().lower()
    if not EMAIL.match(email):
        raise ProfileError('Use your @mit.edu email address.')
    return email


# ---- email -------------------------------------------------------------------------
def _env():
    return mailer.env()


def email_configured():
    """True when .env has SMTP settings, so codes are really emailed."""
    return mailer.configured()


def send_code(email, code, log=print):
    """Email the code. Returns True if sent by SMTP, False if only printed (no SMTP configured)."""
    if not mailer.configured():
        log(f'[MIT Krillion] No SMTP configured: verification code for {email} is {code}')
        return False
    mailer.send(email, f'Your MIT Krillion code: {code}',
                f'Your MIT Krillion verification code is {code}.\n\nIt expires in 15 minutes. '
                'If you did not ask for it, ignore this email: nothing happens without the code.\n')
    return True


# ---- verification ------------------------------------------------------------------
def start(email, base=None, sender=None, now=None):
    """Send a code to an @mit.edu address."""
    email = clean_email(email)
    now = now or time.time()
    who = _mac('email:' + email, base)
    code = f'{secrets.randbelow(10 ** 6):06d}'
    with LOCK:
        codes = _read('codes.json', {}, base)
        row = codes.get(who, {})
        recent = [t for t in row.get('sent', []) if now - t < 3600]
        if len(recent) >= MAX_CODES_PER_HOUR:
            raise ProfileError('Too many codes sent to this address. Try again in an hour.')
        codes[who] = {'code': _mac('code:' + code, base), 'expires': now + CODE_TTL, 'attempts': 0, 'sent': recent + [now]}
        _write('codes.json', codes, base)
    (sender or send_code)(email, code)
    return email


def verify(email, code, player_id=None, base=None, now=None):
    """Check a code; returns (session token, profile or None)."""
    email = clean_email(email)
    now = now or time.time()
    who = _mac('email:' + email, base)
    code = re.sub(r'\D', '', str(code or ''))
    with LOCK:
        codes = _read('codes.json', {}, base)
        row = codes.get(who)
        if not row or now > row['expires']:
            raise ProfileError('That code expired. Ask for a new one.')
        if row['attempts'] >= MAX_ATTEMPTS:
            raise ProfileError('Too many wrong codes. Ask for a new one.')
        if not hmac.compare_digest(row['code'], _mac('code:' + code, base)):
            row['attempts'] += 1
            _write('codes.json', codes, base)
            raise ProfileError('That code is not right.')
        del codes[who]
        _write('codes.json', codes, base)
        token = secrets.token_urlsafe(32)
        sessions = _read('sessions.json', {}, base)
        sessions[_mac('token:' + token, base)] = {'profile': who, 'created': now, 'player': player_id}
        _write('sessions.json', sessions, base)
        profiles = _read('profiles.json', {}, base)
        profile = profiles.get(who)
        if profile is not None and player_id and player_id not in profile.setdefault('players', []):
            profile['players'].append(player_id)
            _write('profiles.json', profiles, base)
    return token, public(profile)


def _who(token, base=None):
    sessions = _read('sessions.json', {}, base)
    row = sessions.get(_mac('token:' + str(token or ''), base))
    if not row:
        raise ProfileError('Please verify your MIT email again.')
    return row['profile']


# ---- profiles ----------------------------------------------------------------------
def _url(kind, value):
    value = str(value or '').strip()
    if not value:
        return None
    if not re.match(r'^https?://', value):
        value = 'https://' + value
    parts = urllib.parse.urlsplit(value)
    host = (parts.hostname or '').lower()
    allowed = SOCIAL_HOSTS[kind]
    if parts.scheme != 'https' or not host or (allowed and not any(host == h or host.endswith('.' + h) for h in allowed)):
        raise ProfileError(f'That {kind} link does not look right.')
    return urllib.parse.urlunsplit(('https', host, parts.path, '', ''))[:200]


def _text(value, limit):
    return ' '.join(re.sub(r'[\x00-\x1f<>{}\[\]\\]', '', str(value or '')).split())[:limit].strip()


def clean_profile(fields):
    if fields.get('consent') is not True:
        raise ProfileError('Please agree to how your information is used.')
    import answer_stats
    role = fields.get('role') if fields.get('role') in ROLES else 'other'
    year = fields.get('year')
    year = int(year) if str(year or '').isdigit() and 1950 <= int(year) <= dt.date.today().year + 8 else None
    clubs = [c for c in dict.fromkeys(_text(c, 60) for c in (fields.get('clubs') or [])[:20]) if c]
    socials = {k: _url(k, (fields.get('socials') or {}).get(k)) for k in SOCIAL_HOSTS}
    return {'name': answer_stats.clean_name(fields.get('name')), 'role': role, 'year': year,
            'course': _text(fields.get('course'), 40), 'dorm': _text(fields.get('dorm'), 60), 'clubs': clubs,
            'socials': {k: v for k, v in socials.items() if v}, 'showSocials': fields.get('showSocials') is True,
            'canBeAnswer': fields.get('canBeAnswer') is True, 'consent': CONSENT_VERSION}


def save(token, fields, player_id=None, base=None):
    who = _who(token, base)
    session_player = _read('sessions.json', {}, base).get(_mac('token:' + str(token), base), {}).get('player')
    profile = clean_profile(fields)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    with LOCK:
        profiles = _read('profiles.json', {}, base)
        old = profiles.get(who, {})
        players = old.get('players', [])
        for pid in (session_player, player_id):
            if pid and pid not in players:
                players.append(pid)
        profiles[who] = dict(profile, players=players, created=old.get('created', now), updated=now)
        _write('profiles.json', profiles, base)
    return public(profiles[who])


def get(token, base=None):
    return public(_read('profiles.json', {}, base).get(_who(token, base)))


def delete(token, base=None):
    """Remove everything about this person: profile, sessions and pending codes."""
    who = _who(token, base)
    with LOCK:
        for name in ('profiles.json', 'sessions.json', 'codes.json'):
            data = _read(name, {}, base)
            if name == 'sessions.json':
                data = {k: v for k, v in data.items() if v['profile'] != who}
            else:
                data.pop(who, None)
            _write(name, data, base)
    return True


def public(profile):
    """What the player sees of their own profile (no internal keys)."""
    if not profile:
        return None
    return dict({k: profile.get(k) for k in ('name', 'role', 'year', 'course', 'dorm', 'clubs', 'socials', 'showSocials',
                                             'canBeAnswer', 'updated')}, consentVersion=_consented(profile))


# ---- what the game uses ---------------------------------------------------------------
def by_player(base=None):
    """player id -> profile, for leaderboard badges and group boards."""
    out = {}
    for profile in _read('profiles.json', {}, base).values():
        for pid in profile.get('players', []):
            out[pid] = profile
    return out


def _consented(profile):
    consent = profile.get('consent')
    return consent if isinstance(consent, int) and not isinstance(consent, bool) else 1  # True: saved under version 1


def badge(profile):
    """The line under a verified player's name on the leaderboard, e.g. "Course 6-3 · '27".
    Dorm and clubs show only in the profile opened by tapping the name."""
    if not profile:
        return None
    course = f"Course {profile['course']}" if profile.get('course') else ''
    year = f"'{str(profile['year'])[-2:]}" if profile.get('year') else ''
    return ' · '.join(p for p in (course, year) if p) or 'MIT'


def card(profile):
    """What anyone sees when they open this player from the leaderboard: what they agreed to show,
    and their links only if they chose to show them. Never the email, player ids or timestamps."""
    if not profile:
        return None
    shown = {'name': profile.get('name') or '', 'role': profile.get('role'), 'year': profile.get('year'),
             'course': profile.get('course') or ''}
    if _consented(profile) >= 2:
        shown.update(dorm=profile.get('dorm') or '', clubs=list(profile.get('clubs') or []))
    if profile.get('showSocials'):
        shown['socials'] = dict(profile.get('socials') or {})
    return shown


CLUB_MIN_PLAYERS = 3       # a club is counted only once this many different players list it (never who)
CLUB_MIN_PROFILES = 20     # and only once this many players have listed any clubs, so small numbers say nothing


def club_counts(base=None, min_players=None, min_profiles=None):
    """How many verified players list each club: an aggregate, never who. Only profiles saved under the
    consent that covers clubs count; spellings that differ only in case or punctuation are merged (the
    most common spelling is kept). Clubs fewer than min_players list are left out, and nothing is
    returned until min_profiles players have listed clubs."""
    import unicodedata
    min_players = CLUB_MIN_PLAYERS if min_players is None else min_players
    min_profiles = CLUB_MIN_PROFILES if min_profiles is None else min_profiles
    def key(club):
        value = unicodedata.normalize('NFKD', str(club).lower()).replace("'", '').replace('\u2019', '')
        return ' '.join(re.sub(r'[^a-z0-9+]+', ' ', value).split())
    counts, spellings, listing = {}, {}, 0
    for profile in _read('profiles.json', {}, base).values():
        if _consented(profile) < 2:
            continue
        clubs = {}
        for club in profile.get('clubs', []):
            if key(club):
                clubs.setdefault(key(club), club)
        listing += bool(clubs)
        for k, club in clubs.items():
            counts[k] = counts.get(k, 0) + 1
            spellings.setdefault(k, {})[club] = spellings.setdefault(k, {}).get(club, 0) + 1
    if listing < min_profiles:
        return {}
    return {max(spellings[k], key=lambda c: (spellings[k][c], c)): n for k, n in counts.items() if n >= min_players}


def answer_pool(base=None):
    """Players who ticked "I'm happy to be an answer in a future question" (and saved under the consent that
    shows dorm and clubs): what questions about players may use. The key is the profile's own opaque id
    (an HMAC, never the email). Deleting a profile removes the player from every pack built afterwards."""
    out = []
    for key, profile in _read('profiles.json', {}, base).items():
        if profile.get('canBeAnswer') is True and _consented(profile) >= 2 and (profile.get('name') or '').strip():
            out.append({'key': key[:16], 'name': profile['name'].strip(), 'role': profile.get('role'),
                        'year': profile.get('year'), 'course': profile.get('course') or '',
                        'dorm': profile.get('dorm') or '', 'clubs': list(profile.get('clubs') or [])})
    return out
