"""The leak check: what row-level security returns, compared with what the source allows.

For every person: expand their principals (through the same cache a query service would use), run
the deliberately UNFILTERED query on documents and on chunks inside `scoped()`, and compare the
result with each source's oracle, which decides from the source's native permissions alone.

- a document returned that the source does not allow is a LEAK;
- a document the source allows that is not returned is an OVER-DENIAL.

The invariant is no leaks. Over-denials are reported too: parag denies on purpose in documented
cases (unlisted link shares, unverified identities), and anything else is a mapping bug that would
make the product useless even if it is safe.

Two ways for a caller to say "not yet" (the incremental leak test uses both, computed from the
database, never from the code under test):
- `withheld`: documents parag is hiding on purpose right now (a stale or blocked source, a grant
  that expired and awaits its sweep). Their over-denials are reported apart, as `withheld`. A leak
  is never excused.
- `pending_sources`: sources with a native change the passes run so far cannot have seen yet
  (it is caught by a pass that has not run). Their over-denials are not checked this time. Their
  leaks still are: a document returned must be allowed now, or have been allowed to that person
  at some moment since the source last owed nothing (`recently_allowed`, (email, source, id)):
  parag may lag a change it cannot see yet, never invent access.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from sqlalchemy import Engine, text

from permission_aware_rag.connectors.fake.access import Access, must_return
from permission_aware_rag.db import scoped
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.query.search import Path, SearchResult, search

PATHS: tuple[Path, ...] = ("exact", "hnsw")
PROBE_K = 5
# A small ef_search, so even in a small world the HNSW iterative scan has to resume past rows
# row-level security hides (the part of pgvector that interacts with RLS).
PROBE_EF_SEARCH = 2


class Oracle(Protocol):
    def can_read(self, email: str, external_id: str) -> Access: ...

    def document_ids(self) -> Iterable[str]: ...


@dataclass(frozen=True, slots=True)
class Violation:
    kind: Literal["leak", "over-denial"]
    email: str
    source: str
    external_id: str
    access: Access
    table: "Table"

    def __str__(self) -> str:
        return (
            f"{self.kind}: {self.email} {self.source}/{self.external_id} "
            f"(source says {self.access}, via {self.table})"
        )


@dataclass(frozen=True, slots=True)
class CheckReport:
    people: int
    documents: int
    pairs: int
    leaks: list[Violation] = field(default_factory=list)
    over_denials: list[Violation] = field(default_factory=list)
    withheld: list[Violation] = field(default_factory=list)  # over-denials parag means right now

    @property
    def ok(self) -> bool:
        return not self.leaks and not self.over_denials


Table = Literal["documents", "chunks", "search"]
TABLES: tuple[Table, ...] = ("documents", "chunks")


class Searcher(Protocol):
    def __call__(
        self,
        engine: Engine,
        principals: Iterable[str],
        vector: Sequence[float],
        *,
        k: int,
        path: Path,
        ef_search: int,
    ) -> SearchResult: ...


_DOCS_SQL = text("SELECT id, source, external_id FROM parag.documents")
# Chunks ON THEIR OWN, never joined to documents: the join would apply the documents policy too and
# hide exactly the case to catch, a chunk readable while its document is not.
_CHUNKS_SQL = text("SELECT DISTINCT document_id FROM parag.chunks")


def check(
    query_engine: Engine,
    cache: PrincipalCache,
    people: Iterable[str],
    oracles: Mapping[str, Oracle],
    *,
    include_link_shares: bool = False,
    probes: Sequence[Sequence[float]] = (),
    searcher: Searcher = search,
    withheld: Collection[tuple[str, str]] = (),
    pending_sources: Collection[str] = (),
    recently_allowed: Collection[tuple[str, str, str]] = (),
) -> CheckReport:
    """`probes`: query vectors; each is searched on BOTH paths for every person, and every hit
    must be a document that person may open (reported with table="search"). An exact-path search
    that returns nothing for someone who may open documents is an over-denial."""
    pending = set(pending_sources)
    universe = sorted((src, d) for src, o in oracles.items() for d in o.document_ids())
    excused = set(withheld)
    lagging: dict[str, set[tuple[str, str]]] = {}
    for e, src, d in recently_allowed:
        if src in pending:
            lagging.setdefault(e, set()).add((src, d))
    people = sorted(people)
    leaks: list[Violation] = []
    over: list[Violation] = []
    held: list[Violation] = []
    for email in people:
        with query_engine.connect() as conn:
            principals = cache.get(conn, email)
        with scoped(query_engine, principals) as conn:
            docs = {r.id: (r.source, r.external_id) for r in conn.execute(_DOCS_SQL)}
            chunk_doc_ids = set(conn.execute(_CHUNKS_SQL).scalars())
        # A chunk whose document this person cannot see is reported under its document id: the
        # query role cannot read that document row to name it.
        seen: dict[Table, set[tuple[str, str]]] = {
            "documents": set(docs.values()),
            "chunks": {docs.get(i, ("?", f"document {i}")) for i in chunk_doc_ids},
        }
        allowed = {
            (src, d)
            for src, d in universe
            if must_return(oracles[src].can_read(email, d), include_link_shares=include_link_shares)
        }
        may_see = allowed | lagging.get(email, set())  # a leak is anything outside this
        settled = {(src, d) for src, d in allowed - excused if src not in pending}
        for vector in probes:
            for path in PATHS:
                result = searcher(query_engine, principals, vector, k=PROBE_K, path=path,
                                  ef_search=PROBE_EF_SEARCH)  # fmt: skip
                if path == "exact" and settled and not result.hits:
                    # The exact path returns min(k, visible) chunks: nothing back for someone who
                    # may open documents means the probe proved nothing. Never pass vacuously.
                    over.append(Violation("over-denial", email, "?", "search returned nothing",
                                          Access.READ, "search"))  # fmt: skip
                for hit in result.hits:
                    if (hit.source, hit.external_id) not in may_see:
                        oracle = oracles.get(hit.source)
                        access = oracle.can_read(email, hit.external_id) if oracle else Access.NONE
                        leaks.append(
                            Violation("leak", email, hit.source, hit.external_id, access, "search")
                        )
        for table in TABLES:
            visible = seen[table]
            for src, d in sorted(visible - may_see):
                oracle = oracles.get(src)
                access = oracle.can_read(email, d) if oracle is not None else Access.NONE
                leaks.append(Violation("leak", email, src, d, access, table))
            for src, d in sorted(allowed - visible):
                if src in pending:
                    continue  # a change parag cannot have seen yet may still be on its way
                if table == "chunks" and (src, d) not in seen["documents"]:
                    continue  # already reported once, for documents
                access = oracles[src].can_read(email, d)
                v = Violation("over-denial", email, src, d, access, table)
                (held if (src, d) in excused else over).append(v)
    return CheckReport(len(people), len(universe), len(people) * len(universe), leaks, over, held)
