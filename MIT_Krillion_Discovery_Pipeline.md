# MIT Krillion — Discovery Pipeline v2

Engineering spec · Based on repository commit [`b03a872`](https://github.com/Sanskriti-Slngh/mitkrillion/commit/b03a8721fa10fee5521b5f0b6417919e26f353dd) · December 15, 2026

## 1. Objective

Build a system that continuously discovers **interesting, verifiable questions about MIT student life**, even when the underlying corpus changes very little. It should learn from existing documents, explore previously unused relationships, and improve through player feedback.

A good question is natural, specific, accessible at its intended difficulty, has multiple distinct valid answers, and rewards knowledge of MIT rather than memorization of a database. Optimize for quality and novelty, not raw question count. A finite corpus cannot support infinitely many non-repetitive questions.

## 2. Current system: keep vs. change

| Existing component | Current behavior | Decision |
|---|---|---|
| `corpus.py` | Admissions blogs, The Tech, H2GAMIT; exact phrase index; raw text and document metadata | Keep; add semantic passage index |
| `discover.ideate()` | 60 random excerpts (up to six recent); LLM proposes 30 ideas | Replace as primary ideation mechanism |
| `sharpen()` | Produces prompt, eligibility rules, phrases, topic and optional geographic constraints | Keep; add structured predicates and pattern IDs |
| `discover_one()` | Unions LLM brainstorm, regex-extracted names, OpenStreetMap and player candidates; verifies once | Extend to iterative hybrid retrieval |
| `verify()` / `reverify()` | Liquid evidence judgment; stores provenance; supports rechecking | Keep; improve evidence coverage and failure states |
| `merge_candidates()` / `verified_aliases()` | String containment and corpus occurrences | Replace unsafe merges with entity resolution and supported alias equivalence |
| `discovered-tried.json` | Persistent proposed/queued/retry/verified/rejected states | Keep; add priority, frontier and retry reason |
| `quality.py`, `families.py`, `generate_daily.py` | Editorial review, scoring, difficulty, novelty/history, daily pack construction | Preserve; strengthen evidence and novelty contracts |
| `judge.py`, `community.py`, `answer_stats.py` | Live adjudication and player feedback | Keep; feed verified discoveries back into knowledge store |
| `ops.py` | Weekly corpus refresh; 7-day supply target; up to two discovery rounds of 10 questions when short | Keep; schedule incremental indexing and exploration |

The old data-first question generators are disabled (`DATA_SOURCE_QUESTIONS = False`). Do **not** turn them back on to inflate supply. Their source parsers remain useful as evidence and entity providers. Current code accepts six verified answers for discovery; README still contains older eight-answer/four-per-round descriptions. Use code as the baseline and update documentation.

## 3. Target architecture

```text
Existing corpus + structured sources + verified player feedback
                   |
          Incremental passage index
          (keyword + vector search)
                   |
        Topic clusters / subtopics
                   |
      Evidence-backed entities + relations
                   |
       Pattern mining + question frontier
                   |
      Prioritize useful, novel question ideas
                   |
         sharpen() / eligibility rules
                   |
   Iterative candidate retrieval and verification
                   |
      Editorial gate + rarity + daily selection
                   |
        Gameplay -> verified feedback -> knowledge
```

The key distinction: **clusters help discover what to investigate; relationships establish what questions are supported; evidence determines what answers count.** Do not treat embedding similarity or co-occurrence as proof.

## 4. Build a persistent knowledge layer

### Index the corpus once, then incrementally

- Split raw text into coherent passages of roughly 200–400 tokens, retaining title, source URL, date and offsets. Use content hashes to deduplicate and identify changed documents.
- Embed passages with a small local model (e.g. BGE-small or E5-small). Store vectors in FAISS or equivalent; use SQLite FTS5/BM25 for exact terms, course codes and acronyms. Combine results using reciprocal rank fusion.
- Cluster embeddings (HDBSCAN, or K-means as a simple baseline). Label clusters from representative and diverse passages. Maintain broad topics and subtopics, with stable cluster IDs across refreshes. Sample rare and underexplored clusters as well as popular ones.
- Extract typed entities and relations from relevant passages, in batches. Use existing regex extraction as a cheap first pass, NER for additional entities, and structured LLM extraction for relationships. Preserve raw evidence; do not invent missing facts. Include structured source records without requiring LLM extraction.

### Storage (`knowledge.py`, SQLite)

| Record | Minimal fields |
|---|---|
| Document / passage | stable ID, URL, source, date, content hash, raw text, offsets |
| Entity | global canonical ID, name, type, verified aliases, external IDs |
| Relation | subject ID, predicate, object ID/value, supporting passage IDs, confidence, verification status, validity dates |
| Cluster | ID, parent/topic, passage IDs, representative passages, last explored |
| Pattern | entity type, predicates, answer IDs, support count, origin cluster, exploration state |

Example: a passage describing a student working on a pset in the Banana Lounge supports a `used_for(study)` observation. Multiple independent observations may support a stronger claim about typical student behavior. Do not generalize a one-time event into a permanent property.

## 5. Discover new ideas from mostly unchanged content

Replace random excerpt ideation with a bounded search over a persistent **question frontier** (`patterns.py`).

1. Mine frequent type–relation patterns and useful conjunctions of attributes (SQL grouping first; FP-growth only if needed). Start with one or two meaningful predicates. Require enough distinct entities to plausibly meet the answer minimum.
2. Explore unexplored clusters, less-covered subtopics, and underrepresented student experiences. Ask an LLM to propose patterns from coherent, evidence-rich cluster samples, rather than unrelated excerpts.
3. Expand high-potential patterns using controlled operators: specialize/generalize, change relationship, reverse a relationship, move to a neighboring concept, or add a meaningful attribute. Never introduce arbitrary years, spelling constraints or administrative categories just to create variants.
4. Retrieve support for each new pattern; verbalize it into a short natural question only if support is plausible. Keep owner ideas and player-derived ideas as additional frontier seeds.

Illustrative patterns (not validated question inventories):

| Pattern | Question |
|---|---|
| `software AND built_by(MIT students)` | Name a student-built MIT website. |
| `class AND involves(physical prototype)` | Name an MIT class where students build something physical. |
| `competition AND occurs_during(IAP)` | Name a competition held during IAP. |
| `event AND hosted_by(MIT dorm)` | Name a dorm tradition at MIT. |

### Prioritize and prevent repetition

Use a configurable initial priority score (all features normalized to 0–1):

```text
priority = .25 accessibility + .25 entertainment + .20 novelty
         + .15 verified/potential support + .10 MIT specificity
         + .05 underexplored-topic bonus - ambiguity penalty
```

These weights are starting heuristics, not learned values. Compare semantic prompt/eligibility similarity, predicate signatures, and canonical answer-set overlap against published and queued questions. Preserve meaningful differences; reject near-paraphrases and highly redundant answer pools. Keep existing history checks as a backstop. Track explored patterns, rejected patterns and why they failed. Reserve a small share of runs for unexplored clusters so the algorithm does not converge on food and clubs alone.

## 6. Iterative answer exploration

Extend `discover_one()` rather than replacing the publishing pipeline. Seed with knowledge-base matches, existing brainstorm, writing, maps, official source parsers and similar player answers. Retrieve by both keywords and semantics. Expand via newly found entities, alternate descriptions, linked sources and relation types. Track a visited query set and canonical entity IDs.

```python
def explore_answers(question, budget):
    frontier = priority_queue(seed_queries(question))
    candidates = load_seed_candidates(question)
    verified, visited = {}, set()
    while budget.remaining() and (frontier or candidates):
        if candidates:
            entity = resolve_identity(candidates.pop())
            result = verify_eligibility(entity, question)
            if result.supported:
                verified[entity.id] = result
                frontier.extend(new_search_leads(result))
            elif result.insufficient:
                frontier.extend(targeted_evidence_queries(entity, question))
            elif result.transient_error:
                persist_retry(entity, question)
        else:
            query = frontier.pop()
            if query in visited:
                continue
            visited.add(query)
            passages = hybrid_search(query)
            candidates.extend(extract_new_entities(passages))
        if saturated(verified, frontier):
            break
    return verified, frontier  # persist unfinished work
```

Implementation must bound retries, deduplicate entity/evidence attempts, debit budget for each retrieval/model call, and prevent candidate processing from starving new queries. Prioritize high expected yield per cost. Stop on budget, exhausted frontier or diminishing returns (e.g. two diverse expansion batches with no new supported entities); never claim mathematical completeness for open-world questions. Continue beyond the minimum when worthwhile to capture recognizable and rare answers.

### Verification contract

- Evaluate every eligibility predicate against actual evidence. A map can establish location/type, not necessarily popularity or MIT affiliation. If nearby corpus text is insufficient, try official sources and Wikipedia rather than treating co-occurrence as a terminal result.
- Use `supported`, `contradicted`, `insufficient`, `retry`. Only supported candidates publish. Network errors and exhausted budgets must not become permanent factual rejections. Separate permanent editorial rejection from insufficient coverage.
- Store source URL, exact raw passage, predicate(s) supported, verified date and validator version. Preserve conflicting evidence. Reverify time-sensitive facts as needed.
- Merge only established equivalent entities; verify aliases in context, not by substring or occurrence alone. Use stable global entity IDs across questions while retaining legacy pack IDs for compatibility.

## 7. Publishing and continual learning

Keep the current `discovered.json` output and `families.discovered_specs()` adapter. Require at least six supported distinct answers (current minimum); target 12–20 where feasible, with obvious and rare answers. Require editorial approval before publication. Include eligibility and evidence fingerprints in review cache keys. Preserve immutable published packs. Keep live judging for valid unlisted answers; unverified player guesses are leads, not facts. Private opt-in player data must remain outside external model prompts.

Feed verified new player answers, missed-answer audits, alias corrections, and aggregate recall back into the knowledge layer. Store question–entity response counts separately from global familiarity. Use recent/contextual mentions and observed responses to calibrate rarity and accessibility; do not equate mention frequency with recall.

Refresh only changed corpus documents on the existing weekly schedule. Run exploration on the historical index between refreshes. Start with roughly 80% exploration of existing knowledge and 20% fresh sources/player leads, then tune using observed yield. Add authorized event archives, course descriptions, club descriptions and student project pages when they fill measured knowledge gaps.

## 8. Implementation order and evaluation

| Phase | Deliverable |
|---|---|
| 1 | `retrieval.py`: persistent passage embeddings + FTS, hybrid search; compare with exact phrase retrieval |
| 2 | `knowledge.py`: entity/relation/evidence tables; incremental extraction; cluster index |
| 3 | `patterns.py`: pattern mining, cluster coverage, prioritized frontier and novelty checks; integrate into `ideate()` |
| 4 | Extend `discover_one()` with iterative retrieval, evidence fallback, safe aliases and resumable budgets |
| 5 | Integrate with `ops.py`, review cache, player feedback, monitoring; run against old pipeline in shadow mode |

**Evaluate before switching the default.** On the same frozen corpus and API budget, compare the current pipeline, hybrid-retrieval-only version, and full knowledge/frontier version. Use independent student ratings and human-audited answer pools. Measure publishable novel questions per run/dollar, answer precision, coverage of human-known valid answers, duplicate rate, topic diversity, completion rate, latency and queue failure reasons. Target at least 49 publishable novel questions per week (7/day, including 35 everyday) and a 7-day ready reserve. Audit at least 500 labeled answer cases, including unlisted valid answers, typos, aliases, ambiguous and incorrect candidates. These are proposed targets, not measured performance.

Do not add more model reviewers unless evaluation shows a benefit. The next investment should be systematic exploration and reusable knowledge, not more random prompting.

---

**Scope:** Design proposal only; no repository modifications, live corpus execution or benchmark measurements were performed. Source baseline: [`discover.py`](https://github.com/Sanskriti-Slngh/mitkrillion/blob/b03a8721fa10fee5521b5f0b6417919e26f353dd/discover.py), [`corpus.py`](https://github.com/Sanskriti-Slngh/mitkrillion/blob/b03a8721fa10fee5521b5f0b6417919e26f353dd/corpus.py), [`ops.py`](https://github.com/Sanskriti-Slngh/mitkrillion/blob/b03a8721fa10fee5521b5f0b6417919e26f353dd/ops.py), [`families.py`](https://github.com/Sanskriti-Slngh/mitkrillion/blob/b03a8721fa10fee5521b5f0b6417919e26f353dd/families.py).
