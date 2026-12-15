"""Daily operations, run by the server's background job every 30 minutes.

* Today's pack exists, and from 6 pm Eastern tomorrow's pack is built.
* The supply of never-asked questions always covers the next SUPPLY_DAYS days with full packs
  (five everyday questions each). If it does not, the LLM proposes more questions; if the supply is
  still short, the owner gets an URGENT email.
* Every evening the owner gets tomorrow's questions by email, to check them before midnight.
* Any failure sends an URGENT email (at most one per problem every ALERT_HOURS hours).

The owner's address is ADMIN_EMAIL in .env (it is not in the code, so it stays out of git).
Work done once a day is remembered in data/ops/state.json, so restarting the server does not
repeat it (and does not call the LLM again).
"""
from __future__ import annotations

import datetime as dt
import json
import smtplib
import socket
import time
import traceback
from pathlib import Path
from zoneinfo import ZoneInfo

import families
import generate_daily as gen
import mailer
import judge
import quality

SUPPLY_DAYS = 11
EVIDENCE_CHECKS_PER_DAY = 5   # questions whose doubted answers are checked against evidence each day
QUALITY_REQUESTS_PER_DAY = 10   # about 50 questions a day get their editorial review ahead of time
TOP_UP_ROUNDS = 2        # LLM rounds per day when the supply is short (about 32 requests each; Groq's free tier allows 100 a day)
POOLS_PER_ROUND = 8
ALERT_HOURS = 6
PREPARE_HOUR = 18        # tomorrow's pack is built (and emailed) from 6 pm Eastern
STATE = gen.ROOT / 'data' / 'ops' / 'state.json'
EASTERN = ZoneInfo('America/New_York')
TIER_NAMES = ((100, 'BRASS RAT'), (85, 'SENIOR'), (60, 'JUNIOR'), (30, 'SOPHOMORE'), (10, 'FROSH'))


