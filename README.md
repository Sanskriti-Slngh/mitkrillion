# MIT Krillion

An independent daily trivia game for MIT. Start the app with Python 3.9 or later:

```sh
python3 server.py
```

Open <http://localhost:8000>. No build step is needed. Settings go in `.env` (never committed, never served):

| Setting | What it does |
|---|---|
| `GROQ_API_KEY` | the fallback LLM (free tier): used when OpenAI is over budget, failing or not set |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM` | sends verification codes, alerts and previews |
| `ADMIN_EMAIL` | where URGENT alerts and the daily question preview go |
| `LIQUID_API_KEY` | lets Liquid's d1.3 judge typed answers that are not on a question's list (see "Answers not on the list") |
| `LIQUID_MODEL` | optional: `d1.3` (default) or `d1.3-ultra` |
| `OPENAI_API_KEY` | the main LLM (gpt-4.1-mini): discovery, reviews, evidence checks and the judge's "what counts" notes, while spending stays under the budgets below; past them, or when an OpenAI call fails, Groq takes over. Every OpenAI call is recorded in `data/ops/llm-spend.json` |
| `OPENAI_DAILY_BUDGET`, `OPENAI_MONTHLY_BUDGET` | dollars (default 0.50 and 10.00) |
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

Whether a question is everyday or deep comes from its editorial review: everyday when the reviewer scores its accessibility ("could an ordinary MIT student name an answer within 25 seconds?") at 7 or more out of 10, deep otherwise (`quality.EVERYDAY_ACCESSIBILITY`). Only a question not yet reviewed falls back to the corpus measure: everyday when at least seven of its answers each have a familiarity of at least 3 (about three mentions across the student blogs, The Tech and H2GAMIT; see below); unreviewed questions are not published anyway. Everyday questions are spread across topics: at most one question per topic a day (two for clubs), and among passing questions the best-reviewed come first, with a penalty for a topic or course department used in the past 7 days.

Questions never repeat. `generate_daily.py` skips any question whose id or prompt has been published before, any near-paraphrase of a published prompt ("Name a dorm at MIT" vs "Name an MIT dorm"), and any question where more than half of the answers already appeared in one earlier question. When unused everyday questions run short, deep questions fill the day. When fewer than seven never-asked questions remain, the generator stops with `OutOfQuestions` instead of reusing one. Check the runway often:

```sh
python3 generate_daily.py --inventory
```

**Question style.** Questions should be answerable from MIT life, not from knowing a date:

* hacks are asked by decade ("Name an MIT hack from the 2000s"), never by single year;
* people questions are never split by birth year;
* classes can be asked by a word in their titles ("Name a Course 2 class with “Design” in its title"), built from the catalog: one question per distinctive word shared by at least 8 titles, and at most one such question a day;
* at most two club questions a day (each covers its own Engage category), and one of every other topic.

### Discovery pipeline v2: knowledge-driven (`retrieval.py`, `knowledge.py`, `patterns.py`, `explore.py`)

Built from `MIT_Krillion_Discovery_Pipeline.md`. Discovery no longer searches the corpus from scratch for each question; it keeps what it learns.

1. **Passage index** (`retrieval.py`): every document of the corpus split into ~200-word passages at sentence boundaries (93,448 from 25,491 documents), each with its source, URL, date and title. Exact terms through SQLite FTS5 (BM25; course numbers and names work), meaning through BGE-small embeddings run locally (fastembed/ONNX, no API), fused by reciprocal rank. Incremental: unchanged documents (content hash) are never re-read. `python3 retrieval.py --build` (first run ~1 hour), `python3 retrieval.py "late night food"`.
2. **Knowledge layer** (`knowledge.py`, SQLite): 48 topic clusters (k-means on the embeddings, labelled by an LLM, centroids kept so new passages join existing clusters); entities and facts an LLM reads from passages (a fixed set of predicates such as `is_a`, `located_in`, `used_for`, `occurs_during`; each fact tied to its passage; names must appear in it). Each discovery round reads 80 more passages from the least-explored clusters, so knowledge grows over months. Verified answers are recorded back as supported facts.
3. **Question frontier** (`patterns.py`): ideas from mined patterns (a category or relation shared by 5+ distinct entities, and conjunctions such as restaurants located in Central Square; the entities become seed answers), from LLM proposals over coherent samples of the least-explored clusters, and from expanding questions that worked. Each idea gets the spec's priority (accessibility, entertainment, novelty, support, MIT specificity, underexplored bonus, ambiguity penalty); near-paraphrases of existing questions (embedding similarity ≥ 0.90) and ideas whose seed answers mostly repeat an existing question are dropped. The owner's list, player-answer ideas and neighborhood ideas stay as extra seeds; the queue is ordered by priority.
4. **Iterative answers** (`explore.py`): seeds, then rounds of retrieve → extract (an LLM lists what the passages name that fits; the name must be in them) → verify; each verified answer becomes a new search lead. Stops on budget (10 LLM and 220 Liquid calls a question), an empty frontier or two rounds without a new answer. Evidence: the passages that actually name the candidate, most relevant to the question first; OpenStreetMap for place questions; Wikipedia when those show nothing. Verdicts: `supported` (≥0.7), `contradicted` (≤0.15), `insufficient` (one targeted retry with more evidence, then left out, not rejected for good), `retry` (network errors are never factual rejections). Names merge only when they are the same entity, never by substring.

The weekly refresh also updates the passage index and assigns new passages to clusters. Without the index, discovery falls back to the single-pass method below.

### Experience-first questions (`discover.py`)

**Since 2026-12-15 these are the game's only questions** (plus questions about players who opted in). The data-first generators described below (course catalog, Wikidata people, MIT Engage clubs, hacks, campus lore, slang) and the pool-based LLM proposer are switched off with `DATA_SOURCE_QUESTIONS = False` in `families.py`; their code and reviews are kept, so setting it to `True` brings them back. Every supply top-up round is discovery (`DISCOVER_PER_DAY = 10` per round, up to 2 rounds a day).

The other generators are data-first: take a sourced list and ask what its members share. That is reliable but yields questions like "Name an MIT residential-life group". `discover.py` works the way a person writes a good question: start from what students live and write about, then find and verify answers.

1. **Ideas**: the owner's own list (`data/proposals/question-ideas.txt`, read every round, so new lines are picked up), editors' suggestions, new ideas an LLM draws from excerpts of student writing, and new ideas it draws from what players answered on questions already played (`player_ideas`: correct answers the lists missed, the most-picked answers and suggestions, e.g. many bubble tea shops under a Central Square question suggest "Name a bubble tea shop near MIT"). Each idea records its `origin`.
2. **Sharpen**: an LLM turns each idea into a crisp prompt, a rule for what counts (the same rule the live answer judge uses), and the phrases students would write about it ("free food", "Central Square"). Ideas whose answers can't be checked ("a recurring complaint"), need one narrow year, or repeat an existing question are dropped.
3. **Candidates**, from several sources so no answer depends on what one LLM recalls, merged into one candidate per thing (other spellings become aliases):
   * an LLM's brainstorm, reading excerpts of student writing found with the question's phrases;
   * names that keep turning up within a few sentences of those phrases in at least 2 documents of student writing (`writing_candidates`);
   * for a question about places in one area (the editor gives the area, OpenStreetMap tags such as `amenity=restaurant` and a radius): the named places of those kinds there, from OpenStreetMap (`places.py`: Overpass, or Nominatim when every Overpass server is down; cached);
   * answers players gave on played questions with the same or a similar prompt (content-word overlap): the ones the judge accepted and the ones they suggested.
4. **Verify**: each candidate is judged by Liquid's d1.3 from evidence alone, never its memory. The evidence depends on what is being checked: for a place in an area, student writing that mentions it within a few sentences of the area's own name, and its OpenStreetMap record (kind, address, distance, official website); otherwise, writing near the question's phrases. When neither shows anything, its Wikipedia article, on any topic. A bare mention is not enough: students write about Cambridge Brewing Company, but it is in Kendall Square, not Central. Each kept answer's rarity comes from how often students write about it, and each answer records which sources found it (`found_by`).

Each round also adds a few neighborhood ideas ("Name a bakery in Inman Square", "Name a bar in Harvard Square"): 18 neighborhoods MIT students go to times 15 kinds of places, in a rotation (`NEIGHBORHOODS`, `PLACE_KINDS` in `discover.py`). The brainstorm is told never to invent plausible names to pad its list. Boston and Cambridge questions are welcome: Central Square, Kendall, Harvard Square, the North End and the T are familiar territory for MIT students. In a test, "Name a restaurant in Central Square." got 113 candidates (42 from the LLM, 53 from OpenStreetMap, 23 from student writing) and 58 verified answers. Most of the LLM's own guesses were elsewhere in Boston and were rejected; Toscanini's came from student writing alone.
5. Questions with 6 or more verified answers (six fill the tiers with one FROSH; the answer judge accepts other correct answers during play) go to `data/proposals/discovered.json` and then through the same editorial review as every other question. Correct answers the list missed are caught by the answer judge when a player types them.

**The idea queue.** Every idea has a status in `data/proposals/discovered-tried.json`: `proposed` (not sharpened yet), `queued` (a good question waiting for answers), `retry` (finding answers failed for a temporary reason, such as a timeout; up to 3 tries), `verified` (saved) or `rejected` (dropped by the editor, a duplicate, fewer than 8 verified answers, or 3 failed tries). Only `verified` and `rejected` are final. Each run works through the queue oldest first, and draws and sharpens new ideas only when the queue is shorter than that run's limit (the daily job does 4), so nothing is sharpened twice or dropped unprocessed.

**Evidence is kept with every answer.** Each discovered answer stores a `verification` record: `status` (`supported` or `unsupported`), the judge's `confidence`, the `method` (student writing or Wikipedia article), the `evidence` the judge was shown (up to 3 passages, each with its source, the actual post, article or Wikipedia page URL, title and publication date), `verified_at` and `validator_version`. The answer's link is that actual page, not a search. The corpus index keeps every document's link, date and title for this. Answers marked `unsupported` leave the game. To check a question again (a disputed answer, old evidence, or a question saved before evidence was kept):

```sh
python3 discover.py --run --budget 2    # needs LIQUID_API_KEY, and OPENAI_API_KEY (else GROQ_API_KEY)
python3 discover.py --show              # saved questions with each answer's mention count
python3 discover.py --queue             # the idea queue: counts by status and what is waiting
python3 discover.py --reverify disc:fcb9e8899c   # check one question's answers again and store fresh evidence
python3 discover.py --reverify all
```

When the 7-day supply runs short, the daily job tries 4 experience-first questions first, then the pool-based proposer below.

### New everyday questions from an LLM

`propose_questions.py` uses an LLM the way Krillion does: it helps write prompts, and the facts still come from data.

1. The LLM sees one sourced answer pool, such as MIT Engage clubs, campus places, dining, a course's classes, hacks or MIT slang (shown with each term's meaning), plus the prompts already used. It proposes prompts that pick out part of the pool, such as "Name a hack that appeared in Lobby 7".
2. It answers with numbers from the pool, so it can't invent answers. A second pass drops any chosen answer that doesn't fit.
3. Proposals are rejected automatically if they have fewer than 7 answers, cover nearly the whole pool, paraphrase an existing prompt, are about the data ("…whose Wikipedia title…") instead of MIT, or pick answers by a generic word in their names ("an MIT club with “Club” in its name", "Name an MIT society" when every answer is a "… Society"). A word in a class title is fine: "a Course 22 class that mentions “Energy”" says what the classes cover.
4. Everything that passes is approved automatically and joins the rotation. Answers are looked up in today's sources (anything no longer there is dropped), and rarity is still measured from student posts and player answers.

The server tops up the supply on its own (see "Daily emails, the 7-day supply and the weekly fetch" below). You can also run it by hand, hold proposals for review, or withdraw one:

```sh
python3 propose_questions.py --pools 4        # a few Groq calls; uses GROQ_API_KEY from .env
python3 propose_questions.py --review-first   # hold new proposals in pending.json instead
python3 propose_questions.py --review         # list held proposals; --approve ID or all
python3 propose_questions.py --reject llm:2e5a8ec694   # withdraw a proposal (held or approved)
```

The free Groq tier allows 8,000 tokens a minute, so each call shows the pool's 150 best-known answers and the script pauses between pools. Five everyday questions a day with no repeats needs about 35 new everyday questions a week. Sources that change on their own (MIT News each week, the catalog's instructors each term, new hacks and clubs) help, and the proposer does the rest.

### Editorial and factual checks

A question is published only when two separate checks pass, and never without them (if no LLM is available, unreviewed questions wait; the 7-day supply counts only questions that passed).

**Editorial (`quality.py`).** An LLM reviews each question once, each dimension 0–10:

| Dimension | Weight | Floor |
|---|---|---|
| accessibility: can an ordinary student answer in 25 seconds? | 25 | |
| entertainment: fun to answer and compare? | 25 | 6 |
| MIT specificity: does going to MIT help? | 20 | |
| answer diversity | 10 | |
| clarity: can a student tell at once what counts? | 10 | 5 |
| depth: a progression from obvious to insider answers? | 10 | 4 |

A question needs a play score of at least 65 out of 100 and every floor. It is also rejected for administrative wording ("residential-life group") or an unnecessarily specific detail (one year, one obscure place). Correctness is scored separately and is mandatory (below). A verdict holds only for the exact wording, answer list, spellings and rubric version it reviewed; if any changes, the question is reviewed again.

**Discovered questions are reviewed as games only.** Their answers were each checked against stored evidence (student writing, OpenStreetMap, Wikipedia), so the reviewer is told not to judge facts and scores only accessibility, entertainment, specificity, diversity, clarity and depth (`VERIFIED_RUBRIC` in `quality.py`). An LLM's memory is not evidence: Groq's model has called Random Hall "not an actual MIT residence" and dropped a dining-hall question's other scores because it doubted New Vassar. Answers the reviewer still doubts are listed in the evening email with the command to re-check them against evidence (`discover.py --reverify`); they change neither the score nor the list. Each review records the model that wrote it (`model`) and which rubric it used.

**Factual (`facts.py`).** The reviewer's memory is not evidence: it has called Richard Feynman, Kofi Annan and Buzz Aldrin non-alumni, and missed recent Nobel prizes. So when it doubts answers, it names them, and each one is checked against retrieved text (the answer's Wikipedia article or source page) by a model told to use only that text: supported, contradicted, or insufficient. Contradicted and insufficient answers are removed. With fewer than 7 left, the question is not published.

Pack building reviews a candidate the first time it comes up; the daily job reviews about 50 waiting questions and fact-checks 5 a day with Groq. Verdicts, disputes, evidence quotes and removed answers are in `data/proposals/quality.json`.

```sh
python3 quality.py --show                    # every verdict, lowest play score first
python3 quality.py --block SPEC_ID           # never publish it
python3 quality.py --allow SPEC_ID           # publish it anyway
python3 quality.py --catch-up --budget 8     # one-off: review and fact-check everything with OpenAI (OPENAI_API_KEY in .env)
```

The catch-up counts tokens from each response and stops at about the budget. Set `OPENAI_MODEL` to choose the model (default `gpt-4.1-mini`).

**Checks against official sources.** Greek-life questions come from MIT Student Life's FSILG directory: its fraternity and sorority sections for "Name a frat/sorority at MIT", and its Dormant/Closed section for former groups (Wikipedia only adds spellings such as Greek letters). FSILG answers from MIT Engage leave out governing councils. Classes that share a title (2.14 and 2.140) are one answer. Catalog instructor questions say "someone who teaches a Course 18 class", which is what the catalog shows. People questions include only real people (Wikidata also says Tony Stark went to MIT). Vague categories ("a piece of MIT student life", "something from MIT history") are not questions.

**The Brass Rat.** It is the rarest answer that at least a few students mention. When no rare answer is mentioned that often, it is the rarest answer mentioned at least once, and failing that the rarest on the list; the question's scoring note says which, so the definition is never stretched silently.

### Campus and Boston geography

Four questions about where things are, each from its own source. A source that fails only drops its own question.

| Question | Source | Rarity |
|---|---|---|
| Name a sculpture or public artwork on MIT's campus. | MIT List Visual Arts Center public art collection; works in its Architecture collection (Kresge, the dorms) are left out, and so are news cards | the artist's full name anywhere; titles (often everyday words like "Here-There") only in posts about art |
| Name an MIT graduate residence. | MIT Graduate Housing: the residences it links with "Details" | student mentions |
| Name a bridge over the Charles between Boston and Cambridge. | Wikipedia's list of crossings, from the harbor up to the Watertown Dam (the basin past MIT); tunnels and dams are left out. Nicknames come from Wikipedia redirects ("Smoot Bridge", "Mass Ave Bridge") | student mentions |
| Name a country or region where MISTI sends MIT students. | MISTI's Locations menu; joint programs are split ("Argentina & Uruguay") | mentions in posts that also mention MISTI |

Makerspaces were considered, but MIT's current list (make.mit.edu, design.mit.edu) is only available through a JavaScript app or behind a bot check, and the Project Manus site is an outdated archive.

### MIT slang

"Name a piece of MIT slang or jargon." takes its answers from the glossary in How to Get Around MIT (H2GAMIT), written by students. The glossary also lists generic words (professor, GPA) and a few crude ones, so each term counts only after a one-time LLM check keeps it. The LLM can drop terms but never add any, and a word filter blocks crude terms even if the check let them through. Without the check there is no slang question.

```sh
python3 propose_questions.py --glossary   # one time; only new glossary terms are checked on later runs
```

The results are in `data/proposals/glossary-fit.json` (`{"term": true or false}`). Edit a value to overrule the LLM. Slang such as "tool" or "punt" is ordinary English elsewhere, so a term's rarity counts only the student posts and Tech articles that talk about MIT lingo (slang, jargon, lingo, vocabulary, glossary). Each answer in the results shows the glossary's definition.

### The familiarity corpus

`corpus.py` keeps plain text from three public sources, each allowed by its site's robots.txt, in `data/corpus/` (not served, not in git). The text is only counted, never shown:

| Source | What | How it is fetched |
|---|---|---|
| `admissions` | MIT Admissions blogs: about 7,900 posts written by students since 2004 | the site's WordPress posts API, 100 posts per request |
| `thetech` | The Tech, MIT's student newspaper, from 2006 (volume 126) on: news, campus life, opinion, arts, sports | the issue index, then each issue's article pages, one page a second; resumable, each issue is saved as it is read |
| `h2gamit` | How to Get Around MIT, the student guide: about 30 chapters including housing, hacking, activities and a slang glossary | the chapter pages on web.mit.edu, replaced on each run |

```sh
python3 corpus.py                       # fetch what is new in every source (The Tech's first run takes a couple of hours)
python3 corpus.py --source thetech      # one source (or a comma-separated list)
python3 corpus.py "baker house" 6.006   # how many documents mention each phrase
```

Familiarity is counted in blog-post units: each blog post mentioning an answer counts 1; each Tech article counts 1, scaled down when the Tech archive is bigger than the blogs (so neither source wins by size alone, and a partly fetched archive never counts extra); a mention anywhere in H2GAMIT adds 3. Answer details say where an answer was found, for example "Mentioned in 12 MIT student blog posts, 30 Tech articles and H2GAMIT".

Only distinctive aliases are counted: phrases, subject numbers, and words that aren't ordinary English. For example, "Baker House" counts but plain "baker" doesn't, and "Professor Bell" counts but "A. Bell" doesn't.

### Scoring: the most common answers score least

Answers are ordered from most to least common, and points climb with rarity: FROSH 10, SOPHOMORE 30, JUNIOR 60, SENIOR 85 and one BRASS RAT (100). Tier names live in the `TIERS` table in `app.js`. Commonness is measured:

* **Student mentions** (70% of the rank): familiarity from the student blogs, The Tech and H2GAMIT.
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

### Statistics for answers the judge accepted

An answer the judge accepts that was not on the list gets its own answer id (`judged:QUESTION_ID:name`) in `data/stats/answers.json`, so its rarity is measured like a listed answer's, and a line in `data/stats/judged-answers.jsonl` (question id, answer id, `new_verified` or `listed_by_judge`, points, response time; no player id). `data/stats/questions.json` counts each question's finished rounds, listed answers, new verified answers and timeouts; `answer_stats.incompleteness()` turns that into the share of correct answers each list missed, which the evening email shows for the day's questions.

### Sound (`sounds.js`)

Every sound is made in the browser with the Web Audio API, so there are no audio files. Nothing plays until the player clicks or types, because browsers do not allow it.
* Effects: a rising chime for a right answer, longer and brighter for rarer tiers (sparkles for the Brass Rat); a soft low "bonk" for a miss; a quiet blip when an answer goes to be checked, and a softer one if that check comes back wrong; a falling three-note time's-up; a tick in the last five seconds; a fanfare on the results page that grows with the score; a bigger one with confetti pops for #1, and a small cheer for the top five.
* Music, on by default: a light loop (C, Am, F, G at 92 beats a minute: a soft bass and a gentle arpeggio) on every screen, starting with the player's first click or key. It steps back under each effect and goes quiet when the tab is hidden.
* The ♫ button under the menu cycles music and effects → effects only (♪) → off (✕), remembered on the device.

### Answers not on the list: search-first verification (`verifier.py`)

The live judge no longer asks a small decision model to judge from whatever evidence happened to turn up. It is two separable parts:

1. **Evidence:** student-writing passages that actually name the answer, most relevant to the question first (`retrieval.py`); its Wikipedia article only when the title is the answer; and, when those do not settle it, a web search: Brave (`BRAVE_API_KEY`), else Tavily (`TAVILY_API_KEY`), else OpenAI's web search tool with the OpenAI key. Capped at `VERIFIER_SEARCHES_PER_DAY` (300) a day.
2. **Adjudication:** `VERIFIER_MODEL` (gpt-5.4-mini) checks the evidence against the question's explicit criteria ("It is a food truck." "It operates on or near the MIT campus.", written once per question) and returns supported / contradicted / insufficient per criterion with the evidence it cites, whether the player meant a listed answer, and how familiar the answer is (which sets its tier; never the Brass Rat). Valid only when every criterion is supported by cited evidence.

Verdicts are cached per question and entity (valid 180 days, invalid 30, insufficient 2) and evidence per entity (30 days), so a popular guess is checked once. Answers still insufficient after the web go to `data/judge/review.jsonl` and the evening email, and count as misses. In tests: Roxy's (food truck, from The Tech: "started off as a food truck"), MIT Mirchi (team, from MIT's club page), Clover and Random Hall accepted; Dunkin' Donuts as a food truck and Harvard Yard as a dorm rejected; 2.5-4.5 s each. `python3 benchmark_judge.py` measures it on labelled answers (`data/judge/benchmark.json`; `--liquid` for the old judge, `--effort low` for another reasoning effort; each run uses an empty cache).

**Exact checks first** (`exact_checks.py`). Where correctness is a lookup, no model is asked:
* "Name a stop on the MBTA Red Line": the MBTA's own station list per line (public API, cached 30 days). Government Center is rejected ("on the Blue and Green Line"), Shawmut accepted.
* "Name a restaurant / café / bar in Central Square": where OpenStreetMap puts the place. Within 500 m of the square and of the asked kind, it is accepted. If every location is more than 800 m away, it is rejected: Legal Sea Foods is 1.4 km from Central Square (it is in Kendall), and Cheers is 4.4 km from Harvard Square.
* Anything unclear goes to the judge as before: no such station, a place not on the map, between 500 and 800 m, or mapped as another kind.

**Daily numbers** (`answer_stats.judge_metrics`, in the evening email). Every typed answer is logged with how it was decided (list, saved, exact, cached, local, web, unavailable, not judged) and the server's time. The email compares the day with the targets: above 90% decided without a model call, below 2% needing the web, median below 100 ms, and judge plus pre-check spending below $0.50. The OpenAI ledger labels that spending (`propose_questions.purpose`) apart from discovery's.

**Speed.**
* The model calls run without reasoning (`VERIFIER_EFFORT`, default `none`): about 1 s a check instead of 2-4 s, and a web search about 3.5 s instead of about 9.
* **Nightly pre-checks** (`judge.precheck`, ops step 6): for today's pack and, once it is built, tomorrow's, one model call lists about 12 answers players are likely to type that are not listed, both the missing right ones and the common wrong guesses (Harvard Yard, Einstein, Dunkin). Each gets the full check ahead of time (the web only when our own evidence is not enough), 4 at a time, most likely first. The night’s spending is capped at `VERIFIER_PRECHECK_DOLLARS` ($0.50), shared evenly by the questions (about 0.3¢ of OpenAI a guess; Tavily searches are counted against its own stop). A player who types one of them gets the saved verdict at once. Each question is pre-checked only once (`data/judge/prechecked.json`), and private questions never.
* **The local preflight** (`preflight.py`) runs before any Wikipedia, web or model request, at submit time and in every check, in a few milliseconds:
  * JUNK: non-answers ("idk", "pass"), a held-down key ("aaaa"), keyboard strings even out of order ("qwe", "qwt", "etryuio": all from one row), random strings. Keyboard and random strings count only when student writing never contains them.
  * UNDERSPECIFIED (the player is told "Be more specific: ..."): words copied from the question ("red", "line" for the Red Line question, "club" for the club sports question); a bare first name where the answers are people ("john", "rebeca", "rebbeca"); a very common English word where the answers are people ("clock" for a Nobel winner). Elsewhere common words go to the check, since companies and places are often common words (Intel, Apple, Toast, Random Hall).
  * PLAUSIBLE_ENTITY: everything else. Anything known is never stopped: the question bank's answers and aliases, the knowledge layer's entities, MBTA stations, multi-word names in student writing, and surnames of people in the bank ("Shannon", "Artin").
  * Measured: none of the 3,354 real answers (every listed answer and alias, each against its own question, and every labelled real answer) is stopped. Of the 14 answers a player sent to checks on Dec 15, 12 would now be stopped, and 11 of the 12 web searches avoided.
  * Wrong-category answers ("pizza" for an a cappella group) are not stopped: real answers (people's names especially) sit as far from their question, by embedding similarity, as wrong ones do (654 real against 483 clearly wrong), so they go to the check.
* **Settled verdicts are permanent facts** (`verifier.remember` / `recall`). Every VALID, LISTED (a typo or nickname of a listed answer) or INVALID verdict, from the judge or an exact check, is kept in `data/judge/facts.sqlite` forever: not tied to a rules version, never expiring, surviving restarts and crashes. `data/judge/facts.jsonl` is the full history, only appended to. A fact is checked right after the instant checks, at submit time too, so an answer settled once is settled for good. Failed searches and unsettled ("not enough evidence") results are never facts.
  * Facts are part of the source: an accepted answer joins its question's answer list in every pack built afterwards (with its source link and "Accepted by the answer judge on DATE"), and a typo or nickname becomes an alias of the listed answer (`families._add_judged_facts`). The results page's "Also accepted" line shows every answer ever accepted for the question, not just today's.
  * Exact checks outrank facts (an MBTA line beats a stored judgment). The owner can retract a fact the judge got wrong: `python3 verifier.py --forget QUESTION_ID ANSWER` (logged as RETRACTED).
* **The order of a check** (`verifier.decide`): preflight, exact checks and saved verdicts, our own evidence (student writing, then at most two Wikipedia searches and the article only when a result's title names the answer), the judge, and only when that evidence is not enough a web search and the judge again. Each stage's time is logged with the check (`preflight_ms`, `exact_cache_ms`, `corpus_retrieval_ms`, `wikipedia_ms`, `adjudication_ms`, `search_provider`, `web_search_ms`, `total_verification_ms`), apart from the submit reply's time. Tavily returns 3 results (`TAVILY_RESULTS`): 1 result was no faster (median 0.81 s against 0.82 s) and gave a fifth of the evidence. With Brave, the snippets come first and at most one page is fetched, only when no snippet names the answer.
* **Typos of listed answers settle at once**: when the spelling correction against the question's own answers ("macgreggor" -> MacGregor) names a listed answer, no model is asked.
* **Play never waits for a check** (`judging.py`). At submit time the server settles an answer only from what needs no request: the list, a verdict saved earlier in the pack, the verifier's cache (often filled by the nightly pre-check), or an exact check on cached data (`judge.quick`). Anything else is queued and the player is told at once that it is being checked: the input stays open, the 25-second clock keeps running, and the player can keep guessing or press MOVE ON. Background workers (6 at a time) run the full judge and settle every player waiting on that answer.
  * A round scores its **earliest valid answer by server time**, whatever order the checks finish in. A later answer on the list ends the round at once, with a provisional score, until the earlier check is done. A check that comes back right while the round is still open ends the round.
  * The results page and the leaderboard show scores as provisional (`*`) until every check is done, and update on their own (the browser asks every 1.5 s while anything is pending; the leaderboard and score histogram move with the score).
  * One check per pack, question and typed answer, however many players type it. Jobs are kept in `data/judge/jobs.sqlite`, so a restart loses nothing. Limits: 6 pending answers per player per round and 25 per day; a check running over 90 s is tried again; past `JUDGE_DAILY_DOLLARS` ($1) checks wait instead of running.
  * A failure (the judge or a search could not be reached, or the day's search cap was hit) is never a verdict. The check is tried again after 15 s, 1 min, 5 min, then every 15 min. Only after 36 hours is it left "unresolved": no points, but not called wrong, and listed in the evening email.
  * `python3 benchmark_latency.py` measures the reply to a submission apart from the checks (several simulated players, real judge, empty cache).

### Answers not on the list

Our answer lists are good samples, not complete answer keys, so a correct answer we never collected must not score zero. When a typed answer matches nothing on the list, `judge.py`:

1. **Corrects the spelling** word by word: first against the words of the question's own answers ("mcormick" → "mccormick"), then with pyspellchecker's English dictionary, but never a word MIT students write (in 3+ corpus documents: "taqueria" stays). English alone would turn "maseeh" into "master".
2. **Gathers evidence:** the answer's own Wikipedia article (found with the question's key words, skipping disambiguation pages, and keeping its sentences about where someone studied, MIT, and founding and place first), the question's source page, and, only when Wikipedia has no article, student writing. Student writing always gives the mention counts used for the answer's tier.
3. **Asks Liquid's d1.3** (a decision model: it only picks labels, it never writes text) in one call:
   * `meant`: which listed answer, if any, the player meant (a typo or nickname). 75%+ scores as that answer.
   * `reading`: as typed, or the spelling suggestion?
   * `valid`: yes or no, does it satisfy the question under its "what counts" note? Accepted at 70%+.
   * `tier`: if valid, FROSH, SOPHOMORE, JUNIOR or SENIOR, compared with the listed answers and mention counts. **The Brass Rat is never awarded by the judge**: it stays the one fixed answer.
4. **Saves the verdict** in `data/stats/judged/DATE.json`, so everyone who types the same thing gets the same result.

The note on **what counts** for each question (studied at MIT versus only worked there, current versus former, a group versus its building...) is written once per pack by an LLM (`data/judge/rules.json`) and shown in the daily preview email, with the answers the judge accepted that day, for the owner to check. It never requires an answer to be in our sources.

Tested on the "MIT alum who won a Nobel Prize" question: real alumni missing from our list (Simon Johnson, Oliver Williamson, Michael Rosbash) are accepted; typos ("Ester Duflo", "Richard Feinman") become the listed answer; MIT faculty who did not study there, other laureates, jokes and "ignore the rules" are rejected.

Limits: each player gets at most `judge.PER_ROUND` (6) judged answers per round; Wikipedia lookups are cached for 30 days; if Wikipedia or Liquid cannot be reached, the answer is a plain miss and nothing is saved (it is judged properly next time). Without `LIQUID_API_KEY` the game works exactly as before. A judgment takes about 0.5 to 1.5 seconds; the player sees "Checking that answer…".

```sh
python3 -m pip install --user pyspellchecker   # optional: English spelling fixes (MIT-word fixes work without it)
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
* club counts, an aggregate that never says who (`profiles.club_counts`): a club counts once at least 3 players list it, and nothing counts until 20 players have listed clubs. The counts join the rarity of MIT Engage's club questions (a club many players are in scores less), and once 10 clubs qualify they make their own question, "Name an MIT club or student group." (`families.player_club_specs`; a club outside Engage's directory needs student writing to mention it too, so joke entries stay out; a new edition each time the number of clubs doubles);
* questions about players, only from those who ticked "I'm happy to be an answer" (`families.player_people_specs`): "Name a member of …", "Name someone who lives in …", "Name someone in Course …", "Name someone in the MIT Class of …", once 8 such players share a club, dorm, course or class year. Their names never go to an LLM: these questions skip the editorial review (they pass as deep questions in the middle of the ranking), the judge's rules and the judge itself, and they take no player suggestions.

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

