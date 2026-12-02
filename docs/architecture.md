# Architecture

One Postgres database holds documents, chunks, embeddings and every chunk's allowed principals.
Row-level security decides what any query can return; the application only says who is asking.

```
 Sources (fake today; GitHub, Drive, Confluence from phase 5)
   │  connector: documents, content, native permissions → principals, memberships, identity links,
   │             changes(since): what the source reports (hints, read back in full)
   ▼
 parag worker (Procrastinate on Postgres, ingest role); a tick every minute queues what is due:
   changes   every 1 min   feed → re-read named documents (permissions-only: no content) + expiry sweep
   identity  every 5 min   links + memberships (+ ACL re-read when ACLs are flattened through them)
   reconcile every 1 h     everything (the safety net), mass-delete guard
   │  each pass: one transaction, per-source lock, vouches freshness with its START time
   ▼
 embed_pending (ingest role, small batches)            principal_stats (breadth estimate)
   │  fills chunk embeddings with the index's model     ▲
   ▼                                                    │
 Postgres: parag.documents / parag.chunks  ── RLS: acl_principals && current_principals()
                                                  AND source not hidden (stale, never synced, blocked)
                                                  AND acl_valid_until > parag.clock()
   ▲
   │ scoped(): read-only transaction, set_config('parag.principals', …, true)
 search(): exact path (GIN filter → sort)  or  HNSW path (iterative scan, relaxed_order)
   ▲
 POST /query (API key + X-Parag-User) ── expand the user's principals (cached) ── embed the question
```

## Roles

| Login | Member of | Can |
|---|---|---|
| owner | (owns the schema) | run migrations; cannot read or write content (FORCE RLS) |
| ingest | `parag_ingest` | write everything; its RLS policy is `USING (true)`. The worker and `parag sync` run as this login (they refuse the owner and superusers) |
| query | `parag_query` | read content through RLS only; read identity and stats tables; write nothing |

`parag db doctor` (and every new query connection) refuses a query login that could read around
row-level security.

## Sync

Three kinds of pass (`sync/engine.py`), each over one source, in one transaction, under a
per-source advisory lock, built from the same pieces (`sync/apply.py`: identity links →
memberships → documents, ACL first, then content → deletions):

| Pass | Reads | Writes | Catches |
|---|---|---|---|
| `changes` | the source's change feed from the stored cursor, then documents whose `acl_valid_until` passed | each named document read back: DOCUMENT in full, PERMISSIONS metadata and ACL only (never content, so no re-chunking and no re-embedding); an IDENTITY change runs the identity pass with an ACL re-read | what the feed reports |
| `identity` | identity links and memberships | the diff; when links changed, or memberships changed and the source flattens ACLs through them (`acl_depends_on_identity`: Confluence restrictions, GitHub collaborators), every stored document's ACL again | group and account changes |
| `reconcile` | everything (the feed cursor is taken BEFORE listing) | the full diff; content is skipped when the source's version, the type and parag's parser and chunker versions are unchanged | whatever the others miss |

**Events are hints.** A pass never trusts an event's payload: it reads the document back, so events
are idempotent and may arrive in any order, and a deleted document is one whose `fetch_meta` is
`None` (or whose `fetch_acl` / `fetch_content` raises `DocumentGone` mid-pass).

**Mapping changes.** A reconcile records the connector's mapping settings (`mapping_key`); a pass
that finds different ones un-vouches the reconcile, so the source stays hidden until a reconcile
has applied them everywhere. Passes run under READ COMMITTED (they refuse anything else).

**Freshness and fail-closed hiding.** Each successful pass vouches for its kind in `sync_state`
(a reconcile for all three) with the database clock at its **start** (`fresh_as_of`; a `changes`
pass subtracts the connector's declared `feed_lag`). Row-level security hides a source when
any of its three kinds is missing or older than its `max_age` (defaults: changes 15 min, identity
30 min, reconcile 3 h; `parag sync limits` per source), and when the mass-delete guard has blocked
it. A failed pass vouches for nothing and records `last_error`. `parag sync status` shows it all.

**Expiry.** A connector reports the earliest expiry among the grants behind an ACL
(`Acl.valid_until`, Drive's `expirationTime`). It is stored on the document and copied to its
chunks; row-level security hides the document from that moment (`parag.clock()`), and the next
`changes` pass re-reads it.

**The mass-delete guard.** A pass that would delete at least 50 documents and more than 20 % of a
source holds those deletes, blocks the source (hidden) and commits everything else, revocations
included. Only a reconcile clears it: one that sees the documents again, or one run with
`--allow-mass-delete`.

**Jobs** (`jobs/`): a `Job(kind, source)` runs through `run_job`; `InlineQueue` runs it at once
(tests, `parag sync run`), `ProcrastinateQueue` defers it to `parag worker`, whose queue lives in
the `parag_jobs` schema. A queueing lock keeps at most one waiting job per (kind, source); the
per-source advisory lock keeps two passes of a source from overlapping. The worker runs one slot
per source plus one, so a long reconcile does not starve the other sources. An incomplete feed
(history lost) queues a reconcile.

## Ingest

1. **Sync**: see above. Unchanged documents are skipped by digest; an ACL change rewrites no chunk
   text and no embedding.
2. **Parse and chunk** (`ingest/parse.py`, `ingest/chunk.py`): text, Markdown and HTML; chunks of at
   most 1,200 characters, cut at paragraph or sentence breaks, overlapping by 150. The chunker
   version is part of the content digest, so changing it re-chunks on the next sync.
3. **Embed** (`ingest/embed.py`): a separate catch-up pass. A chunk without an embedding is not
   searchable; its permissions are right from the moment the sync commits. The model name is
   stored in `embedding_index`, and a different model is refused until an explicit re-embed.

## Query

1. The API checks the service key, reads the user's email from `X-Parag-User`, and refuses if the
   configured model differs from the index's.
2. The user's principals are expanded (nested groups, domain, publics) through a cache that a
   membership change invalidates.
3. `search()` opens `scoped()` with those principals and picks a path:
   - **exact** when the estimated visible chunks are at or below `PARAG_EXACT_PATH_MAX_CHUNKS`
     (5,000): filter by ACL with the GIN index, compute every distance, sort. Full recall.
   - **HNSW** otherwise: walk the HNSW index, letting RLS drop hidden rows, until k pass or
     `hnsw.max_scan_tuples` is reached; re-sort.
   Each path pins its plan, so the planner cannot quietly switch.
4. The response lists cited chunks, the path, and `complete` (whether k were found). No counts.

See [benchmarks.md](benchmarks.md) for how recall and latency depend on breadth, and
[threat-model.md](threat-model.md) for what is and is not defended.
