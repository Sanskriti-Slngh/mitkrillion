#!/usr/bin/env python3
"""Player-suggested answers: suggest after finishing, vote during the day, promote at the end of the day.

During the day (results page): players who finished today's pack can suggest a missing answer for
any of its questions, and upvote or downvote other players' suggestions (one vote each, not on
their own). Data: data/community/suggestions/YYYY-MM-DD.json (not served).

At the end of the day (`promote`, run by the server's daily job): a suggestion with at least
MIN_UPVOTES upvotes and more upvotes than downvotes is checked and added:

* if it is a spelling of an answer already on the list, it becomes an alias (data/community/aliases.json);
* otherwise the LLM checks that it fits the prompt (when GROQ_API_KEY is set), and it is looked up
  on Wikipedia with "MIT" and in the MIT student blogs, as evidence of how well known it is. It is
  then added to that question's answer set (data/community/answers.json), which also makes it part
  of the answer pools future LLM-proposed questions draw from.

    python3 community.py --promote --date 2026-12-14   # promote one day's suggestions now
    python3 community.py --list                        # promoted answers
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
from pathlib import Path
import re
import sys

import answer_stats

ROOT = Path(__file__).resolve().parent
COMMUNITY = ROOT / 'data' / 'community'
MIN_UPVOTES = 3
MAX_PER_PLAYER = 5          # suggestions per player per question
MAX_LENGTH = 60


def normalize(value):
    from families import normalize as fnorm
    return fnorm(value)


def clean_text(text):
    text = re.sub(r'[\x00-\x1f<>{}\[\]\\]', '', str(text or ''))
    return ' '.join(text.split())[:MAX_LENGTH].strip()


def _path(day, community_dir=None):
    return Path(community_dir or COMMUNITY) / 'suggestions' / f'{day}.json'


def _question(pack, index):
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(pack['questions']):
        raise ValueError('Unknown question')
    return pack['questions'][index]


def listed_as(question, text):
    """The listed answer a suggestion duplicates exactly (any alias), or None."""
    key = normalize(text)
    for aliases, _, _ in question['answers']:
        if any(normalize(a) == key for a in aliases):
            return aliases[0]
    return None


def view(pack, index, player_id, community_dir=None):
    """Suggestions for one question, best first, with this player's own votes."""
    _question(pack, index)
    rows = answer_stats._read_json(_path(pack['date'], community_dir), {}).get(pack['id'], {}).get(str(index), {})
    out = []
    for sid, row in rows.items():
        up, down = len(row['up']), len(row['down'])
        out.append({'id': sid, 'text': row['text'], 'up': up, 'down': down, 'score': up - down,
                    'mine': row['by'] == player_id,
                    'vote': 1 if player_id in row['up'] else -1 if player_id in row['down'] else 0})
    out.sort(key=lambda r: (-r['score'], -r['up'], r['text'].lower()))
    return {'index': index, 'minUpvotes': MIN_UPVOTES, 'suggestions': out}


