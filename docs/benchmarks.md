# Benchmarks

## Recall under row-level security, by reader breadth

**Question:** row-level security makes every search result correct. Does it make it complete?
A reader who can see 0.1 % of the corpus forces an approximate index to skip 999 of every 1,000
rows it visits. So the question is how much recall the HNSW path loses, and where the exact path
should take over.

**Method** (`bench/recall_by_breadth.py`, `make bench`):

- **Corpus:** synthetic, written through the ingest role.
  - N chunks (default 100,000), 10 per document.
  - 384-d unit vectors drawn around 200 random cluster centres.
  - Each breadth level is a group, `group:bench:b<level>`, that can read exactly that share of the
    documents. The levels are nested.
- **Queries:** 50 vectors drawn around the same centres. Each query runs as each group, on both
  paths:
  - **exact**: filter by ACL, compute every distance, sort. This is the ground truth.
  - **HNSW**: pgvector iterative scan with `relaxed_order`, `ef_search` 100, `max_scan_tuples`
    20,000, then a re-sort.
- **Reported per level:**
  - recall@10 of HNSW against exact (mean and minimum over the queries);
  - how often HNSW fills all 10 places;
  - p50 and p95 latency of each path, measured end to end through `search()`, transaction
    included;
  - which path `auto` picks with the default `PARAG_EXACT_PATH_MAX_CHUNKS` = 5,000.
- **What the vectors are:** random points around clusters, not real text embeddings. The numbers
  show how filtering interacts with the index, not how good a model is.

### Reference run (2026-12-01)

Postgres 18 with pgvector 0.8.7 in Docker on a 12-core workstation, through the README's Compose
database. These numbers are from the reference implementation. The public repo publishes numbers
from its own runs.

| Breadth | Visible chunks | Recall@10 HNSW (mean / min) | HNSW fills k | Exact p50 / p95 ms | HNSW p50 / p95 ms | auto picks |
|---|---|---|---|---|---|---|
| 0.1 % | 100 | **0.548** / 0.200 | 100 % | 10.5 / 11.5 | 96.6 / 116.6 | exact |
| 1 % | 1,000 | 0.714 / 0.300 | 100 % | 11.6 / 18.1 | 29.3 / 46.6 | exact |
| 5 % | 5,000 | 0.974 / 0.300 | 100 % | 19.2 / 30.4 | 9.3 / 13.5 | exact |
| 10 % | 10,000 | 0.968 / 0.000 | 100 % | 26.9 / 32.5 | 7.9 / 11.3 | hnsw |
| 50 % | 50,000 | 0.970 / 0.000 | 100 % | 79.0 / 82.7 | 8.5 / 11.5 | hnsw |
| 100 % | 100,000 | 0.972 / 0.000 | 100 % | 159.9 / 169.8 | 8.1 / 11.6 | hnsw |

Loading the corpus took 232 s; the whole run took 4 min 18 s.

### Reading it

