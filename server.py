#!/usr/bin/env python3
"""Local single-instance server that freezes one daily pack for all players."""
from __future__ import annotations
import datetime as dt
import hashlib
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import html
import json
import urllib.parse
import random
import threading
from zoneinfo import ZoneInfo

import answer_stats
import community
import game
import judge
import mailer
import ratelimit
import profiles
import generate_daily as gen

LOCK = threading.Lock()
# Player answer logs, community data and the fetch cache are never served.
PUBLIC_FILES = ('index.html', 'privacy.html', 'app.js', 'sounds.js', 'styles.css')  # plus everything under assets/
PRIVATE_DIRS = ('data/stats', 'data/community', 'data/cache', 'data/drafts', 'data/drafts-v2', 'data/proposals', 'data/corpus', 'data/profiles', 'tests', '.git', '__pycache__')
ROOT = gen.ROOT
LIMITS = ratelimit.Limiter()
TRUST_PROXY = profiles._env().get('TRUST_PROXY') == '1'


def starter_pack(day):
    bank = json.loads((ROOT / 'data' / 'seed-questions.json').read_text(encoding='utf-8'))
    rng = random.Random('mitkrillion-starter-v2-' + day.isoformat())
    questions = rng.sample(bank, 7)
    digest = hashlib.sha256(json.dumps(questions, sort_keys=True).encode()).hexdigest()[:16]
    pack = {'date': day.isoformat(), 'id': 'starter-' + digest, 'kind': 'starter', 'questions': questions,
            'reason': 'Web sources were unavailable when this day was prepared.'}
    gen.validate_pack(pack, day)
    return pack


def get_pack(day):
    target = gen.PACKS / (day.isoformat() + '.json')
    with LOCK:
        if target.exists():
            pack = json.loads(target.read_text(encoding='utf-8'))
            gen.validate_pack(pack, day)
            return pack
        try:
            pack = gen.build_pack(day)
            try:
                gen.write_pack(pack, day)
            except FileExistsError:  # the background job published it first
                return json.loads(target.read_text(encoding='utf-8'))
            print(f'Published web-sourced pack for {day}', flush=True)
            return pack
        except (OSError, ValueError, KeyError, AssertionError, RuntimeError) as exc:
            # Persist the fallback as well: all clients of this server get one immutable pack.
            print(f'Web generation failed for {day}: {exc}; using starter pack', flush=True)
            pack = starter_pack(day)
            gen.PACKS.mkdir(parents=True, exist_ok=True)
            try:
                with target.open('x', encoding='utf-8') as file:
                    json.dump(pack, file, ensure_ascii=False, indent=2)
            except FileExistsError:
                return json.loads(target.read_text(encoding='utf-8'))
            return pack


def today():
    return dt.datetime.now(ZoneInfo('America/New_York')).date()


_JUDGE_SRC = []


def judge_sources():
    """Cached web sources for the answer judge's evidence (the question's source page)."""
    if not _JUDGE_SRC:
        from sources import Sources
        _JUDGE_SRC.append(Sources())
    return _JUDGE_SRC[0]


def game_action(body, action, day=None, stats_dir=None, allow=lambda rule: True):
    """/api/round/start, /api/round/answer and /api/round/next (move on while answers are checked): the server
    times each round and checks each answer.
    Returns (status, json)."""
    try:
        data = json.loads(body)
        day = day or today()
        if data.get('date') != day.isoformat():
            return 409, {'ok': False, 'message': 'A new day has started. Reload for today’s questions.'}
        pack = get_pack(day)
        if pack['id'] != data.get('packId'):
            return 409, {'ok': False, 'message': 'Today’s questions changed. Reload the page.'}
        player, index = data.get('playerId'), data.get('index')
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(pack['questions']):
            return 400, {'ok': False, 'message': 'Reload the page to continue.'}
        if action == 'start':
            if index == 0 and not game.started_today(pack, player, stats_dir) and not allow('new-game'):
                return 429, {'ok': False, 'message': 'Too many new games from this network today.'}
            if not allow('round'):
                return 429, {'ok': False, 'message': 'Slow down a little, then try again.'}
            return 200, dict(game.start_round(pack, player, index, stats_dir), ok=True)
        if not allow('answer'):
            return 429, {'ok': False, 'message': 'Slow down a little, then try again.'}
        if action == 'next':
            return 200, dict(game.move_on(pack, player, index, stats_dir), ok=True)
        return 200, dict(game.answer(pack, player, index, data.get('text'), name=data.get('name'),
                                     timed_out=data.get('timedOut') is True, stats_dir=stats_dir, src=judge_sources()), ok=True)
    except game.GameError as exc:
        return exc.status, {'ok': False, 'message': str(exc)}
    except (ValueError, TypeError, KeyError, AttributeError):
        return 400, {'ok': False, 'message': 'Could not read that. Reload the page.'}


