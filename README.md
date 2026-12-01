# permission-aware-rag

Most RAG systems copy company documents into a vector store and lose the permissions on the way.
permission-aware-rag syncs documents **and their access permissions** from Google Drive,
Confluence and GitHub, and enforces them **inside Postgres** with row-level security, so a query
can only ever see chunks the asking user may open at the source.

> **The invariant:** no query returns a chunk the user cannot open in the source system.

**Status:** phase 3 of 9. Documents and their permissions sync from **three fake sources** that
model Google Drive, Confluence and GitHub, get parsed, chunked and embedded (a local model by
default, no API key), and are searchable through `parag ask` and a `POST /query` API, with every
search running under row-level security. A property-based leak test checks all of it. **No real
source is connected yet:** everything is proven on fake sources only, and the fakes are models of
the real rules ([docs/permission-model.md](docs/permission-model.md)).

## How it works (so far)

- Every chunk stores the **principals** allowed to read it: `user:alice@kestrel.example`,
  `group:gdrive:finance`, `domain:kestrel.example`, `public:github`, `repo-team:kestrel/platform`.
- A user is **expanded** into every principal they hold, through nested groups (cycles are safe).
- Each query runs in a read-only transaction that tells Postgres those principals. A row-level
  security policy then hides every row whose principals do not overlap. Even a query with no
  `WHERE` clause cannot see past it.
- The query connection is checked when it connects: it must not be able to bypass row-level
  security (superuser, `BYPASSRLS`, table owner, or able to become one of those).
- Search takes one of two paths, both under row-level security: **exact** for readers who can see
  little (filter, then sort every visible chunk: full recall) and **HNSW** for wide readers (fast,
  ~0.97 recall). An approximate index alone loses about half the true results for a reader who can
  see 0.1 % of the corpus; see [docs/benchmarks.md](docs/benchmarks.md).
- More: [docs/architecture.md](docs/architecture.md).

## Quick start

