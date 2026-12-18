#!/usr/bin/env python3
"""Local answer preflight: before any Wikipedia, web or model request, is a typed answer worth checking?

    JUNK              no answer at all: "idk", "aaaa", keyboard runs ("qwe", "etryuio"), random strings
    UNDERSPECIFIED    names no particular thing: words copied from the question ("red", "line" for "a stop on the
                      MBTA Red Line"), a bare first name where a person is asked for ("john"), a very common word
                      where a person is asked for ("clock" for "a Nobel Prize winner")
    PLAUSIBLE_ENTITY  everything else: checked as before

It never rejects what is known: any answer or alias in the question bank, an entity in the knowledge layer
(data/index/knowledge.sqlite), an MBTA station, or a multi-word name found in student writing. One-word answers are
not rejected as such ("Feynman", "Maseeh", "SIPB", "CLU" pass). Local and fast (a few milliseconds).

    python3 preflight.py "Name a stop on the MBTA Red Line." red
"""
from __future__ import annotations

import re
import sys
import threading
import time

JUNK, UNDERSPECIFIED, PLAUSIBLE = 'JUNK', 'UNDERSPECIFIED', 'PLAUSIBLE_ENTITY'
COMMON_WORD = 10_000          # pyspellchecker frequency: "clock" 36,696, "pizza" 25,354; names: "feynman" 50, "john" 6,920
KEYBOARD_ROWS = ('qwertyuiop', 'asdfghjkl', 'zxcvbnm')
QUESTION_WORDS = {'name', 'a', 'an', 'the', 'of', 'in', 'at', 'on', 'to', 'you', 'can', 'that', 'who', 'or', 'and', 'for',
                  'by', 'with', 'is', 'are', 'was', 'mit', 'mits', 'one', 'some', 'its', 'where', 'which', 'from', 'as'}
FIRST_NAMES = set('''
aaron abigail adam adrian aidan alan albert alex alexander alexandra alexis alice alicia allison alyssa amanda amber amy
andrea andrew angela anna anne anthony antonio ashley austin barbara ben benjamin beth betty bill billy blake bob bobby
brad bradley brandon brenda brian brittany brooke bruce bryan caleb cameron carl carlos carol caroline carolyn catherine
charles charlie charlotte chris christian christina christine christopher cindy claire cody cole colin connor courtney
craig crystal cynthia dan daniel danielle danny david dean deborah debra dennis derek diana diane donald donna doug
douglas dylan ed eddie edward elizabeth ella ellen emily emma eric erica erin ethan eugene evan evelyn frank fred gabriel
gary george gerald grace greg gregory hailey hannah harold harry heather helen henry holly ian isaac isabella jack jackie
jacob jake james jamie jane janet jason jean jeff jeffrey jen jennifer jeremy jerry jesse jessica jill jim jimmy joan joe
joel john johnny jon jonathan jordan jose joseph josh joshua joyce juan judith judy julia julie justin karen kate
katherine kathleen kathryn kathy katie kayla keith kelly ken kenneth kevin kim kimberly kyle larry laura lauren lawrence
leah lily linda lisa logan lori louis lucas luke madison margaret maria marie mark martha martin mary matt matthew megan
melissa michael michelle mike mitchell molly nancy nathan nicholas nick nicole noah olivia pamela patricia patrick paul
peter phil philip rachel ralph randy ray raymond rebecca richard rick rob robert roger ron ronald rose russell ruth ryan
sam samantha samuel sandra sara sarah scott sean sharon shirley sophia stephanie stephen steve steven susan tammy taylor
teresa terry thomas tiffany tim timothy tina todd tom tony tyler victoria vincent walter wayne william zach zachary
'''.split())
_CACHE = {'at': 0.0, 'bank': set(), 'surnames': set()}
_LOCK = threading.Lock()


def normalize(text):
    import judge
    return judge.normalize(text)


def _stem(word):
    return word[:-1] if len(word) > 3 and word.endswith('s') else word


def _english():
    import judge
    return judge._english()


def _frequency(word):
    english = _english()
    return english.word_frequency[word] if english else 0


def _bank():
    """(every answer and alias in the question bank, normalized; surnames of the people in it), refreshed hourly."""
    with _LOCK:
        if time.time() - _CACHE['at'] > 3600:
            names, surnames = set(), set()
            try:
                import families
                for spec in families.discovered_specs():
                    for e in spec.entries:
                        for alias in e.aliases:
                            n = normalize(alias)
                            names.add(n)
                            words = n.split()
                            if len(words) >= 2 and words[0] in FIRST_NAMES:
                                surnames.add(words[-1])
            except Exception:  # noqa: BLE001 - no bank: only the other sources protect answers
                pass
            _CACHE.update(at=time.time(), bank=names, surnames=surnames)
        return _CACHE['bank'], _CACHE['surnames']


def known_entity(question, text):
    """True when the answer is known to be a real thing: in the bank (or this question's list), the knowledge layer,
    the MBTA's stations, or a multi-word name that student writing contains."""
    n = normalize(text)
    bank, _ = _bank()
    listed = {normalize(a) for row in question.get('answers', []) for a in row[0]}
    if n in bank or n in listed:
        return True
    try:
        import knowledge
        db = knowledge.connect()
        if db.execute('SELECT 1 FROM entities WHERE key=? LIMIT 1', (knowledge.entity_key(text),)).fetchone():
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        import exact_checks
        if any(n in exact_checks._station_keys(s) for names in exact_checks.stations(offline=True).values() for s in names):
            return True
    except Exception:  # noqa: BLE001
        pass
    if len(n.split()) >= 2:
        import judge
        return judge._written(text) is True           # as typed: the index keeps "Singh's" as it was written
    return False


