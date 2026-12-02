# Threat model (phase 4 draft)

This grows with the project. Phases 1–4 cover the database layer, the sync engine, the fake
sources, ingest, the query API and background jobs.

## The invariant

> No query returns a chunk the user cannot open in the source system.

In phase 1 this reduces to: **a query connection sees only rows whose `acl_principals` overlap
the principals set for its transaction**, and sees nothing when none are set.

## Trust boundary

| Trusted | Not trusted |
|---|---|
| The query service code that calls `scoped()` with a user's expanded principals | The caller's question text; anything a source returns |
| Postgres, its roles and policies | Any SQL not written by the service |
| The calling service that holds `PARAG_API_KEY`, and the user it names in `X-Parag-User` | A request without the key; anything in the question text |

## What enforces it

1. **Row-level security** on `parag.documents` and `parag.chunks`, `ENABLE` + `FORCE`, with one
   read policy for `parag_query`: `acl_principals && (SELECT parag.current_principals())`, **and**
   the row's source is not hidden (`parag.hidden_sources()`), **and** its ACL has not expired
   (`acl_valid_until IS NULL OR acl_valid_until > (SELECT parag.clock())`). The doctor refuses a
   policy that lacks any of the three.
2. **Fail closed:** `current_principals()` returns an empty array when the setting is unset, empty
   or blank. It never raises.
3. **Transaction-local principals:** `set_config('parag.principals', …, true)` inside `scoped()`,
   which is read-only and always rolls back.
4. **Role hygiene, checked at connect time** (`make_query_engine`, `parag db doctor`): the query
   login is not a superuser, cannot become a superuser or a `BYPASSRLS` role, does not own (and
   cannot become the owner of) any table in `parag`, is a member of `parag_query`, is not a member
   of `parag_ingest`, and cannot write content tables.
5. **Row-level security is checked as well as the role:** the doctor refuses a connection when
   RLS is off or not forced on a protected table, when the `query_read` policy is missing or
   changed, when any extra policy exists (permissive policies are OR'd, so one `USING (true)`
   opens everything), or when `current_principals()` is missing. Pooled query connections are
   recycled every 5 minutes, so the checks run again.
6. **A chunk's ACL is always its document's ACL.** Triggers copy the document ACL onto every chunk
   on insert and update, and push a document ACL change (a revocation) to all its chunks in the
   same transaction. A writer cannot give a chunk a wider ACL than its document.
7. **Sync is atomic, serialised and confined.** A full sync of a source runs in one transaction: a
   failure halfway leaves the previous state, so a half-applied change cannot open anything. Two
   syncs of the same source never interleave (a per-source advisory lock), so a slow sync cannot
   commit a grant a later one already saw revoked. A connector may put only `user:`, `domain:` and
   its **own** `group:<source>:…` and `public:<source>` on ACLs, and write members only into its
   own groups; anything else aborts the sync. A malformed principal from a source is dropped and
   counted (it grants nothing, and it does not block the rest of the sync). Source user ids count
   only through a **verified** identity link. Each full pass compares the stored ACL itself, not
   only its digest, so it repairs an ACL edited out of band.
8. **The leak test** (`tests/test_leak_property.py`, CI job `leak`): random sequences of native
   permission changes in three fake sources, each step resynced, and for every person (the org
   plus outsiders with no accounts, including a look-alike domain) the rows row-level security
   returns are compared with an oracle that reads the fake source's native permissions directly.
   Documents and chunks are checked separately, chunks without a join, so a chunk readable while
   its document is not is caught. No leaks and no over-denials over 10,000 sequences. Rules and
   fixtures: [permission-model.md](permission-model.md).
9. **Search runs under row-level security on both paths.** `search()` only runs inside
   `scoped()` on the query engine. The exact path's explicit `acl_principals && …` filter is there
   for the planner, in addition to RLS. The leak test searches both paths for every person after
   every step, and a planted search through the ingest role is caught.