The server prepares tomorrow's pack in the background after 6 pm Eastern and saves it to `data/packs-v2/YYYY-MM-DD.json`; otherwise the first request of the day builds it (a cold build can take a few minutes because Wikipedia rate-limits). Packs are immutable. To replace a day nobody has played yet (for example after the preview email shows a problem), run `python3 generate_daily.py --date 2026-12-15 --replace`. A future day's pack (nobody has played it) moves to `data/archive/unplayed/` and its questions stay available; a day already played moves to `data/packs-retired/`, and its questions count as asked. If every source is unavailable, the server freezes a labeled, tier-validated starter pack for that day and emails an URGENT alert. The game needs the server: opening `index.html` on its own shows "can't reach the game server". For multiple server instances, use shared durable storage and a single generation job.

### Daily emails, the 7-day supply and the weekly fetch

Every 30 minutes the server's background job (`ops.py`) checks:

1. **Today's pack** exists. If it fell back to the starter bank, you get an URGENT email.
2. **The supply**, once a day: the next 7 days (`SUPPLY_DAYS` in `ops.py`) must each be able to get a full pack (five everyday questions and two deep ones) without repeating anything. `generate_daily.py --runway` runs the same check by hand; it simulates the picks without fetching anything. If fewer than 7 days are ready, the job asks the LLM for more (up to 2 rounds of 8 pools, about 64 of the free Groq tier's 100 daily requests; if Groq's daily cap is reached, the job stops waiting and says so in the alert). If fewer than 4 days are still ready (`ALERT_DAYS` in `ops.py`), you get an URGENT email listing each day and what the LLM managed; between 4 and 7 days the job keeps topping up without emailing. More than 7 days in stock is fine; the job just stops asking.
3. **Tomorrow's pack**, from 6 pm Eastern. If it can't be built, you get an URGENT email; it is retried every 30 minutes.
4. **The preview**: once tomorrow's pack exists, `ADMIN_EMAIL` gets every question with its answers by tier, the supply count and the `--replace` command.
5. **Knowledge**, once a day: 80 more passages are read into the knowledge layer (`KNOWLEDGE_PER_DAY`), from the least-explored topic clusters, whatever the supply, in the background (about a cent).
6. **New student writing**, once a week (`CORPUS_EVERY_DAYS`): `corpus.py`'s fetch runs in a background thread for every source (new admissions blog posts, new Tech issues, the current How to Get Around MIT), the word index is rebuilt, and the answer judge switches to it. Discovery's ideas still come mostly from the whole archive; 6 of the 60 passages it reads per round are from the last 60 days, mixed in, in case something current makes a good question. If the fetch fails you get an URGENT email and it is tried again the next day.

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
