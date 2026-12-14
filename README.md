# MIT Krillion

An independent daily trivia game for MIT. Start the app with Python 3.9 or later:

```sh
python3 server.py
```

Open <http://localhost:8000>. No build step is needed. Settings go in `.env` (never committed, never served):

| Setting | What it does |
|---|---|
| `GROQ_API_KEY` | lets the LLM propose new questions and check suggested answers |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM` | sends verification codes, alerts and previews |
| `ADMIN_EMAIL` | where URGENT alerts and the daily question preview go |
| `PRIVACY_CONTACT` | the address shown on the privacy page for deletion requests (optional) |
| `TRUST_PROXY=1` | only behind a reverse proxy: use the visitor address it forwards, for the request limits |

 The server binds to localhost by default and needs internet access to fetch new questions; responses are cached in `data/cache/`, and a stale copy is used if a source is briefly down.

## Daily questions and answers

The game works like Krillion. Answer sets are merged from real sources, and rarity is measured: how often an answer turns up in what MIT students write. Nothing in the daily rotation is hand-written. Every day has seven questions:

* **Five everyday questions** that anyone at MIT can answer without searching, for example "Name an MIT dorm", "Name a GIR", "Name a Course 6 (EECS) professor", "Name a frat at MIT" or "Name a study spot at MIT".
* **Two deeper questions** from different families: MIT people, hacks, history and Wikipedia lore, this week's MIT News, and catalog sections.

| Question | Answer source |
| --- | --- |
| Dorms | MIT Housing residences |
| Places to eat | MIT Student Life dining locations |
| GIRs | MIT catalog GIR table, with subject titles from the catalog |
| Course N professors and Course N classes (22 departments) | MIT catalog: every listed instructor and subject; old Course 6 numbers (6.006, 6.042, …) count |
| Study spots | MIT Libraries, Housing and Wikipedia's MIT buildings, plus places student bloggers say they study in (for example "studying in the …") |
| Frats, sororities, FSILGs, clubs, club sports | Wikipedia's MIT fraternities and sororities list; MIT Engage |
| Red Line stops | Wikipedia's Red Line stations category |
| People, hacks, lore, news | Wikidata, Wikipedia, IHTFP Hack Gallery, MIT News |

Whether a question is everyday or deep is measured, not labelled. A question is everyday when at least seven of its answers each appear in at least three MIT student blog posts. Everyday questions are spread across topics: at most one per-course professor or class question, one club question and one Greek-life question a day.

Questions never repeat. `generate_daily.py` skips any question whose id or prompt has been published before, any near-paraphrase of a published prompt ("Name a dorm at MIT" vs "Name an MIT dorm"), and any question where more than half of the answers already appeared in one earlier question. When unused everyday questions run short, deep questions fill the day. When fewer than seven never-asked questions remain, the generator stops with `OutOfQuestions` instead of reusing one. Check the runway often:

```sh
python3 generate_daily.py --inventory
```

### New everyday questions from an LLM

`propose_questions.py` uses an LLM the way Krillion does: it helps write prompts, and the facts still come from data.

1. The LLM sees one sourced answer pool, such as MIT Engage clubs, campus places, dining, a course's classes or hacks, plus the prompts already used. It proposes prompts that pick out part of the pool, such as "Name a hack that appeared in Lobby 7".
2. It answers with numbers from the pool, so it can't invent answers. A second pass drops any chosen answer that doesn't fit.
3. Proposals are rejected automatically if they have fewer than 7 answers, cover nearly the whole pool, paraphrase an existing prompt, or are about the data ("…whose Wikipedia title…") instead of MIT.
4. Everything that passes is approved automatically and joins the rotation. Answers are looked up in today's sources (anything no longer there is dropped), and rarity is still measured from student posts and player answers.

The server tops up the supply on its own (see "Daily emails and the 11-day supply" below). You can also run it by hand, hold proposals for review, or withdraw one:

```sh
python3 propose_questions.py --pools 4        # a few Groq calls; uses GROQ_API_KEY from .env
python3 propose_questions.py --review-first   # hold new proposals in pending.json instead
python3 propose_questions.py --review         # list held proposals; --approve ID or all
python3 propose_questions.py --reject llm:2e5a8ec694   # withdraw a proposal (held or approved)
```

The free Groq tier allows 8,000 tokens a minute, so each call shows the pool's 150 best-known answers and the script pauses between pools. Five everyday questions a day with no repeats needs about 35 new everyday questions a week. Sources that change on their own (MIT News each week, the catalog's instructors each term, new hacks and clubs) help, and the proposer does the rest.

### The familiarity corpus

`corpus.py` downloads the MIT Admissions blogs: about 7,900 posts written by students since 2004. It uses the site's public WordPress posts API, 100 posts per request; robots.txt allows this and excludes only search pages. Only plain text is kept, in `data/corpus/`, which is not served. Run it again to add new posts:

```sh
python3 corpus.py                       # fetch new posts (the first run takes about 80 requests)
python3 corpus.py "baker house" 6.006   # how many posts mention each phrase
```

Only distinctive aliases are counted: phrases, subject numbers, and words that aren't ordinary English. For example, "Baker House" counts but plain "baker" doesn't, and "Professor Bell" counts but "A. Bell" doesn't.

### Scoring: the most common answers score least

Answers are ordered from most to least common, and points climb with rarity: FROSH 10, SOPHOMORE 30, JUNIOR 60, SENIOR 85 and one BRASS RAT (100). Tier names live in the `TIERS` table in `app.js`. Commonness is measured:

* **Student mentions** (70% of the rank): how many MIT student blog posts mention the answer.
* **The source's own signal** (30%, and tie-breaks): Wikipedia pageviews for people and organizations; for classes, how many other classes require them; for instructors, how required their classes are; the Hack Gallery's "Best of" picks; MIT News tag counts.
* **Players' answers** override both once an answer has been offered to 25 players (`data/stats/answers.json`).

**The Brass Rat isn't simply the most obscure answer.** As in Krillion, it is the rarest answer that at least a few people actually know: at least two student posts mention it, or at least 1% of players name it. Answers nobody writes about are deep cuts worth 85. The results page shows the measure behind every answer.

Close spellings are suggested for the player to confirm, and so is a single distinctive word that fits exactly one answer. A full name matches a name written with initials: "Erik Demaine" counts for the catalog's "E. D. Demaine".

### Player answers and growing the lists

**The server runs each game.** The browser never sees a prompt before its round starts or an answer list before the game ends, and it never sends a score:

* `GET /api/daily` gives only the date, pack id and number of rounds.
* `POST /api/round/start` shows one prompt and starts its clock (3 seconds to read, then 25 to answer, plus 4 seconds for network delay). Asking again returns the same clock.
* `POST /api/round/answer` checks a typed answer on the server (close spellings, distinctive words and full names for initials, as before). A miss can suggest the answer to confirm; an answer after the clock counts as a timeout. After round 7 the server adds up the score and puts it on the leaderboard.
* `GET /api/game?player=<id>` returns the player's game so far, so a reload or a second tab continues where the server says, and a finished game cannot be replayed under the same id.
* `GET /api/answers?player=<id>` returns the full answer lists, only once that player has finished.

Games are kept in `data/stats/games/`. Picks and unaccepted answers feed rarity (`data/stats/answers.json`, `misses.jsonl`) without saying who typed them.

The results page fetches `GET /api/scores` and draws today's score curve with the player marked, plus "better than X% of today's players". Until real games pile up, the curve starts from an expected distribution computed from the pack itself (each round: a 15% miss rate, otherwise answers in proportion to how common they are). That counts as 30 games, so real scores take over quickly. The caption shows a player count only after 20 real games (`answer_stats.PRIOR_PLAYERS`, `MISS_RATE`).

What this does not stop: someone can play once under a throwaway id to see the answers, then again under another. The limit of 6 new games a day per network address slows that down; only accounts would stop it.

**Leaderboard.** The first time someone opens the game, it asks what the leaderboard should call them. The browser remembers that name and a random player id (`mitkrillion-player` in localStorage), so it works every day without an account, and the name can be changed from the start screen. The left panel shows today's top players; the results screen shows the player's own rank next to their score. Each player id plays once a day. Names are cleaned (at most 20 letters, numbers, spaces and a little punctuation) and escaped. `GET /api/leaderboard?player=<id>` serves it, and the data lives in `data/stats/leaderboard/`, which is not served. Only real players appear; the expected curve never does.

```sh
python3 review_answers.py                          # most common unaccepted answers, with the closest listed answer
python3 review_answers.py --alias wd:Q39246 "Feynman"   # accept a spelling for that answer from now on
python3 review_answers.py --stats                  # answers with the most player data
```

### Player-suggested answers

On the results page, each round has a **+** button after BRASS RAT. Players who finished today's game can use it to:

* see other players' suggestions for that question;
* upvote or downvote them (one vote each, not on their own suggestions; clicking a vote again clears it);
* add up to 5 suggestions of their own per question.

A suggestion that is already on the list is refused. Suggesting something someone else already suggested counts as an upvote. The data lives in `data/community/suggestions/YYYY-MM-DD.json`, which is not served.

At the end of the day the server's daily job runs `community.promote` on yesterday's suggestions. A suggestion with at least 3 upvotes, and more upvotes than downvotes, is handled like this:

* **A spelling of a listed answer** (for example "Barker" for "Barker Library") becomes an alias in `data/community/aliases.json`.
* **Anything else** is checked by the LLM against the prompt and dropped if it doesn't fit. It is then looked up on Wikipedia together with "MIT", and in the MIT student blogs, as evidence of how well known it is, and added to that question's answers in `data/community/answers.json`.

Added answers also join the answer pools that future LLM-proposed questions draw from.

```sh
python3 community.py --promote --date 2026-12-14   # promote a day by hand
python3 community.py --list                        # everything players have added
```

The web lookup uses Wikipedia's search API and the local student-blog corpus. A general web search (Google, Bing, Brave) would need its own API key.

### Add yourself (verified with an MIT email)

The results page has an optional **ADD YOURSELF** section. A player enters their @mit.edu address and gets a 6-digit code by email. Only `@mit.edu` is accepted. Codes expire after 15 minutes, allow 5 tries, and at most 3 are sent per address per hour. After verifying, they can add:

* display name, role (undergrad, grad, alum, staff, faculty), class year, course, and dorm or living group;
* clubs, with suggestions from MIT Engage;
* social links, optional and hidden unless they tick "show". Only LinkedIn, Instagram, GitHub or a website, and only https links.
* a separate opt-in to be an answer in a future question.

Saving requires a consent checkbox that says what the data is used for. Players can edit at any time, and **DELETE MY DATA** removes the profile, its sessions and any pending code. Nothing is taken from other sites.

How the game uses it:

* a line under the player's name on the leaderboard with course and year (for example `Course 6-3 · '27`);
* a profile anyone can open by tapping that name: role, course, year, dorm and clubs, plus links only if the player ticked "show". The leaderboard sends only this public card, never the email or player ids. Profiles saved under the earlier consent text (course and year only) show just course and year until they are saved again;
* club counts, an aggregate that never says who, available to improve answer lists (`profiles.club_counts`).

