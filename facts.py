"""Evidence-based answer checks.

The editorial review (quality.py) may doubt some answers of a question ("Kofi Annan is not an MIT
alumnus"). Its memory is not evidence: it has been wrong about Feynman, Annan and recent Nobel
prizes. So each disputed answer is checked against retrieved text: the answer's own Wikipedia article
or source page. The model is asked to judge only from that text:

  supported      the evidence shows the answer satisfies the question
  contradicted   the evidence shows it does not
  insufficient   the evidence does not say

A "supported" verdict counts only if its quote really appears in the evidence (models invent quotes);
otherwise it becomes insufficient. Contradicted and insufficient answers are removed from the question (quality.json keeps the verdict,
the quote and the URL). If fewer than 7 answers remain, the question is not published.
"""
from __future__ import annotations

import re
import urllib.parse

import families

EVIDENCE_CHARS = 2500
PER_REQUEST = 4


def _wiki_title(entry):
    if entry.wiki:
        return entry.wiki
    if 'en.wikipedia.org/wiki/' in (entry.url or ''):
        return urllib.parse.unquote(entry.url.rsplit('/wiki/', 1)[-1]).replace('_', ' ')
    return None


def _focus(text, words, limit=EVIDENCE_CHARS):
    """The start of a text plus the sentences that mention the question's key words."""
    sentences = re.split(r'(?<=[.!?])\s+', text)
    head = ' '.join(sentences[:6])
    picked = [s for s in sentences[6:] if any(w in s.lower() for w in words)]
    return (head + ' … ' + ' '.join(picked))[:limit]


def _find_in(text, names):
    """Where the first of names appears in text (case and spacing ignored), as a position in text itself; -1 if absent."""
    for name in names:
        words = re.findall(r'[A-Za-z0-9]+', name)
        if words:
            found = re.search(r'[^A-Za-z0-9]+'.join(map(re.escape, words)), text, flags=re.I)
            if found:
                return found.start()
    return -1


def evidence_for(entry, prompt, src):
    """(url, text) to judge one answer by: its Wikipedia article, else its source page."""
    words = [w for w in re.findall(r'[a-z]{4,}', prompt.lower()) if w not in ('name', 'that', 'with', 'from', 'someone')]
    words += ['massachusetts institute', 'mit ']
    title = _wiki_title(entry)
    if title:
        data = src.wiki_api(action='query', prop='extracts', explaintext='1', titles=title, redirects='1')
        pages = data.get('query', {}).get('pages', [])
        text = pages[0].get('extract', '') if pages else ''
        if text:
            return f'https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(" ", "_"))}', _focus(text, words)
    if entry.url:
        page = src.fetch(entry.url, 30 * 86400)
        text = ' '.join(re.sub(r'<[^>]+>', ' ', re.sub(r'<(script|style).*?</\1>', ' ', page, flags=re.S)).split())
        at = _find_in(text, entry.aliases)
        return entry.url, (text[max(0, at - 1200):at + 1200] if at >= 0 else _focus(text, words))
    return None, ''


def find(spec, ref):
    """The entry a review named: by its answer id, or (older reviews) by one of its spellings."""
    by_key = next((e for e in spec.entries if e.key == ref), None)
    if by_key:
        return by_key
    key = families.normalize(ref)
    return next((e for e in spec.entries if any(families.normalize(a) == key for a in e.aliases)), None)


MIN_QUOTE = 20   # characters: a shorter "quote" proves nothing


def _plain(text):
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text.lower()).split())


def quoted(quote, evidence):
    """Does the quote really appear in the evidence? Pieces separated by an ellipsis are checked one by one."""
    pieces = [_plain(p) for p in re.split(r'\.\.\.|…', quote or '')]
    pieces = [p for p in pieces if p]
    plain = _plain(evidence)
    return bool(pieces) and any(len(p) >= MIN_QUOTE for p in pieces) and all(p in plain for p in pieces)


def check(spec, refs, src, key, provider='auto', log=print):
    """Judge each disputed answer from evidence. Returns ({entry key: {"verdict", "quote", "url", "answer"}},
    [refs that match no answer]): every doubted answer gets a verdict or is reported, never silently skipped."""
    import propose_questions as pq
    out = {}
    items = []
    unmatched = []
    for ref in refs:
        entry = find(spec, ref)
        if not entry:
            unmatched.append(ref)
            log(f'  “{ref}” was doubted in “{spec.prompt}” but matches no answer')
            continue
        if entry.key in out or any(entry is e for e, _, _ in items):
            continue
        try:
            url, text = evidence_for(entry, spec.prompt, src)
        except (OSError, ValueError, KeyError):
            url, text = None, ''
        if not text:
            out[entry.key] = {'answer': entry.aliases[0], 'verdict': 'insufficient', 'quote': '', 'url': url}
            continue
        items.append((entry, url, text))
    for start in range(0, len(items), PER_REQUEST):
        part = items[start:start + PER_REQUEST]
        listing = '\n\n'.join(f'{n}. Answer: {e.aliases[0]}\nEvidence ({url}):\n{text}' for n, (e, url, text) in enumerate(part, 1))
        reply = pq.ask([{'role': 'system', 'content': 'You check trivia answers against evidence. Use ONLY the evidence given, '
                                                      'never your own memory. Reply with JSON only.'},
                        {'role': 'user', 'content': f'Question: "{spec.prompt}"\n\n{listing}\n\nFor each answer: does the evidence show '
                                                    'it satisfies the question? verdict is "supported", "contradicted" or '
                                                    '"insufficient" (the evidence does not say). Quote the sentence you relied on. '
                                                    'JSON: {"checks": [{"n": 1, "verdict": "...", "quote": "..."}]}'}],
                       key, provider=provider)
        rows = {r.get('n'): r for r in (reply.get('checks', []) if isinstance(reply, dict) else []) if isinstance(r, dict)}
        for n, (entry, url, text) in enumerate(part, 1):
            row = rows.get(n, {})
            verdict = row.get('verdict') if row.get('verdict') in ('supported', 'contradicted', 'insufficient') else 'insufficient'
            if verdict == 'supported' and not quoted(str(row.get('quote', '')), text):
                verdict = 'insufficient'     # the quote is not in the evidence: the support is not shown
            out[entry.key] = {'answer': entry.aliases[0], 'verdict': verdict, 'quote': str(row.get('quote', ''))[:300], 'url': url}
    for result in out.values():
        if result['verdict'] != 'supported':
            log(f'  removed “{result["answer"]}” from “{spec.prompt}”: {result["verdict"]}')
    return out, unmatched
