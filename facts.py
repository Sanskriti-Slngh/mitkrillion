"""Evidence-based answer checks.

The editorial review (quality.py) may doubt some answers of a question ("Kofi Annan is not an MIT
alumnus"). Its memory is not evidence: it has been wrong about Feynman, Annan and recent Nobel
prizes. So each disputed answer is checked against retrieved text: the answer's own Wikipedia article
or source page. The model is asked to judge only from that text:

  supported      the evidence shows the answer satisfies the question
  contradicted   the evidence shows it does not
  insufficient   the evidence does not say

Contradicted and insufficient answers are removed from the question (quality.json keeps the verdict,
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
        name = families.normalize(entry.aliases[0])
        at = families.normalize(text).find(name)
        return entry.url, (text[max(0, at - 1200):at + 1200] if at >= 0 else _focus(text, words))
    return None, ''


def find(spec, name):
    key = families.normalize(name)
    return next((e for e in spec.entries if any(families.normalize(a) == key for a in e.aliases)), None)


def check(spec, names, src, key, provider='groq', log=print):
    """Judge each disputed answer from evidence: {entry key: {"verdict", "quote", "url", "answer"}}."""
    import propose_questions as pq
    out = {}
    items = []
    for name in names:
        entry = find(spec, name)
        if not entry or entry.key in out:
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
        for n, (entry, url, _) in enumerate(part, 1):
            row = rows.get(n, {})
            verdict = row.get('verdict') if row.get('verdict') in ('supported', 'contradicted', 'insufficient') else 'insufficient'
            out[entry.key] = {'answer': entry.aliases[0], 'verdict': verdict, 'quote': str(row.get('quote', ''))[:300], 'url': url}
    for result in out.values():
        if result['verdict'] != 'supported':
            log(f'  removed “{result["answer"]}” from “{spec.prompt}”: {result["verdict"]}')
    return out