Privacy: the email address is never stored. Profiles are keyed by a keyed hash of it, using `data/profiles/secret.key`, which is created on first use. Codes and session tokens are stored hashed too. `data/profiles/` is never served and is git-ignored.

**Sending email** needs SMTP settings in `.env`:

```sh
SMTP_HOST=smtp.gmail.com      # or your provider (SendGrid, Mailgun, Postmark, ...)
SMTP_PORT=587
SMTP_USER=you@example.com
SMTP_PASSWORD=app-password
MAIL_FROM="MIT Krillion <you@example.com>"
```

Without them, the server prints each code in its terminal so you can test locally. The web page never shows it.

### Packs

The server prepares tomorrow's pack in the background after 6 pm Eastern and saves it to `data/packs-v2/YYYY-MM-DD.json`; otherwise the first request of the day builds it (a cold build can take a few minutes because Wikipedia rate-limits). Packs are immutable. To replace a day nobody has played yet (for example after the preview email shows a problem), run `python3 generate_daily.py --date 2026-12-15 --replace`: the old pack moves to `data/packs-retired/` and its questions still count as asked. If every source is unavailable, the server freezes a labeled, tier-validated starter pack for that day and emails an URGENT alert. The game needs the server: opening `index.html` on its own shows "can't reach the game server". For multiple server instances, use shared durable storage and a single generation job.

