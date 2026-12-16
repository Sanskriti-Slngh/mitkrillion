#!/usr/bin/env python3
"""What the game knows about MIT student life, built up over time from the passage index (retrieval.py).

* Clusters: k-means over passage embeddings gives broad topics (dorm life, late-night food, hacking, ...), each
  labelled by an LLM from its most central passages, with subtopics. Centroids are kept, so new passages join an
  existing cluster and cluster ids stay stable across refreshes.
* Entities and relations: an LLM reads passages in batches and records facts the text states ("Banana Lounge"
  used_for "studying"), each tied to the passage that supports it. Names must appear in that passage; nothing is
  inferred. One mention is an observation, not a permanent property: support counts distinct documents.
* Verified answers from discovery and from players (judge-accepted answers) are recorded as supported facts.

Extraction is incremental: each run reads passages not read before, from clusters explored least, so knowledge
grows steadily across months without re-reading anything.

Storage: data/index/knowledge.sqlite (not served, not in git).

    python3 knowledge.py --cluster          # (re)build topic clusters from the embeddings
    python3 knowledge.py --extract 200      # read 200 more passages
    python3 knowledge.py --stats
"""
from __future__ import annotations

import json
from pathlib import Path
import random
import re
import sqlite3
import sys
import time

import retrieval

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'data' / 'index' / 'knowledge.sqlite'
CLUSTERS = 48
CENTROIDS = ROOT / 'data' / 'index' / 'centroids.npy'
EXTRACT_BATCH = 8           # passages per extraction request
TYPES = ('dorm', 'living group', 'building', 'place on campus', 'place near MIT', 'restaurant or cafe', 'food',
         'club or student group', 'class', 'department or program', 'event', 'tradition', 'hack', 'competition',
         'person', 'software or website', 'publication', 'sport or team', 'slang', 'activity', 'organization', 'other')