- **Narrow readers need the exact path.** At 0.1 % breadth the HNSW path still fills all 10 places,
  so nothing looks wrong. But only about half of them are the true nearest chunks (recall 0.548,
  close to the 0.54 pg_rebac's study reported). It is also the slowest path there (97 ms), because
  it walks the index for a long time to find visible rows. The exact path gets full recall in
  10 ms. This is the case `auto` exists for, and it picks exact.
- **Wide readers need HNSW.** The exact path grows with what the reader can see: 160 ms at 100 %.
  HNSW stays at about 8 ms with mean recall around 0.97.
- **The crossover is between 1 % and 5 % of this corpus** (1,000–5,000 visible chunks):
  - at 5 %, HNSW is already faster (9 vs 19 ms) with recall 0.97;
  - at 1 %, its recall is only 0.71.

  The default threshold (5,000 chunks) keeps both the 1 % and 5 % readers on the exact path. It
  favours recall and costs about 10 ms at 5 %.
- **An outlier to watch.** From 10 % up, the **minimum** recall over the 50 queries is 0, while the
  mean stays around 0.97. At least one query's HNSW search ended in the wrong part of the graph.
  Tightly clustered synthetic data is a known weak case for HNSW. To recheck with real embeddings
  in phase 9:
  - `ef_search` and the index's `m` are not tuned yet;
  - the bench should report how many queries fall below a recall floor, not only the minimum.
- **Short results.** No HNSW result came back with fewer than 10 hits at any level here.
  `max_scan_tuples` (20,000) was enough even at 0.1 % of 100,000 chunks. A bigger corpus will reach
  it, and then the API says `complete: false`.

## Revocation latency, per source and kind of change

**Question:** when a permission is removed at the source, how long until parag stops returning
the document?

**Method** (`bench/revocation_latency.py`, `make bench-revocation`):

- **World:** the synthetic Kestrel org (50 people, 2,000 documents across the three fake sources),
  synced in full.
- **Each trial:**
  1. apply ONE native revocation in a fake source, chosen so that a real person really loses a
     real document (the source's oracle says so);
  2. run the passes in the order the worker's schedule reaches them (change feed, identity poll,
     reconcile), timing each one;
  3. after each pass, ask row-level security, as that person and through the query role, whether
     the document is still there;
  4. record the pass that hid it.

  Grant expiry needs no pass: the database clock is moved past the expiry and the document is
  checked at once.
- **Reported:**
  - which pass catches the revocation;
  - that pass's time (p50 and p95 over the trials);
  - the worst case under the default schedule (the pass's interval plus its p95: a revocation
    landing just after the pass started waits a whole interval);
  - the **fail-closed bound**, which holds even if that pass stops running: the kind's `max_age`
    plus its p95. Freshness is vouched with each pass's start time, so the source is hidden at
    most `max_age` after the last start that could have missed the revocation.
- **What the fakes are:** in-process models of the APIs. Pass times here are parag's own work
  (diffing, writing, committing) with no network. Real sources add API latency and rate limits,
  measured in phases 5–7.

### Reference run (2026-12-02)

Postgres 18 with pgvector 0.8.7 in Docker on a 12-core workstation, through the README's Compose
database; 5 trials each (1 for the base permission, which can be revoked only once). These numbers
are from the reference implementation. The public repo publishes numbers from its own runs.

| Source | Revocation | Caught by | Pass p50 / p95 ms | Worst case (default schedule) | Fail-closed bound |
|---|---|---|---|---|---|
| gdrive | direct share removed | changes | 15 / 20 | 1.0 min | 15.0 min |
| gdrive | folder set to limited access | changes | 80 / 106 | 1.0 min | 15.0 min |
| gdrive | removed from a Google group | identity | 15 / 18 | 5.0 min | 30.0 min |
| gdrive | share expires | clock | - | at expiry | at expiry |
| confluence | view restriction added | reconcile | 35 / 38 | 1.0 h | 3.0 h |
| confluence | space permission revoked | reconcile | 119 / 138 | 1.0 h | 3.0 h |
| confluence | removed from a group | identity | 32 / 39 | 5.0 min | 30.0 min |
| github | collaborator removed | changes | 20 / 26 | 1.0 min | 15.0 min |
| github | removed from a team | changes | 145 / 156 | 1.0 min | 15.0 min |
| github | repository made private | changes | 22 / 22 | 1.0 min | 15.0 min |
| github | org base permission read -> none | reconcile | 435 / 435 | 1.0 h | 3.0 h |
| github | account email unverified | identity | 234 / 321 | 5.0 min | 30.0 min |

The whole run took 28 s.

### Reading it

- **The schedule dominates, not the work.** Every pass that catches a revocation finishes in well
  under half a second on 2,000 documents. The latency a user sees is the wait for that pass, so
  it is set by the interval: 1 minute for what a feed reports, 5 for what the identity poll sees,
  1 hour for what only the reconcile finds.
- **Confluence restrictions are the slow case, by design.** Confluence v1 is polling only, and its
  content poll does not report restriction or space-permission changes, so they wait for the
  reconcile. A deployment that cares runs Confluence's reconcile more often
  (`PARAG_EVERY_RECONCILE_S`) and lowers its limit (`parag sync limits confluence reconcile 30m`).
  The reconcile is cheap when nothing changed: content is not fetched for unchanged versions.
- **Expiry costs nothing.** Row-level security compares each document's earliest expiry with the
  database clock, so an expired share is gone at that moment, with no pass.
- **Removing a GitHub team member is a webhook** (`membership`), but it re-reads every stored
  document's ACL (collaborators are flattened), which is why it costs more than a single
  collaborator change. The same holds for an unverified account, found by the identity poll.
- **What the fail-closed bound means:** if the worker dies, nothing stays readable longer than the
  bound; the source disappears from results instead. `parag sync status` and `parag db doctor`
  say so. The `changes` bounds assume the event is delivered: an event a real source loses, or
  delivers later than the connector's declared `feed_lag`, is caught by the reconcile, whose bound
  (3 h by default) is then the one that holds.