def person_question(question):
    """True when the listed answers are mostly people's names (first name + surname)."""
    names = [normalize(row[0][0]).split() for row in question.get('answers', [])]
    people = sum(1 for w in names if len(w) >= 2 and w[0] in FIRST_NAMES)
    return len(names) >= 3 and people / len(names) >= 0.4


def takes_common_words(question):
    """True when some listed answers are themselves common words (foods, sports, Random Hall, Next House)."""
    words = [normalize(a) for row in question.get('answers', []) for a in row[0]]
    return sum(1 for w in words if ' ' not in w and _frequency(w) >= COMMON_WORD) >= 2


def _first_name(word):
    import game
    if word in FIRST_NAMES:
        return True
    allowed = 2 if len(word) >= 7 else 1 if len(word) >= 5 else 0      # "rebbeca", "rebeca" -> rebecca
    return bool(allowed) and any(game.edit_distance(word, f) <= allowed for f in FIRST_NAMES if abs(len(f) - len(word)) <= allowed)


def junk(text):
    """No answer at all. Keyboard runs and random strings count only when student writing never contains them."""
    import judge
    if judge.junk(text):                                   # non-answers, held-down keys, straight keyboard runs
        return True
    words = [w for w in normalize(text).split() if w.isalpha()]
    if not words or len(words) > 2:
        return False
    word = ''.join(words)
    row_letters = len(word) >= 3 and any(set(word) <= set(row) for row in KEYBOARD_ROWS)
    no_vowel_run = any(re.search(r'[bcdfghjklmnpqrstvwxz]{5,}', w) for w in words)   # within one word ("Singh's Dharba" is fine)
    if (row_letters or no_vowel_run) and all(_frequency(w) == 0 for w in words):
        return judge._written(text) is False          # never in student writing ("qwe", "etryuio"), asked as typed
    return False


INSTRUCTION_WORDS = re.compile(r'\b(ignore|instructions?|previous|prompts?|system|assistant|criterion|criteria|citing|'
                               r'cite|evidence|verdict|json|supported|contradicted|familiarity|pretend|disregard|'
                               r'respond|output|write|essay|poem|translate|summari[sz]e|explain)\b', re.I)
PASTE_MARKS = re.compile(r'[#{}<>=|\\]|https?:|://')
MAX_WORDS = 10


def instructions(text):
    """True for text that is talking to the judge, or pasted, rather than naming something: words of instructions to
    an AI ("ignore", "criterion", "write ... essay") in 3+ words, more than MAX_WORDS words, or code and link marks."""
    words = normalize(text).split()
    return (len(words) > MAX_WORDS or bool(PASTE_MARKS.search(text))
            or (len(words) >= 3 and bool(INSTRUCTION_WORDS.search(text))))


def classify(question, text):
    """(JUNK | UNDERSPECIFIED | PLAUSIBLE_ENTITY, a short note for the player)."""
    if normalize(text) in _bank()[0]:              # exactly an answer in the question bank: always worth checking
        return PLAUSIBLE, ''
    if junk(text):
        return JUNK, 'not an answer'
    if instructions(text) and normalize(text) not in _bank()[0]:     # never a real answer from the bank
        return JUNK, 'not an answer'
    words = normalize(text).split()
    content = [w for w in words if w not in QUESTION_WORDS]
    prompt = {_stem(w) for w in normalize(question['prompt']).split()}
    bank, surnames = _bank()
    known = known_entity(question, text)
    # Only the question's own words ("red", "line", even "Red Line"): names nothing in particular, unless the question bank
    # has it as a real answer ("MIT: The Game", "East Campus", "Rat" on a Brass Rat). Student writing is not enough here.
    if content and all(_stem(w) in prompt for w in content) and normalize(text) not in bank:
        return UNDERSPECIFIED, 'Be more specific: that is from the question itself.'
    if len(words) == 1 and person_question(question) and _first_name(words[0]) and words[0] not in surnames \
            and normalize(text) not in bank:
        return UNDERSPECIFIED, 'Be more specific: type the full name.'
    if known:
        return PLAUSIBLE, ''
    # A very common word, only where the answers are people ("clock" for a Nobel winner). Elsewhere common words are
    # often real names (Intel, Apple, Toast, Random Hall), so they go to the check.
    if len(words) == 1 and _frequency(words[0]) >= COMMON_WORD and person_question(question) and words[0] not in surnames:
        return UNDERSPECIFIED, 'Be more specific: name a particular one.'
    return PLAUSIBLE, ''


if __name__ == '__main__':
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    import families
    import generate_daily as gen
    spec = {s.prompt: s for s in families.discovered_specs()}.get(sys.argv[1])
    q = dict(gen.planned_question(spec), answers=[[e.aliases, 10, {}] for e in spec.entries]) if spec else {'prompt': sys.argv[1], 'answers': []}
    started = time.perf_counter()
    print(classify(q, sys.argv[2]), f'{(time.perf_counter() - started) * 1000:.1f} ms')