def community_action(body, action, day=None, stats_dir=None, community_dir=None):
    """Suggest an answer or vote on one, for players who finished today's pack. Returns (status, json)."""
    try:
        data = json.loads(body)
        day = day or today()
        if data.get('date') != day.isoformat():
            return 409, {'ok': False, 'message': 'A new day has started. Reload for today’s questions.'}
        pack = get_pack(day)
        player = data.get('playerId')
        if pack['id'] != data.get('packId'):
            return 409, {'ok': False, 'message': 'Today’s questions changed. Reload the page.'}
        if not answer_stats.has_finished(pack, player, stats_dir):
            return 403, {'ok': False, 'message': 'Finish today’s game to suggest and vote.'}
        index = data.get('index')
        if action == 'suggest':
            ok, message = community.suggest(pack, index, player, data.get('text'), community_dir)
        else:
            ok, message = community.vote(pack, index, player, str(data.get('id', '')), data.get('vote'), community_dir)
        return (200 if ok else 422), dict(community.view(pack, index, player, community_dir), ok=ok, message=message)
    except (ValueError, TypeError, KeyError, AttributeError):
        return 400, {'ok': False, 'message': 'Could not save that.'}


_OPTIONS = {}


def profile_options():
    """Choices for the profile form: courses, living groups and clubs from the game's own sources."""
    if not _OPTIONS:
        import families
        from sources import Sources
        src = Sources()
        options = {'courses': [f'{c} ({n})' for c, n in families.COURSE_NAMES.items()], 'dorms': [], 'clubs': []}
        try:
            options['dorms'] = [name for name, _ in src.residences()]
            _, types = src.club_filters()
            fsilg = next((tid for tid, name in types.items() if name == 'FSILG'), None)
            if fsilg:
                options['dorms'] += [name for _, name, _ in src.clubs(group_type=fsilg)[1]]
            categories, _ = src.club_filters()
            clubs = {}
            for cid in categories:
                for _, name, _ in src.clubs(category=cid)[1]:
                    clubs[name] = True
            options['clubs'] = sorted(clubs)
        except (OSError, ValueError, KeyError) as exc:
            print(f'Profile options incomplete: {exc}', flush=True)
        options['roles'] = list(profiles.ROLES)
        _OPTIONS.update(options)
    return _OPTIONS


def profile_action(method, path, body, token, base=None):
    """/api/profile/start, /api/profile/verify and /api/profile (GET, POST, DELETE). Returns (status, json)."""
    try:
        data = json.loads(body) if body else {}
        if path == '/api/profile/start':
            email = profiles.start(data.get('email'), base)
            if not profiles.email_configured():
                return 200, {'ok': True, 'message': 'Email is not set up on this server yet: the 6-digit code was '
                                                    'printed in the server terminal. It expires in 15 minutes.'}
            return 200, {'ok': True, 'message': f'We sent a 6-digit code to {email}. It expires in 15 minutes.'}
        if path == '/api/profile/verify':
            new_token, profile = profiles.verify(data.get('email'), data.get('code'), data.get('playerId'), base)
            return 200, {'ok': True, 'token': new_token, 'profile': profile}
        if method == 'GET':
            return 200, {'ok': True, 'profile': profiles.get(token, base)}
        if method == 'DELETE':
            profiles.delete(token, base)
            return 200, {'ok': True, 'message': 'Deleted. Everything you added is gone.'}
        return 200, {'ok': True, 'profile': profiles.save(token, data.get('profile') or {}, data.get('playerId'), base),
                     'message': 'Saved.'}
    except profiles.ProfileError as exc:
        return 422, {'ok': False, 'message': str(exc)}
    except (OSError, smtplib_errors()) as exc:
        print(f'Profile email failed: {exc}', flush=True)
        return 503, {'ok': False, 'message': 'Could not send the email right now. Try again in a minute.'}
    except (ValueError, TypeError, KeyError, AttributeError):
        return 400, {'ok': False, 'message': 'Could not save that.'}


