# permission-aware-rag

Most RAG systems copy company documents into a vector store and lose the permissions on the way.
permission-aware-rag syncs documents **and their access permissions** from Google Drive,
Confluence and GitHub, and enforces them **inside Postgres** with row-level security, so a query
can only ever see chunks the asking user may open at the source.

> **The invariant:** no query returns a chunk the user cannot open in the source system.

**Status:** phase 1 of 9. The database layer works: schema, row-level security, role checks,
identity graph and principal expansion. Connectors, ingest and the query API come next. Everything
so far is proven on a local database with demo data; no real source is connected yet.

## How it works (so far)

- Every chunk stores the **principals** allowed to read it: `user:alice@kestrel.example`,
  `group:gdrive:finance`, `domain:kestrel.example`, `public:github`, `repo-team:kestrel/platform`.
- A user is **expanded** into every principal they hold, through nested groups (cycles are safe).
- Each query runs in a read-only transaction that tells Postgres those principals. A row-level
  security policy then hides every row whose principals do not overlap. Even a query with no
  `WHERE` clause cannot see past it.
- The query connection is checked when it connects: it must not be able to bypass row-level
  security (superuser, `BYPASSRLS`, table owner, or able to become one of those).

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

## Development

```console
$ make check        # ruff, mypy --strict, all tests (starts Postgres in Docker via testcontainers)
$ make test-unit    # only the tests that need no database
```

Set `PARAG_TEST_DSN` to a superuser DSN to test against an existing server instead.

## Security

See [docs/threat-model.md](docs/threat-model.md) and [SECURITY.md](SECURITY.md).

## Licence

MIT. See [LICENSE](LICENSE).
