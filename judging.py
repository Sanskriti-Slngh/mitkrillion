#!/usr/bin/env python3
"""Background verification of typed answers, so play never waits for a model, Wikipedia or a web search.

At submit time game.answer() settles an answer only from what needs no network: the answer list, a verdict saved
earlier, the verifier's cache and the exact checks' cached data (judge.quick). Anything else is queued here and the
player is told at once that it is being checked; the round's clock keeps running and the player may keep guessing
or move on. Worker threads run the full judge (judge.decide: exact checks, our evidence, the web) and settle every
submission waiting on the answer (game.settle). A round scores its earliest valid submission by server time,
whatever order the checks finish in.

* One job per pack, question and typed text (normalized): identical answers from many players are checked once.
* Jobs and submissions are kept in SQLite (data/judge/jobs.sqlite): a restart loses nothing; running jobs are
  picked up again.
* Limits: WORKERS checks at a time; a job running longer than JOB_TIMEOUT seconds is tried again; at most
  PENDING_PER_ROUND pending answers per player per round and PENDING_PER_DAY per day; past the judge's daily
  spending cap (JUDGE_DAILY_DOLLARS) jobs wait instead of running.
* A failure (the judge or a search could not be reached) is never a verdict: the job is tried again later, with
  growing waits, and only after GIVE_UP_HOURS is it left "unresolved" (no points, but not called wrong; the owner
  sees it in the evening email).
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'judge' / 'jobs.sqlite'
WORKERS = 6                       # checks at a time (each mostly waits on the network)
JOB_TIMEOUT = 90                  # seconds before a running job counts as stuck and is tried again
RETRY_SECONDS = (15, 60, 300, 900)
GIVE_UP_HOURS = 36
DAILY_DOLLARS = 1.00              # JUDGE_DAILY_DOLLARS
PENDING_PER_ROUND = 6
PENDING_PER_DAY = 25
_LOCK = threading.Lock()
_WAKE = threading.Condition()     # new work: every idle worker wakes (not just the first)
_STOP = threading.Event()
_PACKS = {}                       # pack id -> pack, for the workers (else read from disk by date)
_THREADS = []
_LOCAL = threading.local()


def connect():
    path = Path(DB)
    cached = getattr(_LOCAL, 'db', None)
    if cached and cached[0] == str(path):
        return cached[1]
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY, pack_id TEXT, pack_date TEXT, qindex INTEGER, text TEXT,
            stats_dir TEXT, status TEXT, attempts INTEGER DEFAULT 0, next_try REAL, started REAL, created REAL,
            finished REAL, verdict TEXT, path TEXT);
        CREATE TABLE IF NOT EXISTS subs (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, pack_id TEXT, pack_date TEXT,
            player TEXT, qindex INTEGER, text TEXT, at REAL, stats_dir TEXT);
        CREATE INDEX IF NOT EXISTS subs_key ON subs (key);
        CREATE INDEX IF NOT EXISTS jobs_due ON jobs (status, next_try);
    ''')
    _LOCAL.db = (str(path), db)
    return db


def job_key(pack, index, text):
    import judge
    return f"{pack['id']}:{index}:{judge.normalize(text)}"


def pending_count(pack, player, index=None):
    db = connect()
    sql = 'SELECT COUNT(*) FROM subs s JOIN jobs j ON s.key = j.key WHERE s.pack_id=? AND s.player=? AND j.status IN ("queued", "running")'
    args = [pack['id'], player]
    if index is not None:
        sql += ' AND s.qindex=?'
        args.append(index)
    return db.execute(sql, args).fetchone()[0]


def enqueue(pack, index, text, player, at, stats_dir=None):
    """Queue a check of this typed answer for this player (one job per answer, shared by every player who types
    it). Returns the job key."""
    key = job_key(pack, index, text)
    _PACKS[pack['id']] = pack
    with _LOCK:
        db = connect()
        # A check that gave up earlier is tried again for a new player (a failure is never a verdict).
        db.execute('UPDATE jobs SET status="queued", attempts=0, next_try=0, created=? WHERE key=? AND status="failed"',
                   (time.time(), key))
        db.execute('INSERT OR IGNORE INTO jobs (key, pack_id, pack_date, qindex, text, stats_dir, status, next_try, created) '
                   'VALUES (?,?,?,?,?,?,?,?,?)', (key, pack['id'], pack['date'], index, str(text)[:100],
                                                  str(stats_dir) if stats_dir else None, 'queued', 0.0, time.time()))
        db.execute('INSERT INTO subs (key, pack_id, pack_date, player, qindex, text, at, stats_dir) VALUES (?,?,?,?,?,?,?,?)',
                   (key, pack['id'], pack['date'], player, index, str(text)[:100], at, str(stats_dir) if stats_dir else None))
        db.commit()
    with _WAKE:
        _WAKE.notify_all()
    return key


def outcome(key):
    """None while the job is waiting or running; else {"status": "done", "verdict": {...}} or {"status": "failed"}."""
    row = connect().execute('SELECT status, verdict FROM jobs WHERE key=?', (key,)).fetchone()
    if not row or row[0] in ('queued', 'running'):
        return None
    return {'status': row[0], 'verdict': json.loads(row[1]) if row[1] else None}


def _pack(pack_id, date):
    if pack_id in _PACKS:
        return _PACKS[pack_id]
    import generate_daily as gen
    pack = json.loads((gen.PACKS / f'{date}.json').read_text(encoding='utf-8'))
    if pack['id'] != pack_id:
        raise ValueError(f'pack {pack_id} is gone')
    _PACKS[pack_id] = pack
    return pack


def _over_budget():
    import mailer
    import propose_questions as pq
    try:
        cap = float(mailer.env().get('JUDGE_DAILY_DOLLARS') or DAILY_DOLLARS)
    except ValueError:
        cap = DAILY_DOLLARS
    return pq.spent_on('judge') >= cap


def _claim(now=None):
    """The next job that is due (or stuck), marked running; or None."""
    now = now or time.time()
    with _LOCK:
        db = connect()
        row = db.execute('SELECT key, pack_id, pack_date, qindex, text, stats_dir, attempts, created FROM jobs '
                         'WHERE (status="queued" AND next_try<=?) OR (status="running" AND started<?) '
                         'ORDER BY created LIMIT 1', (now, now - JOB_TIMEOUT)).fetchone()
        if row:
            db.execute('UPDATE jobs SET status="running", started=? WHERE key=?', (now, row[0]))
            db.commit()
        return row


def run_one(now=None, log=print):
    """Check one due job and settle every submission waiting on it. Returns the job key, or None if none was due."""
    import answer_stats
    import game
    import judge
    job = _claim(now)
    if not job:
        return None
    key, pack_id, date, index, text, stats_dir, attempts, created = job
    db = connect()
    if _over_budget():                       # past the day's cap: wait, never reject
        db.execute('UPDATE jobs SET status="queued", next_try=? WHERE key=?', (time.time() + 600, key))
        db.commit()
        return key
    began = time.time()
    try:
        pack = _pack(pack_id, date)
        verdict = judge.decide(pack, index, text, stats_dir=stats_dir)
    except Exception as exc:  # noqa: BLE001 - a crash is a failure, not a verdict
        verdict, pack = {'kind': 'none', 'reason': f'judge unavailable: {type(exc).__name__}: {exc}', 'path': 'unavailable'}, None
    path = verdict.get('path', 'local')
    if path == 'unavailable':
        attempts += 1
        if time.time() - created > GIVE_UP_HOURS * 3600 or pack is None:
            db.execute('UPDATE jobs SET status="failed", attempts=?, finished=?, path=? WHERE key=?', (attempts, time.time(), path, key))
        else:
            wait = RETRY_SECONDS[min(attempts - 1, len(RETRY_SECONDS) - 1)]
            if 'cap reached' in str(verdict.get('basis', '')):     # the day's search allowance is spent: tomorrow
                import datetime as dt
                tomorrow = dt.datetime.combine(dt.date.today() + dt.timedelta(days=1), dt.time(0, 5))
                wait = max(wait, int(tomorrow.timestamp() - time.time()))
            db.execute('UPDATE jobs SET status="queued", attempts=?, next_try=? WHERE key=?', (attempts, time.time() + wait, key))
            db.commit()
            log(f'Check of {text!r} failed ({verdict.get("reason", "")[:80]}); trying again in {wait} s')
            return key
    else:
        kept = {k: v for k, v in verdict.items() if k != 'row'}
        db.execute('UPDATE jobs SET status="done", finished=?, verdict=?, path=? WHERE key=?',
                   (time.time(), json.dumps(kept, ensure_ascii=False), path, key))
    db.commit()
    if pack is None:                          # the pack is gone (an old or test pack): nobody to settle
        log(f'Check of {text!r} dropped: its pack {pack_id} ({date}) is not available')
        return key
    answer_stats.judge_event(pack, path, time.time() - began, stats_dir, kind='verify', **(verdict.get('timing') or {}))
    for player, sub_stats, sub_date in db.execute('SELECT DISTINCT player, stats_dir, pack_date FROM subs WHERE key=?', (key,)).fetchall():
        try:
            game.settle(_pack(pack_id, sub_date), player, sub_stats)
        except Exception as exc:  # noqa: BLE001 - settled again on the player's next request
            log(f'Could not settle {player}: {type(exc).__name__}: {exc}')
    return key


def drain(log=lambda m: None, limit=1000):
    """Run every due job in this thread (tests and scripts). Returns how many ran."""
    n = 0
    while n < limit and run_one(log=log):
        n += 1
    return n


def _worker(log):
    while not _STOP.is_set():
        try:
            if run_one(log=log):
                continue
        except Exception as exc:  # noqa: BLE001 - keep the worker alive
            log(f'Answer check worker: {type(exc).__name__}: {exc}')
        with _WAKE:
            _WAKE.wait(2.0)


def warm():
    """Load what checks and submit-time lookups need (the passage index and embedding model, the spelling
    dictionary), so the first players do not pay for it. The server runs this in the background at start."""
    try:
        import judge
        import retrieval
        import verifier
        retrieval.hybrid('MIT dorm', 1)
        verifier.corpus_tier('MIT')
        judge._english()                     # the spelling dictionary (about a second to load)
        import preflight
        preflight.classify({'prompt': 'Name an MIT dorm.', 'answers': []}, 'qwe')   # the answer bank and index, once
    except Exception:  # noqa: BLE001 - only slower without it
        pass


def recover():
    """Checks that were running when the server stopped are queued again. Returns how many."""
    with _LOCK:
        db = connect()
        stuck = db.execute('UPDATE jobs SET status="queued", next_try=0 WHERE status="running"').rowcount
        db.commit()
    return stuck


def start(log=print):
    """Start the worker threads (the server calls this once). Jobs left from before a restart run first."""
    if _THREADS:
        return
    stuck = recover()
    if stuck:
        log(f'Answer checks: {stuck} interrupted checks queued again')
    for n in range(WORKERS):
        thread = threading.Thread(target=_worker, args=(log,), daemon=True, name=f'answer-check-{n}')
        thread.start()
        _THREADS.append(thread)


def failed(day):
    """[(question index, typed text, pack id)] of a day's checks that kept failing (no points; not called wrong)."""
    return connect().execute('SELECT qindex, text, pack_id FROM jobs WHERE pack_date=? AND status="failed"', (day,)).fetchall()


def stats():
    db = connect()
    return dict(db.execute('SELECT status, COUNT(*) FROM jobs GROUP BY status').fetchall())
