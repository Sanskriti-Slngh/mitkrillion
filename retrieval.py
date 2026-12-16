#!/usr/bin/env python3
"""The passage index: every document of the student-writing corpus (corpus.py) split into passages of about
200 words, searchable by exact terms (SQLite FTS5, BM25) and by meaning (BGE-small embeddings, run locally),
combined with reciprocal rank fusion. Built once, then updated incrementally: a document whose text did not
change is never split or embedded again.

Files (data/index/, not served, not in git):
* passages.sqlite - documents (content hash), passages (source, URL, date, title, offsets, text), FTS5 index;
* vectors.npy     - one normalised 384-float vector per embedded passage (row = passages.vec_row).

    python3 retrieval.py --build              # index and embed what is new (resumable; the first run takes ~1 hour)
    python3 retrieval.py "late night food"    # hybrid search
    python3 retrieval.py --stats
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
INDEX_DIR = ROOT / 'data' / 'index'
DB = INDEX_DIR / 'passages.sqlite'
VECTORS = INDEX_DIR / 'vectors.npy'
MODEL = 'BAAI/bge-small-en-v1.5'
MODEL_DIR = ROOT / 'data' / 'cache' / 'models'
PASSAGE_WORDS = 200        # target passage length (about 270 tokens); passages end at sentence boundaries
MIN_WORDS = 40             # shorter tail passages join the previous one
RRF_K = 60                 # reciprocal rank fusion constant
EMBED_BATCH = 2000         # passages embedded (and saved) per step, so a long first build can resume

_LOCK = threading.Lock()
_STATE = {'model': None, 'matrix': None, 'rows': None, 'loaded_rows': -1}


# ---- storage ---------------------------------------------------------------------------------------
def connect(path=None):
    path = Path(path or DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=60, check_same_thread=False)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS documents (doc_key TEXT PRIMARY KEY, source TEXT, url TEXT, date TEXT, title TEXT,
                                              hash TEXT, indexed TEXT);
        CREATE TABLE IF NOT EXISTS passages (id INTEGER PRIMARY KEY, doc_key TEXT, source TEXT, url TEXT, date TEXT,
                                             title TEXT, start INTEGER, end INTEGER, text TEXT, hash TEXT UNIQUE,
                                             vec_row INTEGER, retired INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS passages_doc ON passages(doc_key);
        CREATE INDEX IF NOT EXISTS passages_vec ON passages(vec_row);
        CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(title, text, content='passages', content_rowid='id',
                                                                  tokenize='porter unicode61');
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    ''')
    return db


def doc_key(doc):
    return f"{doc.get('source', 'admissions')}:{doc.get('link') or doc.get('id')}"


def split_passages(text, words=PASSAGE_WORDS, min_words=MIN_WORDS):
    """[(start, end)] character spans of about `words` words that end at sentence boundaries."""
    sentences = [m.span() for m in re.finditer(r'[^.!?\n]+(?:[.!?]+["”’)]*|\n+|$)', text) if m.group(0).strip()]
    spans, start, count, end = [], None, 0, 0
    for a, b in sentences:
        if start is None:
            start = a
        count += len(text[a:b].split())
        end = b
        if count >= words:
            spans.append((start, end))
            start, count = None, 0
    if start is not None:
        if spans and count < min_words:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return spans


# ---- building ----------------------------------------------------------------------------------------
def index_documents(docs=None, db=None, log=print):
    """Split new or changed documents into passages and add them to the FTS index. Returns (new docs, new passages)."""
    import corpus
    db = db or connect()
    docs = corpus.load_docs() if docs is None else docs
    known = dict(db.execute('SELECT doc_key, hash FROM documents'))
    added_docs = added = 0
    today = time.strftime('%Y-%m-%d')
    for doc in docs:
        text = doc.get('text') or ''
        if not text.strip():
            continue
        key = doc_key(doc)
        digest = hashlib.sha256((doc.get('title', '') + '\n' + text).encode()).hexdigest()[:20]
        if known.get(key) == digest:
            continue
        if key in known:                    # the document changed: its old passages leave the index
            for (pid,) in db.execute('SELECT id FROM passages WHERE doc_key=? AND retired=0', (key,)).fetchall():
                row = db.execute('SELECT title, text FROM passages WHERE id=?', (pid,)).fetchone()
                db.execute("INSERT INTO passages_fts(passages_fts, rowid, title, text) VALUES('delete', ?, ?, ?)", (pid, *row))
            db.execute('UPDATE passages SET retired=1 WHERE doc_key=?', (key,))
        db.execute('INSERT OR REPLACE INTO documents VALUES (?,?,?,?,?,?,?)',
                   (key, doc.get('source', 'admissions'), doc.get('link', ''), doc.get('date', ''), doc.get('title', ''),
                    digest, today))
        added_docs += 1
        for start, end in split_passages(text):
            chunk = text[start:end].strip()
            phash = hashlib.sha256(f'{key}|{chunk}'.encode()).hexdigest()[:20]
            cur = db.execute('INSERT OR IGNORE INTO passages (doc_key, source, url, date, title, start, end, text, hash) '
                             'VALUES (?,?,?,?,?,?,?,?,?)', (key, doc.get('source', 'admissions'), doc.get('link', ''),
                                                            doc.get('date', ''), doc.get('title', ''), start, end, chunk, phash))
            if cur.rowcount:
                db.execute('INSERT INTO passages_fts(rowid, title, text) VALUES (?,?,?)',
                           (cur.lastrowid, doc.get('title', ''), chunk))
                added += 1
        if added_docs % 2000 == 0:
            db.commit()
    db.commit()
    log(f'Indexed {added_docs} new or changed documents, {added} new passages')
    return added_docs, added


def _model():
    if _STATE['model'] is None:
        from fastembed import TextEmbedding
        _STATE['model'] = TextEmbedding(MODEL, cache_dir=str(MODEL_DIR))
    return _STATE['model']


QUERY_PREFIX = 'Represent this sentence for searching relevant passages: '
PARALLEL = None      # set by the --build command: worker processes for large batches (0 = every core)


def embed(texts, query=False):
    import numpy as np
    model = _model()
    many = not query and PARALLEL is not None and len(texts) >= 500
    if query:       # BGE's instruction for short search queries (fastembed does not add it)
        texts = [QUERY_PREFIX + t for t in texts]
    vectors = model.embed(texts, batch_size=64, **({'parallel': PARALLEL} if many else {}))
    out = np.array(list(vectors), dtype='float32')
    return out / np.maximum(np.linalg.norm(out, axis=1, keepdims=True), 1e-9)


def embed_pending(db=None, log=print, limit=None, batch=None):
    """Embed passages that have no vector yet, appending to vectors.npy. Resumable. Returns how many."""
    import numpy as np
    db = db or connect()
    batch = batch or EMBED_BATCH
    matrix = np.load(VECTORS) if VECTORS.exists() else np.zeros((0, 384), dtype='float32')
    done = 0
    started = time.time()
    while limit is None or done < limit:
        rows = db.execute('SELECT id, title, text FROM passages WHERE vec_row IS NULL AND retired=0 ORDER BY id LIMIT ?',
                          (batch if limit is None else min(batch, limit - done),)).fetchall()
        if not rows:
            break
        vectors = embed([f'{title}. {text}' if title else text for _, title, text in rows])
        first = len(matrix)
        matrix = np.vstack([matrix, vectors.astype('float32')])
        partial = VECTORS.with_name('vectors.partial.npy')
        np.save(partial, matrix)
        partial.replace(VECTORS)                # the vectors are on disk before the rows point at them
        db.executemany('UPDATE passages SET vec_row=? WHERE id=?', [(first + i, pid) for i, (pid, _, _) in enumerate(rows)])
        db.commit()
        done += len(rows)
        rate = done / max(time.time() - started, 1e-6)
        left = db.execute('SELECT COUNT(*) FROM passages WHERE vec_row IS NULL AND retired=0').fetchone()[0]
        log(f'  embedded {done} passages ({rate:.0f}/s); {left} left (~{left / max(rate, 1e-6) / 60:.0f} min)')
        sys.stdout.flush()
    return done


def update(log=print):
    """Index new or changed documents and embed their passages (the weekly refresh calls this)."""
    db = connect()
    docs, passages = index_documents(db=db, log=log)
    embedded = embed_pending(db=db, log=log)
    db.execute("INSERT OR REPLACE INTO meta VALUES ('updated', ?)", (time.strftime('%Y-%m-%d %H:%M'),))
    db.commit()
    return docs, passages, embedded


# ---- searching -----------------------------------------------------------------------------------------
def _vectors(db):
    """The vector matrix and passage id per row, reloaded when the index grew."""
    import numpy as np
    count = db.execute('SELECT COUNT(*) FROM passages WHERE vec_row IS NOT NULL').fetchone()[0]
    with _LOCK:
        if _STATE['loaded_rows'] != count:
            matrix = np.load(VECTORS, mmap_mode='r') if VECTORS.exists() else np.zeros((0, 384), dtype='float32')
            rows = np.full(len(matrix), -1, dtype='int64')
            for pid, row in db.execute('SELECT id, vec_row FROM passages WHERE vec_row IS NOT NULL AND retired=0'):
                if row < len(rows):
                    rows[row] = pid
            _STATE.update(matrix=np.asarray(matrix), rows=rows, loaded_rows=count)
        return _STATE['matrix'], _STATE['rows']


def fts_query(text, mode='and'):
    """An FTS5 query from free text: quoted terms (so punctuation and keywords are safe), AND or OR."""
    terms = [t for t in re.findall(r"[\w'’+.]+", text.lower()) if len(t) > 1 or t.isdigit()]
    terms = [t.strip(".'’") for t in terms if t.strip(".'’")]
    if not terms:
        return None
    return (' OR ' if mode == 'or' else ' ').join('"' + t.replace('"', '') + '"' for t in terms)


def keyword(query, k=50, db=None, phrase=False, source=None):
    """Passage ids ranked by BM25. phrase=True: the words must appear together, in order."""
    db = db or connect()
    if phrase:
        words = [t for t in re.findall(r"[\w'’+.]+", query.lower()) if t.strip(".'’")]
        match = '"' + ' '.join(w.strip(".'’").replace('"', '') for w in words) + '"' if words else None
    else:
        match = fts_query(query)
    if not match:
        return []
    sql = ('SELECT p.id FROM passages_fts f JOIN passages p ON p.id = f.rowid WHERE passages_fts MATCH ? AND p.retired=0'
           + (' AND p.source=?' if source else '') + ' ORDER BY bm25(passages_fts) LIMIT ?')
    try:
        ids = [r[0] for r in db.execute(sql, (match, source, k) if source else (match, k))]
        if not ids and not phrase:
            ids = [r[0] for r in db.execute(sql, (fts_query(query, 'or'), source, k) if source else (fts_query(query, 'or'), k))]
        return ids
    except sqlite3.OperationalError:
        return []


def semantic(query, k=50, db=None):
    """Passage ids ranked by cosine similarity to the query's meaning."""
    db = db or connect()
    matrix, rows = _vectors(db)
    if not len(matrix):
        return []
    scores = matrix @ embed([query], query=True)[0]
    k = min(k, len(scores))
    top = scores.argpartition(-k)[-k:]
    return [int(rows[i]) for i in top[scores[top].argsort()[::-1]] if rows[i] >= 0]