def connect(path=None):
    path = Path(path or DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60, check_same_thread=False)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS entities (id INTEGER PRIMARY KEY, key TEXT UNIQUE, name TEXT, type TEXT,
                                             aliases TEXT DEFAULT '[]', external TEXT DEFAULT '{}', first_seen TEXT);
        CREATE TABLE IF NOT EXISTS observations (id INTEGER PRIMARY KEY, entity_id INTEGER, predicate TEXT, object TEXT,
                                                 object_key TEXT, passage_id INTEGER, doc_key TEXT, status TEXT,
                                                 confidence REAL, origin TEXT, seen TEXT,
                                                 UNIQUE(entity_id, predicate, object_key, passage_id));
        CREATE INDEX IF NOT EXISTS obs_pred ON observations(predicate, object_key);
        CREATE INDEX IF NOT EXISTS obs_entity ON observations(entity_id);
        CREATE TABLE IF NOT EXISTS clusters (id INTEGER PRIMARY KEY, label TEXT, subtopics TEXT DEFAULT '[]', size INTEGER,
                                             representative TEXT DEFAULT '[]', explored INTEGER DEFAULT 0,
                                             last_explored TEXT, version INTEGER, relevant INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS passage_cluster (passage_id INTEGER PRIMARY KEY, cluster_id INTEGER, distance REAL);
        CREATE INDEX IF NOT EXISTS pc_cluster ON passage_cluster(cluster_id);
        CREATE TABLE IF NOT EXISTS extracted (passage_id INTEGER PRIMARY KEY, at TEXT, facts INTEGER);
    ''')
    return db


def normalize(value):
    import judge
    return judge.normalize(value)


def entity_key(name):
    """Equivalent spellings share a key: case, punctuation, a leading "the"/"MIT", a trailing possessive."""
    key = normalize(name)
    key = re.sub(r'^(?:the|mit) ', '', key)
    key = re.sub(r'(?<=\w) s$', '', key)        # "Toscanini's" -> "toscanini"
    return key.strip()


def upsert_entity(db, name, etype):
    key = entity_key(name)
    if len(key) < 2:
        return None
    row = db.execute('SELECT id, aliases FROM entities WHERE key=?', (key,)).fetchone()
    if row:
        aliases = json.loads(row[1])
        if name not in aliases:
            db.execute('UPDATE entities SET aliases=? WHERE id=?', (json.dumps((aliases + [name])[:12]), row[0]))
        return row[0]
    cur = db.execute('INSERT INTO entities (key, name, type, aliases, first_seen) VALUES (?,?,?,?,?)',
                     (key, name, etype if etype in TYPES else 'other', json.dumps([name]), time.strftime('%Y-%m-%d')))
    return cur.lastrowid


def observe(db, name, etype, predicate, obj, passage_id=None, doc_key='', status='observed', confidence=None, origin='extraction'):
    """Record one fact about an entity, tied to the passage that states it."""
    eid = upsert_entity(db, name, etype)
    predicate = re.sub(r'[^a-z_]', '', str(predicate).lower().replace(' ', '_'))[:40]
    if not eid or not predicate or (origin == 'extraction' and predicate not in PREDICATES):
        return None
    obj = str(obj or '').strip()[:120]
    db.execute('INSERT OR IGNORE INTO observations (entity_id, predicate, object, object_key, passage_id, doc_key, status, '
               'confidence, origin, seen) VALUES (?,?,?,?,?,?,?,?,?,?)',
               (eid, predicate, obj, entity_key(obj) if obj else '', passage_id, doc_key, status, confidence, origin,
                time.strftime('%Y-%m-%d')))
    return eid


# ---- clusters -------------------------------------------------------------------------------------------
def kmeans(matrix, k, iterations=25, seed=0, sample=40000):
    """Plain k-means (cosine, on normalised vectors), fitted on a sample, k-means++ start."""
    import numpy as np
    rng = np.random.default_rng(seed)
    data = matrix[rng.choice(len(matrix), min(sample, len(matrix)), replace=False)]
    centroids = [data[rng.integers(len(data))]]
    for _ in range(k - 1):
        d = np.clip(1 - np.max(data @ np.array(centroids).T, axis=1), 0, None)   # rounding can make it -1e-7
        centroids.append(data[rng.choice(len(data), p=d / d.sum())])
    centroids = np.array(centroids)
    for _ in range(iterations):
        assign = np.argmax(data @ centroids.T, axis=1)
        for c in range(k):
            members = data[assign == c]
            if len(members):
                v = members.mean(axis=0)
                centroids[c] = v / max(np.linalg.norm(v), 1e-9)
    return centroids


def assign_clusters(db=None, pdb=None, log=print):
    """Put every embedded passage without a cluster into its nearest cluster (new passages after a refresh)."""
    import numpy as np
    db, pdb = db or connect(), pdb or retrieval.connect()
    if not CENTROIDS.exists():
        return 0
    centroids = np.load(CENTROIDS)
    matrix, rows = retrieval._vectors(pdb)
    done = {pid for (pid,) in db.execute('SELECT passage_id FROM passage_cluster')}
    todo = [i for i, pid in enumerate(rows) if pid >= 0 and int(pid) not in done]
    for start in range(0, len(todo), 20000):
        part = todo[start:start + 20000]
        sims = np.asarray(matrix[part]) @ centroids.T
        best = sims.argmax(axis=1)
        db.executemany('INSERT OR REPLACE INTO passage_cluster VALUES (?,?,?)',
                       [(int(rows[i]), int(c), float(1 - sims[j, c])) for j, (i, c) in enumerate(zip(part, best))])
    for (cid, size) in db.execute('SELECT cluster_id, COUNT(*) FROM passage_cluster GROUP BY cluster_id').fetchall():
        db.execute('UPDATE clusters SET size=? WHERE id=?', (size, cid))
    db.commit()
    log(f'Assigned {len(todo)} passages to clusters')
    return len(todo)


LABEL = ('Below are passages that MIT students wrote (admissions blogs, The Tech, How to Get Around MIT), grouped '
         'because they are about similar things. For each group give a short label for what it is about as MIT '
         'student life (e.g. "late-night food", "dorm rush and REX", "6.009 and intro CS") and 3-6 subtopics it '
         'covers. Base them only on the passages.')


def build_clusters(k=CLUSTERS, db=None, pdb=None, log=print, label=True):
    """Cluster all passage embeddings, keep the centroids, and label each cluster (one LLM request per 6)."""
    import numpy as np
    import propose_questions as pq
    db, pdb = db or connect(), pdb or retrieval.connect()
    matrix, rows = retrieval._vectors(pdb)
    centroids = kmeans(np.asarray(matrix), k)
    np.save(CENTROIDS, centroids)
    version = int(time.time())
    db.execute('DELETE FROM passage_cluster')
    db.execute('DELETE FROM clusters')
    for c in range(k):
        db.execute('INSERT INTO clusters (id, size, version) VALUES (?,?,?)', (c, 0, version))
    db.commit()
    assign_clusters(db, pdb, log)
    for (cid,) in db.execute('SELECT id FROM clusters').fetchall():
        central = [p for (p,) in db.execute('SELECT passage_id FROM passage_cluster WHERE cluster_id=? ORDER BY distance LIMIT 8', (cid,))]
        db.execute('UPDATE clusters SET representative=? WHERE id=?', (json.dumps(central), cid))
    db.commit()
    if label:
        label_clusters(db, pdb, log)
        mark_relevance(db, log)
    return k


def label_clusters(db=None, pdb=None, log=print, per_request=6):
    import propose_questions as pq
    db, pdb = db or connect(), pdb or retrieval.connect()
    todo = db.execute('SELECT id, representative FROM clusters WHERE label IS NULL ORDER BY id').fetchall()
    for start in range(0, len(todo), per_request):
        part = todo[start:start + per_request]
        listing = '\n\n'.join(f'Group {cid}:\n' + '\n'.join(f'- {p["text"][:400]}' for p in retrieval.passages(json.loads(rep)[:6], pdb))
                              for cid, rep in part)
        try:
            reply = pq.ask([{'role': 'system', 'content': 'Reply with JSON only.'},
                            {'role': 'user', 'content': LABEL + '\n\n' + listing +
                             '\n\nJSON: {"groups": [{"group": 0, "label": "...", "subtopics": ["..."]}]}'}])
        except OSError as exc:
            log(f'Cluster labels stopped: {exc}')
            break
        for g in reply.get('groups', []) if isinstance(reply, dict) else []:
            if isinstance(g, dict) and str(g.get('group', '')).isdigit():
                db.execute('UPDATE clusters SET label=?, subtopics=? WHERE id=?',
                           (str(g.get('label', ''))[:80], json.dumps([str(s)[:60] for s in g.get('subtopics', [])][:6]), int(g['group'])))
        db.commit()
    log(f'Labelled {db.execute("SELECT COUNT(*) FROM clusters WHERE label IS NOT NULL").fetchone()[0]} clusters')


RELEVANCE = ('These are topic clusters of writing from MIT student sources (admissions blogs, The Tech newspaper, How to '
             'Get Around MIT). For a trivia game about MIT student life, Cambridge and Boston as MIT students live it, '
             'which clusters are relevant and which are not? Be inclusive: anything MIT students do, make or '
             'experience is relevant (campus, classes, dorms, clubs, food, events, traditions, MIT sports, hackathons, '
             'research groups, arts and music at MIT, admissions and student life, local places). Not relevant: '
             'national or world news, political opinion, reviews of outside films or books, weather, finance, '
             'professional sports.')


def mark_relevance(db=None, log=print):
    """One LLM request: which topic clusters are about MIT student life (the others are not read or asked about)."""
    import propose_questions as pq
    db = db or connect()
    rows = db.execute('SELECT id, label, subtopics FROM clusters ORDER BY id').fetchall()
    listing = '\n'.join(f'{cid}. {label} ({", ".join(json.loads(subs)[:4])})' for cid, label, subs in rows)
    reply = pq.ask([{'role': 'system', 'content': 'Reply with JSON only.'},
                    {'role': 'user', 'content': RELEVANCE + '\n\n' + listing + '\n\nJSON: {"relevant": [ids], "not_relevant": [ids]}'}])
    off = {int(i) for i in (reply.get('not_relevant') or []) if str(i).isdigit()} if isinstance(reply, dict) else set()
    for cid, *_ in rows:
        db.execute('UPDATE clusters SET relevant=? WHERE id=?', (0 if cid in off else 1, cid))
    db.commit()
    log(f'{len(rows) - len(off)} of {len(rows)} clusters are about MIT student life')
    return off


# ---- extraction -----------------------------------------------------------------------------------------
PREDICATES = ('is_a', 'located_in', 'near', 'part_of', 'member_of', 'used_for', 'hosts', 'serves', 'offers',
              'occurs_during', 'occurs_at', 'known_for', 'built_by', 'founded_by', 'run_by', 'taught_in', 'nickname_for',
              'open_late', 'competes_in', 'performs', 'tradition_of', 'closed')
EXTRACT = ('From these passages written by MIT students, list specific named things (places, dorms, clubs, classes, '
           'events, traditions, foods, restaurants, hacks, software, slang...) and what the passage says about them, '
           'as facts. Rules: the name must appear in the passage exactly as you write it; record only what the passage '
           'states, never what you know otherwise; skip generic words ("the dining hall", "my friend"), private '
           'students, email addresses, phone numbers, prices and exact dates. predicate is one of: '
           + ', '.join(PREDICATES) + '. Use is_a for what kind of thing it is (object: a plain category such as "a '
           'cappella group", "dining hall", "late-night spot", "hackathon"). object is a short plain noun phrase. type '
           'is one of: ' + ', '.join(TYPES) + '.')


def _read(part):
    import propose_questions as pq
    listing = '\n\n'.join(f'[{n}] {p["text"]}' for n, p in enumerate(part, 1))
    return pq.ask([{'role': 'system', 'content': 'You extract facts from text. Reply with JSON only.'},
                   {'role': 'user', 'content': EXTRACT + '\n\nPassages:\n' + listing +
                    '\n\nJSON: {"facts": [{"passage": 1, "name": "...", "type": "...", "predicate": "...", "object": "..."}]}'}])


def extract(passage_ids, db=None, pdb=None, log=print, workers=4):
    """Read passages (EXTRACT_BATCH per LLM request, `workers` requests at a time) and record the facts they state.
    Returns facts recorded."""
    import concurrent.futures
    db, pdb = db or connect(), pdb or retrieval.connect()
    parts = [retrieval.passages(passage_ids[i:i + EXTRACT_BATCH], pdb) for i in range(0, len(passage_ids), EXTRACT_BATCH)]
    total = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_read, part): part for part in parts if part}
        for future in concurrent.futures.as_completed(futures):
            part = futures[future]
            try:
                reply = future.result()
            except OSError as exc:
                log(f'Extraction of {len(part)} passages failed: {exc}')
                continue                     # not marked as read: tried again later
            counts = {}
            for f in reply.get('facts', []) if isinstance(reply, dict) else []:
                try:
                    p = part[int(f.get('passage')) - 1]
                except (TypeError, ValueError, IndexError):
                    continue
                name = str(f.get('name', '')).strip()
                if not name or normalize(name) not in normalize(p['text']):    # must be stated in this passage
                    continue
                if observe(db, name, f.get('type'), f.get('predicate'), f.get('object'), p['id'], f'{p["source"]}:{p["url"]}'):
                    counts[p['id']] = counts.get(p['id'], 0) + 1
            for p in part:
                db.execute('INSERT OR REPLACE INTO extracted VALUES (?,?,?)', (p['id'], time.strftime('%Y-%m-%d'), counts.get(p['id'], 0)))
            db.commit()
            total += sum(counts.values())
    return total


def next_passages(n, db=None, cluster=None, seed=None):
    """Passages not read yet, from the given cluster or spread over the least-explored clusters."""
    db = db or connect()
    rng = random.Random(seed)
    if cluster is not None:
        clusters = [cluster]
    else:
        clusters = [c for (c,) in db.execute('SELECT id FROM clusters WHERE relevant=1 ORDER BY explored, RANDOM()')]
    out = []
    per = max(1, n // max(1, min(len(clusters), 8)))
    for cid in clusters:
        ids = [p for (p,) in db.execute('SELECT passage_id FROM passage_cluster WHERE cluster_id=? AND passage_id NOT IN '
                                        '(SELECT passage_id FROM extracted) ORDER BY distance LIMIT ?', (cid, per * 4))]
        rng.shuffle(ids)
        out += ids[:per]
        db.execute('UPDATE clusters SET explored=explored+1, last_explored=? WHERE id=?', (time.strftime('%Y-%m-%d'), cid))
        if len(out) >= n:
            break
    db.commit()
    return out[:n]


def grow(n=80, db=None, log=print):
    """One knowledge step: read n new passages from the least-explored clusters."""
    db = db or connect()
    ids = next_passages(n, db)
    facts = extract(ids, db, log=log)
    log(f'Knowledge: read {len(ids)} passages, recorded {facts} facts')
    return facts


# ---- queries --------------------------------------------------------------------------------------------
def entities_matching(terms, db=None, limit=60):
    """Entities with an observation whose predicate or object mentions any of the terms, most supported first."""
    db = db or connect()
    keys = [entity_key(t) for t in terms if entity_key(t)]
    if not keys:
        return []
    clause = ' OR '.join(['o.object_key LIKE ?'] * len(keys) + ['o.predicate LIKE ?'] * len(keys))
    args = [f'%{k}%' for k in keys] + [f'%{k.replace(" ", "_")}%' for k in keys]
    rows = db.execute(f'SELECT e.id, e.name, e.type, e.aliases, COUNT(DISTINCT o.doc_key) AS support FROM observations o '
                      f'JOIN entities e ON e.id = o.entity_id WHERE {clause} GROUP BY e.id ORDER BY support DESC LIMIT ?',
                      args + [limit]).fetchall()
    return [{'id': r[0], 'name': r[1], 'type': r[2], 'aliases': json.loads(r[3]), 'support': r[4]} for r in rows]


def record_verified(question, answers, db=None):
    """Discovery's verified answers become supported facts: entity satisfies the question's predicate."""
    db = db or connect()
    predicate = 'answers'
    for a in answers:
        evidence = (a.get('verification') or {}).get('evidence') or [{}]
        observe(db, a['name'], question.get('entity_type') or 'other', predicate, question['prompt'], None,
                evidence[0].get('source_url', ''), status='supported',
                confidence=(a.get('verification') or {}).get('confidence'), origin='discovery')
    db.commit()


def stats(db=None):
    db = db or connect()
    one = lambda sql: db.execute(sql).fetchone()[0]
    return {'entities': one('SELECT COUNT(*) FROM entities'), 'observations': one('SELECT COUNT(*) FROM observations'),
            'passages_read': one('SELECT COUNT(*) FROM extracted'), 'clusters': one('SELECT COUNT(*) FROM clusters'),
            'labelled': one('SELECT COUNT(*) FROM clusters WHERE label IS NOT NULL')}


if __name__ == '__main__':
    if sys.argv[1:2] == ['--cluster']:
        build_clusters()
    elif sys.argv[1:2] == ['--extract']:
        grow(int(sys.argv[2]) if len(sys.argv) > 2 else 80)
    elif sys.argv[1:2] == ['--stats']:
        print(json.dumps(stats(), indent=1))
    else:
        print(__doc__)