10. **No definer-rights views** in `parag` (a test fails if one appears). One definer-rights
   function exists, `parag.hidden_sources()`: it returns source names only, so the query role can
   apply the staleness rule without reading `sync_state` (cursors, errors).
11. **Principal ids are validated** before they reach the setting: no control characters, so no
   newline can split one principal into two, and no leading or trailing
   whitespace, so two principals cannot differ only by a space. The database repeats the
   control-character rule as CHECK constraints on `memberships` and on document ACLs.

12. **Fail closed on staleness.** Every kind of pass (change feed, identity poll, reconcile)
   vouches for a source with the clock at its START; a source with any kind missing or older than
   its `max_age` is hidden by the policy itself, on documents, chunks and both search paths. A
   sync that stops, fails, or never ran cannot leave stale permissions readable for longer than
   the limit. A pass that started before a revocation never vouches for it, however late it ends.
13. **Expiry at the moment.** A grant with an expiry (Drive) stops counting at that moment, by the
   database clock, without waiting for a sync: the document is hidden until a pass recomputes its
   ACL.
14. **Only the owner can move the clock.** `parag.clock()` is the statement's time unless
   `parag.sync_clock` is frozen (tests and benches). The query and ingest roles can read it, never
   write it; `parag db doctor` reports a frozen clock. (The ingest role can still write freshness
   rows, limits and blocks, which has the same effect on staleness. It is trusted to write every
   ACL anyway; the clock rule keeps a frozen clock from being an accident outside the owner.)
15. **The mass-delete guard fails closed.** A pass that would delete too much holds the deletes and
   hides the source (it keeps applying everything else, revocations included); deleted documents
   are never readable meanwhile. Only a reconcile clears it: one whose deletions no longer trip the
   guard (the documents came back, or the source grew), or an operator's `--allow-mass-delete`.
18. **A changed connector mapping is applied everywhere before anything is shown.** Each reconcile
   records the connector's mapping settings (`mapping_key`, e.g. Drive's `include_link_shares`).
   A later pass that finds different settings un-vouches the reconcile, which hides the source
   until a reconcile has applied the new mapping to every document.
19. **A lagging feed vouches for less.** A connector can declare how far its feed may run behind
   (`feed_lag`); a `changes` pass vouches for its start minus that.
16. **Jobs run as the ingest role.** `parag worker` and `parag sync` refuse the owner and
   superusers. The job queue (`parag_jobs`) is reachable by the ingest role only.
17. **The incremental leak test** (`tests/test_leak_incremental.py`, CI job `leak`, machine
   `incremental`): random native changes, change feeds, identity polls, reconciles, clock moves and
   lost feed histories in any order. Every source that owes no pass (each change is tagged with the
   pass the real API would let catch it) must match its oracle exactly; documents parag hides on
   purpose (stale, blocked, expired awaiting the sweep) may only be withheld, never leaked.

## Known limits (stated, not hidden)

- **`set_config` is available to any SQL the query role runs.** A SQL-injection bug in the query
  service could widen its own principals. Row-level security cannot defend against SQL written by
  the trusted service; the defence is that the service never builds SQL from caller input (bound
  parameters only) and never accepts SQL from callers.
- **The query role can read the identity tables** (`memberships`, `sources`, `identity_state`) to
  expand principals. Group membership is therefore visible to the service, not to end users.
- **Table statistics.** The query role can read `pg_class.reltuples`, an estimate of how many
  chunks exist in total (not which, and not whose). Accepted.
- **Cache after a restore.** The principal cache trusts `membership_version`. Restoring an older
  backup can bring back a version number a running process has already cached, so that process
  may serve old principal sets until the cache TTL (60 s by default) expires. Restart the query
  service after a restore.