def load_state(path=None):
    try:
        return json.loads(Path(path or STATE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_state(state, path=None):
    path = Path(path or STATE)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(state, indent=2), encoding='utf-8')
    temp.replace(path)


def notify(subject, body, log=print):
    """Email the owner. Returns True if sent."""
    to = mailer.env().get('ADMIN_EMAIL')
    if not to or not mailer.configured():
        log(f'[not emailed: set ADMIN_EMAIL and SMTP in .env] {subject}\n{body}')
        return False
    try:
        mailer.send(to, subject, body)
        return True
    except (OSError, smtplib.SMTPException) as exc:
        log(f'Could not email "{subject}": {exc}')
        return False


def alert(problem, what, details, meanwhile, log=print, state_path=None, now=None):
    """An URGENT email about one problem, at most once every ALERT_HOURS hours."""
    now = now or time.time()
    state = load_state(state_path)
    if now - state.get('alerts', {}).get(problem, 0) < ALERT_HOURS * 3600:
        log(f'URGENT (already emailed): {what}')
        return False
    state.setdefault('alerts', {})[problem] = now
    save_state(state, state_path)
    when = dt.datetime.fromtimestamp(now, EASTERN).strftime('%A %B %d, %Y at %I:%M %p Eastern')
    body = (f'URGENT FAILURE PLEASE FIX\n\nWhat happened: {what}\n\nWhat the game does meanwhile: {meanwhile}\n\n'
            f'When: {when}\nServer: {socket.gethostname()}\n\nDetails:\n{details}\n\n'
            f'You get at most one email about this problem every {ALERT_HOURS} hours while it lasts.\n')
    log(f'URGENT: {what}')
    return notify(f'URGENT FAILURE PLEASE FIX: {what}', body, log)


def tier(points):
    return next((name for floor, name in TIER_NAMES if points >= floor), 'NONE')


def write_rules(pack, log):
    """The answer judge's "what counts" note per question (judge.py); quietly skipped without an LLM."""
    if pack.get('kind') == 'starter':
        return
    try:
        judge.write_rules(pack, log=log)
    except Exception as exc:  # noqa: BLE001 - the judge then uses the source's own coverage note
        log(f'Answer rules not written: {exc}')


def preview_text(pack, supply=None, judged=()):
    """Tomorrow's questions, every answer by tier, for the owner to check; then the answers the judge
    accepted today."""
    day = dt.date.fromisoformat(pack['date'])
    lines = [f"MIT Krillion questions for {day.strftime('%A %B %d, %Y')} (pack {pack['id']}, {pack.get('kind', 'mit-sourced')})", '']
    if pack.get('kind') == 'starter':
        lines += ['WARNING: this is the STARTER bank, not web-sourced questions. ' + pack.get('reason', ''), '']
    for n, q in enumerate(pack['questions'], 1):
        lines.append(f"{n}. {q['prompt']}   [{q.get('id', '')}]")
        doubt = quality.note(q.get('id', ''), q['prompt'])
        if doubt:
            lines.append(f'   CHECK: the quality review doubts some answers: {doubt}')
        rule = judge.what_counts(q)
        if rule:
            lines.append(f'   WHAT COUNTS (the answer judge follows this): {rule}')
        lines.append(f"   {q.get('category', '')} · {q.get('depth', 'deep')} · {len(q['answers'])} answers"
                     + (f" · source: {q['source'].get('url', '')}" if isinstance(q.get('source'), dict) else ''))
        for floor, name in TIER_NAMES:
            names = [a[0][0] for a in q['answers'] if tier(a[1]) == name]
            if names:
                shown = ', '.join(names[:25]) + (f' … and {len(names) - 25} more' if len(names) > 25 else '')
                lines.append(f'   {name} ({floor}): {shown}')
        lines.append('')
    if judged:
        lines += ['Answers the judge accepted today that were not on the lists (check them):']
        for prompt, typed, verdict in judged:
            to = (f"= listed answer “{verdict.get('listedName')}” (a typo)" if verdict['kind'] == 'listed'
                  else f"new answer “{verdict.get('name')}”, {verdict.get('tier')}")
            lines.append(f'  {prompt}  typed “{typed}” → {to}')
        lines.append('')
    if supply:
        lines += [f"Question supply: {supply['days']} of {SUPPLY_DAYS} days ready (checked {supply['checked']}).", '']
    lines += ['If something is wrong, replace this day before midnight (nobody has played it yet):',
              f"  python3 generate_daily.py --date {pack['date']} --replace",
              'Or block one question for good first: python3 quality.py --block QUESTION_ID',
              'Nobody has seen these questions, so replaced ones go back into the supply.']
    return '\n'.join(lines) + '\n'


def keep_supply(today, log=print, src=None, propose=None, runway=None, all_specs=None, has_llm=None, state_path=None,
                review_quality=True):
    """Make sure the next SUPPLY_DAYS days can get full packs; ask the LLM for more if not.
    Returns (good days, notes)."""
    import propose_questions
    from sources import Sources
    src = src or Sources()
    propose = propose or propose_questions.propose
    runway = runway or gen.runway
    all_specs = all_specs or families.all_specs
    has_llm = propose_questions.api_key() is not None if has_llm is None else has_llm
    first = today + dt.timedelta(days=1)
    quiet = lambda message: None
    specs = all_specs(src, first, log=quiet)
    reviews, checks = [QUALITY_REQUESTS_PER_DAY], [EVIDENCE_CHECKS_PER_DAY]   # today's allowance, shared by every pass

    def check_backlog(specs):
        """Review and fact-check waiting questions within today's allowance, so the runway can count them."""
        if not (has_llm and review_quality):
            return
        fresh = [s for ss in gen.fresh_specs(specs, gen.load_history(first)).values() for s in ss]
        if reviews[0] > 0:
            reviewed = quality.review(fresh, log=log, max_requests=reviews[0])
            reviews[0] -= -(-reviewed // 5)        # 5 questions per request
        def allowed():
            checks[0] -= 1
            return checks[0] >= 0
        quality.resolve(fresh, src, log=log, budget=allowed)
        checks[0] = max(checks[0], 0)

    check_backlog(specs)
    good, notes = runway(first, SUPPLY_DAYS, src=src, specs=specs, log=quiet)
    tried = []
    while good < SUPPLY_DAYS and has_llm and len(tried) < TOP_UP_ROUNDS:
        log(f'Only {good} of {SUPPLY_DAYS} days of questions ready; asking the LLM for more')
        try:
            added = propose(POOLS_PER_ROUND, log=log, src=src)
        except Exception as exc:  # noqa: BLE001 - reported below
            tried.append(f'LLM round {len(tried) + 1} failed: {exc}')
            break
        tried.append(f'LLM round {len(tried) + 1}: {added} new questions approved')
        specs = all_specs(src, first, log=quiet)
        check_backlog(specs)       # new questions count only once reviewed: review them before measuring again
        good, notes = runway(first, SUPPLY_DAYS, src=src, specs=specs, log=quiet)
        if not added:
            break
    state = load_state(state_path)
    state['supply'] = {'days': good, 'checked': dt.datetime.now(EASTERN).strftime('%Y-%m-%d %H:%M'), 'notes': notes}
    save_state(state, state_path)
    if good < SUPPLY_DAYS:
        details = '\n'.join(['Day by day:'] + [f'  {n}' for n in notes]
                            + ['', 'LLM top-up: ' + ('; '.join(tried) if tried else
                                                     'not tried (no GROQ_API_KEY in .env)' if not has_llm else 'not needed')]
                            + ['', 'To add questions by hand: python3 propose_questions.py (see README), '
                               'then check with: python3 generate_daily.py --runway'])
        alert('supply', f'Only {good} of {SUPPLY_DAYS} days of new questions are ready', details,
              f'The game keeps running. In {good} days it will run out of fresh questions and start '
              'filling packs with deeper questions, then fail.', log, state_path)
    else:
        log(f'Question supply: {good} days ready')
    return good, notes


def run(now, get_pack, log=print, state_path=None, build=None, write=None, supply=None, promote=None):
    """One pass of the background job (every 30 minutes). Never raises."""
    build = build or gen.build_pack
    write = write or gen.write_pack
    supply = supply or keep_supply
    today, tomorrow = now.date(), now.date() + dt.timedelta(days=1)
    say = lambda what: alert(*what, log=log, state_path=state_path)

    # 1. Today's pack (and the judge's "what counts" rules for it).
    try:
        pack = get_pack(today)
        write_rules(pack, log)
        if pack.get('kind') == 'starter':
            say((f'starter-{today}', 'Today’s questions fell back to the starter bank',
                 pack.get('reason', '') + '\nThe web-sourced pack could not be built. Check the server log.',
                 'Players get the starter questions today (they work, but are not new).'))
    except Exception:  # noqa: BLE001
        say(('today', 'Today’s pack could not be loaded or built', traceback.format_exc(),
             'Players see "can’t reach the game server".'))

    state = load_state(state_path)
    # 2. Once a day: player-suggested answers with enough votes join the answer lists.
    if state.get('promoted') != today.isoformat():
        state['promoted'] = today.isoformat()
        save_state(state, state_path)
        try:
            import community
            promoted = (promote or community.promote_yesterday)(log=log)
            if promoted:
                log(f'Promoted {len(promoted)} player-suggested answers')
        except Exception:  # noqa: BLE001
            say(('promote', 'Player-suggested answers could not be promoted', traceback.format_exc(),
                 'Nothing breaks; suggestions wait until tomorrow.'))

    # 3. Once a day: keep SUPPLY_DAYS days of questions ready (the LLM tops up if needed).
    state = load_state(state_path)
    if state.get('supplyChecked') != today.isoformat():
        state['supplyChecked'] = today.isoformat()
        save_state(state, state_path)
        try:
            supply(today, log=log, state_path=state_path)
        except Exception:  # noqa: BLE001
            say(('supply-check', 'The question supply check crashed', traceback.format_exc(),
                 'Nothing changes for players today; the check runs again tomorrow (or restart the server).'))

    # 4. From 6 pm: tomorrow's pack, then the preview email.
    if now.hour >= PREPARE_HOUR:
        target = gen.PACKS / f'{tomorrow.isoformat()}.json'
        if not target.exists():
            try:
                write(build(tomorrow, log=lambda m: None), tomorrow)
                log(f'Prepared pack for {tomorrow}')
            except FileExistsError:
                pass
            except Exception:  # noqa: BLE001
                say((f'tomorrow-{tomorrow}', f'Tomorrow’s pack ({tomorrow}) could not be built', traceback.format_exc(),
                     'The server retries every 30 minutes. If it still fails at midnight, players get the starter bank.'))
        state = load_state(state_path)
        tries = state.get('previewTries', {}).get(tomorrow.isoformat(), 0)
        if target.exists() and state.get('preview') != tomorrow.isoformat() and tries < 3:
            pack = json.loads(target.read_text(encoding='utf-8'))
            write_rules(pack, log)
            try:
                judged_today = judge.accepted(get_pack(today))
            except Exception:  # noqa: BLE001 - the preview goes out anyway
                judged_today = []
            sent = notify(f'MIT Krillion questions for {tomorrow.strftime("%a %b %d")}',
                          preview_text(pack, state.get('supply'), judged_today), log)
            state['previewTries'] = {tomorrow.isoformat(): tries + 1}   # gives up after 3 failed tries
            if sent:
                state['preview'] = tomorrow.isoformat()
            save_state(state, state_path)