def smtplib_errors():
    import smtplib
    return smtplib.SMTPException


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def translate_path(self, path):
        """Serve only the page's own files and assets/: never .env, keys, player data, packs (tomorrow's
        answers), caches, tests or source code. Everything else is a 404."""
        resolved = Path(super().translate_path(path)).resolve()
        if resolved == ROOT:
            resolved = ROOT / 'index.html'
        public = resolved.is_file() and (resolved.parent == ROOT and resolved.name in PUBLIC_FILES
                                         or (ROOT / 'assets') in resolved.parents)
        private = any(resolved == ROOT / p or (ROOT / p) in resolved.parents for p in PRIVATE_DIRS)
        if not public or private or resolved.name.startswith('.'):
            return str(ROOT / '__not_found__')
        return str(resolved)

    def send_json(self, value, status=200):
        payload = json.dumps(value, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def address(self):
        """The visitor's address. Behind a reverse proxy (TRUST_PROXY=1 in .env), the address the proxy saw."""
        if TRUST_PROXY:
            forwarded = [a.strip() for a in (self.headers.get('X-Forwarded-For') or '').split(',') if a.strip()]
            if forwarded:
                return forwarded[-1]
        return self.client_address[0]

    def allow(self, rule):
        return LIMITS.allow(rule, self.address())

    def limited(self, path):
        """Count an /api request against the general limit; answer 429 if it is over."""
        if path.startswith('/api/') and not self.allow('api'):
            self.send_json({'ok': False, 'message': 'Too many requests. Wait a minute and try again.'}, 429)
            return True
        return False

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if self.limited(path):
            return
        if path == '/api/scores':  # today's score distribution, for the results page
            try:
                self.send_json(answer_stats.score_distribution(get_pack(today())))
            except (OSError, ValueError, KeyError) as exc:
                print(f'Cannot serve scores: {exc}', flush=True)
                self.send_error(503, 'Scores unavailable')
            return
        if path == '/api/suggestions':  # ?index=<question>&player=<id>
            query = urllib.parse.parse_qs(self.path.split('?', 1)[1] if '?' in self.path else '')
            try:
                index = int((query.get('index') or ['-1'])[0])
                self.send_json(community.view(get_pack(today()), index, (query.get('player') or [None])[0]))
            except (OSError, ValueError, KeyError):
                self.send_json({'index': None, 'minUpvotes': community.MIN_UPVOTES, 'suggestions': []})
            return
        if path in ('/api/profile', '/api/profile/options'):
            if path == '/api/profile/options':
                self.send_json(profile_options())
            else:
                status, payload = profile_action('GET', path, '', self.bearer())
                self.send_json(payload, status)
            return
        if path == '/api/leaderboard':  # today's leaderboard; ?player=<id> adds that player's own row
            query = urllib.parse.parse_qs(self.path.split('?', 1)[1] if '?' in self.path else '')
            try:
                verified = profiles.by_player()
                self.send_json(answer_stats.leaderboard(get_pack(today()), player_id=(query.get('player') or [None])[0],
                                                        badges={pid: profiles.badge(p) for pid, p in verified.items()},
                                                        cards={pid: profiles.card(p) for pid, p in verified.items()}))
            except (OSError, ValueError, KeyError) as exc:
                print(f'Cannot serve leaderboard: {exc}', flush=True)
                self.send_error(503, 'Leaderboard unavailable')
            return
        if path in ('/api/daily', '/api/game', '/api/answers'):
            query = urllib.parse.parse_qs(self.path.split('?', 1)[1] if '?' in self.path else '')
            player = (query.get('player') or [None])[0]
            try:
                pack = get_pack(today())
                if path == '/api/daily':      # no prompts and no answers before play
                    self.send_json(game.public_pack(pack))
                elif path == '/api/game':
                    self.send_json(dict(game.state(pack, player), packId=pack['id'], ok=True))
                elif game.finished(pack, player):
                    # The answer lists once this player's game is over, with the answers the judge accepted today.
                    extra = judge.also_accepted(pack)
                    self.send_json(dict(pack, questions=[dict(q, alsoAccepted=extra.get(i, []))
                                                         for i, q in enumerate(pack['questions'])]))
                else:
                    self.send_json({'ok': False, 'message': 'Finish today’s game to see the answers.'}, 403)
            except game.GameError as exc:
                self.send_json({'ok': False, 'message': str(exc)}, exc.status)
            except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                print(f'Cannot serve {path}: {exc}', flush=True)
                self.send_json({'ok': False, 'message': 'The game server is having trouble. Try again in a minute.'}, 503)
            return
        if path in ('/privacy', '/privacy.html'):
            self.send_privacy()
            return
        super().do_GET()

    def send_privacy(self):
        """The privacy page, with the contact address from PRIVACY_CONTACT in .env (if set)."""
        contact = mailer.env().get('PRIVACY_CONTACT', '').strip()
        line = (f'email <a href="mailto:{html.escape(contact, quote=True)}">{html.escape(contact)}</a> with the name you played under.'
                if contact else 'ask the person who runs the game.')
        payload = (ROOT / 'privacy.html').read_text(encoding='utf-8').replace('{{CONTACT}}', line).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def bearer(self):
        header = self.headers.get('Authorization') or ''
        return header[7:].strip() if header.startswith('Bearer ') else None

    def read_body(self):
        length = int(self.headers.get('Content-Length') or 0)
        if not 0 <= length <= 4096:
            raise ValueError('too large')
        return self.rfile.read(length).decode('utf-8', errors='replace') if length else ''

    def do_DELETE(self):
        if self.path.split('?', 1)[0] != '/api/profile':
            self.send_error(404)
            return
        if self.limited('/api/profile') or not self.allow('profile'):
            self.send_json({'ok': False, 'message': 'Too many changes. Try again later.'}, 429)
            return
        status, payload = profile_action('DELETE', '/api/profile', '', self.bearer())
        self.send_json(payload, status)

    POST_RULES = {'/api/profile': 'profile', '/api/profile/start': 'code-email', '/api/profile/verify': 'code-check',
                  '/api/suggest': 'suggest', '/api/vote': 'vote'}

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if path not in self.POST_RULES and path not in ('/api/round/start', '/api/round/answer', '/api/round/next'):
            self.send_error(404)
            return
        if self.limited(path):
            return
        try:
            body = self.read_body()
        except ValueError:
            self.send_json({'ok': False, 'message': 'That is too long.'}, 413)
            return
        if path in ('/api/round/start', '/api/round/answer', '/api/round/next'):
            status, payload = game_action(body, path.rsplit('/', 1)[1], allow=self.allow)
            self.send_json(payload, status)
            return
        if not self.allow(self.POST_RULES[path]):
            message = ('Too many codes asked for. Try again in an hour.' if path == '/api/profile/start'
                       else 'Too many requests. Try again later.')
            self.send_json({'ok': False, 'message': message}, 429)
            return
        if path.startswith('/api/profile'):
            status, payload = profile_action('POST', path, body, self.bearer())
        else:
            status, payload = community_action(body, path.rsplit('/', 1)[1])
        self.send_json(payload, status)


def prepare_ahead(stop=None, interval=1800):
    """Every 30 minutes: today's pack, the 11-day question supply, tomorrow's pack and its preview email,
    with an URGENT email to the owner if any of it fails (see ops.py)."""
    import ops
    stop = stop or threading.Event()
    while not stop.is_set():
        ops.run(dt.datetime.now(ZoneInfo('America/New_York')), get_pack, log=lambda m: print(m, flush=True))
        stop.wait(interval)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    print(f'MIT Krillion: http://{args.host}:{args.port}', flush=True)
    threading.Thread(target=prepare_ahead, daemon=True).start()
    if judge.enabled():
        import judging
        import verifier
        judge.load_corpus_in_background()
        judging.start(log=lambda m: print(m, flush=True))   # answers not on the lists are checked in the background
        threading.Thread(target=judging.warm, daemon=True).start()
        print(f'Answer judge: {verifier.model() + " (search-first)" if verifier.enabled() else "Liquid " + judge.model()}, '
              f'{judging.WORKERS} background checks at a time', flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