### Daily emails and the 11-day supply

Every 30 minutes the server's background job (`ops.py`) checks:

1. **Today's pack** exists. If it fell back to the starter bank, you get an URGENT email.
2. **The supply**, once a day: the next 11 days must each be able to get a full pack (five everyday questions and two deep ones) without repeating anything. `generate_daily.py --runway` runs the same check by hand; it simulates the picks without fetching anything. If fewer than 11 days are ready, the job asks the LLM for more (up to 3 rounds of 8 pools). If the supply is still short, you get an URGENT email listing each day and what the LLM managed.
3. **Tomorrow's pack**, from 6 pm Eastern. If it can't be built, you get an URGENT email; it is retried every 30 minutes.
4. **The preview**: once tomorrow's pack exists, `ADMIN_EMAIL` gets every question with its answers by tier, the supply count and the `--replace` command.

URGENT emails have the subject "URGENT FAILURE PLEASE FIX: …", say what happened, what players see meanwhile, and the error. Each problem is emailed at most once every 6 hours. What was done today is saved in `data/ops/state.json`, so restarting the server doesn't repeat the supply check or the LLM calls.

### Request limits

Every API request counts against a per-address limit, kept in memory only (`ratelimit.py`): 300 requests a minute overall; 6 new games a day; 120 rounds and 300 answers per 10 minutes; 20 suggestions and 120 votes an hour; 5 verification emails and 30 code checks an hour; 30 profile changes an hour. All verification emails together are capped at 250 a day, under Gmail's limit of about 500. A round also allows at most 40 wrong guesses. Over a limit, the API answers 429 with a message.