- **The API trusts the user header from a key holder.** Anyone with `PARAG_API_KEY` can query as
  any user. The key belongs to one calling service (an assistant backend) that has already
  authenticated its user; keep it out of browsers and logs. Verifying end-user tokens (OIDC) in
  parag itself is a later option.
- **Counts.** The API returns no totals and never explains a short result: `complete: false` says
  only that fewer than k chunks came back. The CLI's "fewer than k chunks found" is for operators.
  A short HNSW result could mean the scan gave up among chunks the reader cannot see (a hint that
  many hidden chunks sit near the question), so `auto` redoes any short HNSW result on the exact
  path: `complete: false` then means the reader can see fewer than k embedded chunks, nothing more.
- **Timing.** The two query paths take different times, and the path depends on the reader's
  breadth, so response time says something about how much the reader can see (their own breadth,
  not other users' documents). The response also names the path. Accepted: it describes the
  asker, not what is hidden from them.
- **Breadth statistics.** `principal_stats` holds how many chunks carry each principal. The query
  service can read it (it picks the path); the API never returns it. Stale statistics only pick a
  slower or less complete path, never a wider one.
- **Embedding model.** Searching an index with another model would return nonsense, not leaks; it
  is refused (503, checked inside the search's own transaction), and switching is an explicit
  re-embed. An embedding run still going when a re-embed starts stops at its next batch rather
  than writing old-model vectors. While a re-embed runs, searches see only the chunks embedded so
  far: incomplete, never wrong or wider.
- **Poisoned content.** A NUL byte or a broken character from a source is cleaned before storing,
  and a document whose chunks the database still refuses is kept without chunks (counted as
  `failed`, retried next sync): one bad document cannot stop a sync, so it cannot hold back a
  revocation.
- **Copied content.** If a user who may read a document pastes it somewhere else, the copy has the
  permissions of where it was pasted. Out of scope.
- **Revocation latency is not zero.** A revocation stays readable until the pass that can see it
  runs: about a minute for what a change feed reports, five for what the identity poll sees, an hour
  for what only a reconcile finds (Confluence restrictions and space permissions, GitHub's org base
  permission), by the default schedule. If that pass stops running, the source is hidden once that
  kind is older than its `max_age`. Measured per source and change type in
  [benchmarks.md](benchmarks.md); shorten the schedule and limits for sensitive sources.
- **An expiring grant hides the whole document.** parag stores the earliest expiry per document,
  not per grant, so other readers lose it too until the next `changes` pass recomputes the ACL
  (within a minute by default). Fails closed; costs availability, never safety.
- **Which sources are hidden is visible to the query service** (`parag.hidden_sources()`, and the
  doctor's notes). It is operational state, not anyone's documents.
- **A frozen clock is an owner's lever.** Freezing `parag.sync_clock` in the past would bring back
  expired grants and stale sources. Only the owner role can, and the owner can change policies
  anyway; the doctor reports it.
- **Change feeds are taken on trust for completeness, not content.** A source whose feed silently
  drops a revocation (a lost webhook, a lag longer than the declared `feed_lag`) is covered only by
  the reconcile and its staleness limit: for a lost event the real bound is the reconcile's
  `max_age` (3 h by default), not the change feed's. The fakes report exactly what the real APIs
  document; phases 5–7 measure the real feeds' lag and loss.
- **The oracle is only as good as the fake.** The leak test proves that the mapping agrees with
  the fake sources' models of Drive, Confluence and GitHub. Where a model is wrong about the real
  source, both can agree and still be wrong. Real-source runs (phases 5–7) check the models; rules
  the fakes do not model grant nothing.
- **A source that is no longer synced keeps its rows** (documents, links, memberships) until it is
  removed by hand; the staleness limit hides its documents once it is past its limit.
- **Small sources can lose most of their documents in one pass.** The mass-delete guard needs at
  least 50 deletions (and 20 % of the source) before it holds them, so a 30-document source that
  wrongly lists nothing is emptied. That denies, never leaks.