def hybrid(query, k=20, db=None, must_contain=None):
    """Keyword and semantic results fused by reciprocal rank. must_contain: only passages whose text contains
    one of these names as a phrase (for evidence about a specific answer)."""
    db = db or connect()
    if must_contain:
        allowed = set()
        for name in must_contain:
            allowed |= set(keyword(name, k=400, db=db, phrase=True))
        if not allowed:
            return []
    fused = {}
    for ranked in (keyword(query, 100, db), semantic(query, 200, db)):
        for rank, pid in enumerate(ranked):
            if must_contain and pid not in allowed:
                continue
            fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank + 1)
    if must_contain and len(fused) < k:      # passages that name it but match the topic weakly still count
        for pid in keyword(' '.join(must_contain[:1]) + ' ' + query, 50, db):
            if pid in allowed:
                fused.setdefault(pid, 0.0)
    return [pid for pid, _ in sorted(fused.items(), key=lambda kv: -kv[1])[:k]]


def passages(ids, db=None):
    """{id: {"id", "source", "url", "date", "title", "text"}} in the given order."""
    db = db or connect()
    if not ids:
        return []
    marks = ','.join('?' * len(ids))
    rows = {r[0]: {'id': r[0], 'source': r[1], 'url': r[2], 'date': r[3], 'title': r[4], 'text': r[5]}
            for r in db.execute(f'SELECT id, source, url, date, title, text FROM passages WHERE id IN ({marks})', ids)}
    return [rows[i] for i in ids if i in rows]


def stats(db=None):
    db = db or connect()
    one = lambda sql: db.execute(sql).fetchone()[0]
    return {'documents': one('SELECT COUNT(*) FROM documents'), 'passages': one('SELECT COUNT(*) FROM passages WHERE retired=0'),
            'embedded': one('SELECT COUNT(*) FROM passages WHERE vec_row IS NOT NULL AND retired=0'),
            'updated': (db.execute("SELECT value FROM meta WHERE key='updated'").fetchone() or [None])[0]}


if __name__ == '__main__':
    if sys.argv[1:2] == ['--build']:
        PARALLEL = 0          # every core (needs this main guard: worker processes re-import the module)
        EMBED_BATCH = 6000
        update()
    elif sys.argv[1:2] == ['--stats']:
        print(json.dumps(stats(), indent=1))
    elif len(sys.argv) > 1:
        q = ' '.join(sys.argv[1:])
        for p in passages(hybrid(q, 8)):
            print(f"[{p['source']} {p['date']}] {p['title'][:60]}\n   {p['text'][:240]}\n   {p['url']}\n")
    else:
        print(__doc__)