Needs Docker and [uv](https://docs.astral.sh/uv/).

```console
$ docker compose -f deploy/docker-compose.yml up -d --wait
$ set -a; . ./.env.example; set +a
$ uv run parag db upgrade
Database is up to date.
$ uv run parag db doctor
OK query role parag_app_query cannot read around row-level security.
$ uv run parag demo seed
Seeded 5 documents. People:
  alice@kestrel.example  finance
  bob@kestrel.example  engineering (via the GitHub team kestrel/platform)
  carol@kestrel.example  support
  dave@contractor.example  an outside contractor
```

`peek` runs a deliberately **unfiltered** query (`SELECT … FROM parag.chunks`, no `WHERE`) as a
user. Row-level security decides what comes back:

```console
$ uv run parag peek --as alice@kestrel.example
            Unfiltered chunk query, run as alice@kestrel.example
┏━━━━━━━━┳━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ source ┃ document       ┃ chunk                                                ┃
┡━━━━━━━━╇━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ gdrive │ FY27 budget    │ FY27 marketing budget is 1.2M, down 8% on FY26.      │
│ gdrive │ Staff handbook │ Holiday requests go to your manager two weeks ahead. │
└────────┴────────────────┴──────────────────────────────────────────────────────┘
2 chunks visible to alice@kestrel.example.

$ uv run parag peek --as dave@contractor.example
            Unfiltered chunk query, run as dave@contractor.example
┏━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ source     ┃ document        ┃ chunk                                         ┃
┡━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ confluence │ Refund playbook │ Refunds over 500 need a team lead's approval. │
└────────────┴─────────────────┴───────────────────────────────────────────────┘
1 chunk visible to dave@contractor.example.
```

`uv run parag principals bob@kestrel.example` shows why Bob sees the architecture overview: he is
in the GitHub team `kestrel/platform`, which is inside the Drive group `engineering`.

## Search: same question, different answers

The default embedding model, `ibm-granite/granite-embedding-small-english-r2` (Apache-2.0, 384-d),
runs locally through the optional `local` extra (PyTorch CPU wheels, about 1 GB; the model itself
is 95 MB and downloads on first use). Without it, set `PARAG_EMBEDDING_MODEL=hash` for an offline
test embedder (not a language model).

```console
$ uv sync --extra local
$ uv run --extra local parag demo synth --reset --check
… (sync table as below)
Embedded 2000 chunks with ibm-granite/granite-embedding-small-english-r2 in 49.8s.
Checked 54 people x 2,000 documents = 108,000 pairs, 6 searches each in 16.3s: 0 leaks, 0
over-denials.
```

Rahul works in support:

```console
$ uv run --extra local parag ask "Who has to approve a big refund?" --as rahul@kestrel.example
                      Who has to approve a big refund? (asked as rahul@kestrel.example)
┏━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ score ┃ source     ┃ document              ┃ chunk                                                         ┃
┡━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│  0.84 │ gdrive     │ Returns (824)         │ Returns (824). Returns are accepted within 50 days of         │
│       │            │                       │ delivery. Chargebacks go to finance …                         │
│  0.84 │ gdrive     │ Returns (29)          │ Returns (29). Returns are accepted within 70 days of          │
│       │            │                       │ delivery. Warranty claims need the or…                        │
│  0.84 │ gdrive     │ Refund playbook (637) │ Refund playbook (637). Refunds over 500 need a team lead's    │
│       │            │                       │ approval. The first-response ta…                              │
│  0.84 │ confluence │ Refund playbook (516) │ Refund playbook (516). Refunds over 500 need a team lead's    │
│       │            │                       │ approval. The first-response ta…                              │
│  0.83 │ confluence │ Chargebacks (233)     │ Chargebacks (233). Chargebacks go to finance within two       │
│       │            │                       │ working days. Returns are accepted…                           │
└───────┴────────────┴───────────────────────┴───────────────────────────────────────────────────────────────┘
5 cited chunks, exact path.
```

Farah works in finance and cannot open the refund playbooks, so they never come back for her: the
same question returns the support documents she does have access to and finance documents. The
query API gives the same answers to a calling service that holds the API key:

```console
$ PARAG_API_KEY=dev-only-key-change-me uv run --extra local parag serve --port 8091 &
$ curl -s -X POST localhost:8091/query \
    -H "Authorization: Bearer dev-only-key-change-me" -H "X-Parag-User: farah@kestrel.example" \
    -H 'Content-Type: application/json' \
    -d '{"question": "What is the FY27 marketing budget?", "k": 2}'
{
    "results": [
        {
            "text": "Marketing budget (518). The FY27 marketing budget is 7.9M, down 4% on FY26. Suppliers are paid on 30-day terms unless the contract says otherwise.",
            "score": 0.960813,
            "citation": {
                "source": "gdrive",
                "external_id": "fi711",
                "title": "Marketing budget (518)",
                "url": "https://drive.google.com/file/d/fi711",
                "chunk": 0
            }
        },
        {
            "text": "Marketing budget (40). The FY27 marketing budget is 8.3M, down 14% on FY26. Suppliers are paid on 30-day terms unless the contract says otherwise.",
            "score": 0.959974,
            "citation": {
                "source": "confluence",
                "external_id": "pg-94",
                "title": "Marketing budget (40)",
                "url": "https://kestrel.atlassian.net/wiki/pages/pg-94",
                "chunk": 0
            }
        }
    ],
    "path": "exact",
    "complete": true
}
```

The response never says how many documents exist or are hidden; `complete` is `false` only when
fewer than `k` chunks came back. Without the key the API answers `401`.

## Proof: the leak test

The fake sources keep permissions in each product's own terms: Drive folders, limited-access
folders, link shares and expiry; Confluence space access and page restrictions; GitHub teams, base
permission and outside collaborators. For each one, an **oracle** answers "can this person open
this?" straight from those native rules, sharing no code with the connector that maps them to
principals.

`parag demo synth` builds the synthetic Kestrel Outfitters org (50 people, 2,000 documents across
the three sources), syncs and embeds it. `--check` then runs, for every person and four outsiders,
the unfiltered query under row-level security plus three searches on both query paths, and compares
the results with the oracles (here with the offline embedder; `--no-embed` skips the searches):

```console
$ PARAG_EMBEDDING_MODEL=hash uv run parag demo synth --reset --check
                Synced the synthetic org (seed 7, 50 people)
┏━━━━━━━━━━━━┳━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━┓
┃ source     ┃ documents ┃ memberships ┃ identity links ┃ unresolved users ┃
┡━━━━━━━━━━━━╇━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━┩
│ gdrive     │      1000 │          55 │             50 │                0 │
│ confluence │       600 │          82 │             45 │              101 │
│ github     │       400 │           0 │             25 │              175 │
└────────────┴───────────┴─────────────┴────────────────┴──────────────────┘
Synced in 3.6s.
Embedded 2000 chunks with hash-v1 in 3.4s.
Checked 54 people x 2,000 documents = 108,000 pairs, 6 searches each in 15.6s: 0 leaks, 0
over-denials.
```

A **leak** is a document returned that the source would not let the person open; an
**over-denial** is one the source allows that is not returned. "Unresolved users" counts ACL and
membership entries for accounts parag cannot tie to a verified email (a hidden Confluence email, an
unverified GitHub email): they grant nothing, by design.

The property-based test (`tests/test_leak_property.py`) goes further: random sequences of native
permission changes, a resync and re-embed after each, and the same check (searches included) after
every step. CI runs 10,000 sequences on every push (`leak` job, 16 shards); locally:

```console
$ make leak-test    # 10,000 sequences, one shard per core (up to 8)
```

## Development

```console
$ make check        # ruff, mypy --strict, all tests (starts Postgres in Docker via testcontainers)
$ make test-unit    # only the tests that need no database
$ make leak-test    # the 10,000-sequence leak test
$ make bench        # recall under row-level security by reader breadth (empty database)
$ PARAG_TEST_MODEL=sentence-transformers/all-MiniLM-L6-v2 uv run --extra local pytest -m model
```

Use `uv run --extra local …` once the extra is installed: a plain `uv run` syncs the environment
exactly and removes it.

Set `PARAG_TEST_DSN` to a superuser DSN to test against an existing server instead.

## Security

See [docs/threat-model.md](docs/threat-model.md) and [SECURITY.md](SECURITY.md).

## Licence

MIT. See [LICENSE](LICENSE).