### Privacy

`privacy.html` (linked in the footer and the Add yourself section) says what is stored, who sees it, which outside services are involved and how to delete it. Set `PRIVACY_CONTACT` in `.env` to show an address for deletion requests.

## Deploying

The server only serves `index.html`, `privacy.html`, `app.js`, `styles.css` and `assets/`; everything else (including `.env`, packs and player data) is a 404.

1. Run it on a small server (any VPS, Fly.io or Render) with `python3 server.py --host 127.0.0.1 --port 8000` under a process manager (systemd, or the platform's own) that restarts it.
2. Put a reverse proxy with HTTPS in front (Caddy is the simplest: `your.domain { reverse_proxy 127.0.0.1:8000 }`) and set `TRUST_PROXY=1` in `.env`.
3. Code comes from git; `data/` does not (it holds answers and player data, so it is git-ignored). Copy `data/packs-v2`, `data/packs`, `data/packs-retired`, `data/proposals` and `data/community` to the server once (the never-repeat history depends on them), and back up all of `data/` regularly. `data/cache` and `data/corpus` rebuild themselves.
4. Copy `.env` to the server by hand. Never commit it.


## Review and publish a pack

```sh
# Generate a draft from the live sources.
python3 generate_daily.py --date 2026-12-14

# Inspect/edit data/drafts-v2/2026-12-14.json, then publish it.
python3 generate_daily.py --date 2026-12-14 --publish-draft
```

`--publish` generates and publishes without the review step. The validator rejects missing tiers, answers out of common-to-rare order, ambiguous aliases and untrusted source links. A published pack cannot be overwritten through the generator.

Run checks with:

```sh
python3 -m unittest discover -s tests -v
node tests/test_game.cjs
```

## Campus journey and credits

The beaver starts on the path toward Killian Court. Its position and the camera zoom are determined by the accumulated score out of 700; a timeout adds no distance, and only 700 reaches the closest view. Better answers travel farther in less time, with a distinct color and rank meter for each tier. A Brass Rat brings a beaver flip and confetti. The crowd on the steps waves as it comes into view, while water and drifting leaves provide ambient motion. Reduced-motion settings disable the effects, ambient motion and transition.

The background is a generated pixel-art interpretation of [MIT Killian Court](https://commons.wikimedia.org/wiki/File:MIT_Killian_Court.jpg) by Madcoverboy, licensed under [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/). It was generated with the built-in image-generation tool using the original photo as an architectural reference, then saved as `assets/charles-killian-vista.png`. It depicts an imagined riverfront view; it is not a geographically accurate photograph. The original photo is also retained locally as `assets/killian-court.jpg`.

The generation prompt was:

> Use case: stylized-concept. Create a single wide landscape background image for an MIT campus browser game, based on the supplied photograph as the architectural reference for MIT's Great Dome and Killian Court. Show a wide, zoomed-out view looking from the Charles River toward the recognizable Great Dome across the green lawn, with river water filling the lower third, graceful trees and small groups of students cheering on the Great Dome steps. Keep the dome centered and unobstructed; the river, lawn and entrance should lie along one continuous central approach so a game can smoothly zoom in toward the steps. Warm afternoon, breezy lively campus. Render the complete scene as richly detailed, polished pixel art for a cozy 16-bit game; gentle natural greens, slate-blue river, warm limestone, small touches of MIT cardinal red. No text, logos, watermarks, borders, UI, or central foreground character. This image is a background: retain readable scenery across the frame.
