# Architecture

One Postgres database holds documents, chunks, embeddings and every chunk's allowed principals.
Row-level security decides what any query can return; the application only says who is asking.

```
 Sources (fake today; GitHub, Drive, Confluence from phase 5)
   │  connector: documents, content, native permissions → principals, memberships, identity links
   ▼
 full sync (ingest role, one transaction per source, per-source lock)
   │  documents + ACL digest, chunks (parse → chunk, embedding NULL), memberships, identity links
   ▼
 embed_pending (ingest role, small batches)            principal_stats (breadth estimate)
   │  fills chunk embeddings with the index's model     ▲
   ▼                                                    │
 Postgres: parag.documents / parag.chunks  ── RLS: acl_principals && current_principals()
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
| ingest | `parag_ingest` | write everything; its RLS policy is `USING (true)` |
| query | `parag_query` | read content through RLS only; read identity and stats tables; write nothing |

`parag db doctor` (and every new query connection) refuses a query login that could read around
row-level security.

## Ingest

1. **Sync** (`sync/full.py`): for one source, in one transaction, under a per-source lock:
   identity links → memberships → documents (ACL first, then content) → deletions. Unchanged
   documents are skipped by digest; an ACL change rewrites no chunk text and no embedding.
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