def suggest(pack, index, player_id, text, community_dir=None):
    """Add a suggestion. Returns (ok, message)."""
    question = _question(pack, index)
    if str(question.get('id', '')).startswith('players:people:'):
        return False, 'Only players who chose to be answers are on this list, so it takes no suggestions.'
    text = clean_text(text)
    if len(normalize(text)) < 2:
        return False, 'Type an answer to suggest.'
    already = listed_as(question, text)
    if already:
        return False, f'Already on the list as “{already}”.'
    path = _path(pack['date'], community_dir)
    with answer_stats.LOCK:
        data = answer_stats._read_json(path, {})
        rows = data.setdefault(pack['id'], {}).setdefault(str(index), {})
        key = normalize(text)
        existing = next((sid for sid, row in rows.items() if normalize(row['text']) == key), None)
        if existing:  # someone suggested it already: count this as an upvote instead
            row = rows[existing]
            if row['by'] != player_id and player_id not in row['up']:
                row['up'].append(player_id)
                if player_id in row['down']:
                    row['down'].remove(player_id)
                answer_stats._write_json(path, data)
            return True, 'Someone already suggested that, so we counted your upvote.'
        if sum(1 for row in rows.values() if row['by'] == player_id) >= MAX_PER_PLAYER:
            return False, f'You can suggest up to {MAX_PER_PLAYER} answers per question.'
        sid = hashlib.sha256(f'{pack["id"]}:{index}:{key}'.encode()).hexdigest()[:10]
        rows[sid] = {'text': text, 'by': player_id, 'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                     'up': [], 'down': []}
        answer_stats._write_json(path, data)
    return True, 'Suggested. Answers with 3 upvotes join the list at the end of the day.'


def vote(pack, index, player_id, suggestion_id, value, community_dir=None):
    """value 1 (up), -1 (down) or 0 (clear). Returns (ok, message)."""
    _question(pack, index)
    if value not in (1, -1, 0):
        raise ValueError('Invalid vote')
    path = _path(pack['date'], community_dir)
    with answer_stats.LOCK:
        data = answer_stats._read_json(path, {})
        row = data.get(pack['id'], {}).get(str(index), {}).get(suggestion_id)
        if not row:
            return False, 'That suggestion is gone.'
        if row['by'] == player_id:
            return False, 'You can’t vote on your own suggestion.'
        for side in ('up', 'down'):
            if player_id in row[side]:
                row[side].remove(player_id)
        if value:
            row['up' if value > 0 else 'down'].append(player_id)
        answer_stats._write_json(path, data)
    return True, ''


# ---- end of day --------------------------------------------------------------------
def load_answers(community_dir=None):
    return answer_stats._read_json(Path(community_dir or COMMUNITY) / 'answers.json', {})


def _existing_match(question, text):
    """A listed answer this suggestion is probably a spelling of (aliases are near-identical, or one
    contains the other as whole words), e.g. 'Barker' for 'Barker Library'."""
    key = normalize(text)
    best, best_ratio = None, 0.0
    for answer in question['answers']:
        for alias in answer[0]:
            a = normalize(alias)
            ratio = difflib.SequenceMatcher(None, key, a).ratio()
            contains = len(key) >= 4 and (f' {key} ' in f' {a} ' or f' {a} ' in f' {key} ') and len(a) >= 4
            if (ratio >= 0.88 or contains) and ratio > best_ratio:
                best, best_ratio = answer, max(ratio, 0.88)
    return best


def fits(prompt, text, log=print):
    """Ask the LLM whether a suggested answer fits the prompt. None when no LLM is configured."""
    try:
        import propose_questions as pq
        key = pq.api_key()
        if not key:
            return None
        reply = pq.ask([{'role': 'system', 'content': 'You check answers for MIT Krillion, a daily MIT trivia game. Reply with JSON only.'},
                        {'role': 'user', 'content': f'Question: "{prompt}"\nProposed answer: "{text}"\n'
                                                    'Is this a real, correct answer to the question, about MIT? Be strict. '
                                                    'JSON: {"fits": true or false, "reason": "short"}'}], key)
        return bool(reply.get('fits')) if isinstance(reply, dict) else None
    except Exception as exc:  # noqa: BLE001 - promotion continues on votes alone
        log(f'LLM check unavailable: {exc}')
        return None


def evidence(text, src=None):
    """How well known a suggestion is, from the same places the game measures rarity."""
    out = {}
    try:
        from sources import Sources
        src = src or Sources()
        out['posts'] = src.corpus().familiarity([text]) if src.corpus() else None
        out['wikipedia'] = src.wiki_mentions(text)   # Wikipedia articles mentioning it together with MIT
    except Exception:  # noqa: BLE001 - evidence is optional
        pass
    return out


def promote(day, pack=None, src=None, community_dir=None, log=print, check=fits):
    """Promote one day's suggestions that reached MIN_UPVOTES. Returns the promoted rows."""
    community_dir = Path(community_dir or COMMUNITY)
    if pack is None:
        import generate_daily as gen
        path = gen.PACKS / f'{day}.json'
        if not path.exists():
            return []
        pack = json.loads(path.read_text(encoding='utf-8'))
    done_path = community_dir / 'promoted-days.json'
    done = answer_stats._read_json(done_path, [])
    if f'{day}:{pack["id"]}' in done:
        return []
    data = answer_stats._read_json(_path(day, community_dir), {}).get(pack['id'], {})
    answers = load_answers(community_dir)
    aliases = answer_stats._read_json(community_dir / 'aliases.json', {})
    pending = answer_stats._read_json(community_dir / 'pending.json', {})
    promoted = []
    for index, rows in data.items():
        question = pack['questions'][int(index)]
        qid = question.get('id') or question['prompt']
        for sid, row in rows.items():
            up, down = len(row['up']), len(row['down'])
            if up < MIN_UPVOTES or up <= down:
                continue
            text = row['text']
            match = _existing_match(question, text)
            if match:
                key = answer_stats.answer_key(match)
                if text not in aliases.setdefault(key, []):
                    aliases[key].append(text)
                promoted.append({'question': qid, 'text': text, 'as': 'alias', 'of': match[0][0]})
                log(f'Alias: “{text}” for “{match[0][0]}” ({question["prompt"]})')
                continue
            verdict = check(question['prompt'], text, log=log) if check else None
            if verdict is False:
                log(f'Not added (does not fit): “{text}” ({question["prompt"]})')
                continue
            found = evidence(text, src)
            row_out = {'key': 'community:' + normalize(text), 'text': text, 'aliases': [text], 'upvotes': up, 'downvotes': down,
                       'date': day, 'prompt': question['prompt'], 'llm_fits': verdict, 'evidence': found}
            if verdict is not True or not (found.get('posts') or found.get('wikipedia')):
                # Votes alone are not proof: without the LLM's yes and a mention in student writing or Wikipedia,
                # an editor decides (data/community/pending.json; move a row to answers.json to accept it).
                pending.setdefault(qid, [])
                if not any(r['key'] == row_out['key'] for r in pending[qid]):
                    pending[qid].append(row_out)
                log(f'Held for an editor: “{text}” ({question["prompt"]})')
                continue
            existing = answers.setdefault(qid, [])
            if not any(r['key'] == row_out['key'] for r in existing):
                existing.append(row_out)
                promoted.append({'question': qid, 'text': text, 'as': 'answer'})
                log(f'Added: “{text}” to {question["prompt"]}')
    answer_stats._write_json(community_dir / 'pending.json', pending)
    answer_stats._write_json(community_dir / 'answers.json', answers)
    answer_stats._write_json(community_dir / 'aliases.json', aliases)
    answer_stats._write_json(done_path, done + [f'{day}:{pack["id"]}'])
    return promoted


def promote_yesterday(log=print):
    from zoneinfo import ZoneInfo
    yesterday = dt.datetime.now(ZoneInfo('America/New_York')).date() - dt.timedelta(days=1)
    return promote(yesterday.isoformat(), log=log)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--promote', action='store_true')
    parser.add_argument('--date')
    parser.add_argument('--list', action='store_true')
    args = parser.parse_args()
    if args.promote:
        if not args.date:
            sys.exit('--promote needs --date YYYY-MM-DD')
        rows = promote(args.date)
        print(f'{len(rows)} promoted')
    elif args.list:
        for qid, rows in load_answers().items():
            for r in rows:
                print(f'{r["date"]}  {qid}  {r["text"]}  (+{r["upvotes"]}/-{r["downvotes"]})  {r.get("evidence")}')
    else:
        parser.print_help()


if __name__ == '__main__':
    main()
