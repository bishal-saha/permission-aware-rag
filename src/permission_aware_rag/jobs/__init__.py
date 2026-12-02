"""Background jobs, behind a thin interface (design §11.2 item 3).

A `Job` is one pass over one source (`changes`, `identity`, `reconcile`) or the embedding catch-up
(`embed`). `run_job` does the work; a `JobQueue` decides where and when: `InlineQueue` runs it at
once (tests, `parag sync run`), `ProcrastinateQueue` (in `procrastinate_app`) defers it to the
Postgres-backed worker (`parag worker`). Nothing outside `procrastinate_app` imports Procrastinate,
so swapping the queue touches one module.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal, Protocol

from sqlalchemy import Connection, Engine, text

from permission_aware_rag.connectors.base import Connector
from permission_aware_rag.ingest.embed import Embedder, EmbedReport, embed_pending
from permission_aware_rag.sync import engine as passes
from permission_aware_rag.sync import freshness
from permission_aware_rag.sync.engine import DEFAULT_POLICY, SyncPolicy, SyncReport

JobKind = Literal["changes", "identity", "reconcile", "embed"]
JOB_KINDS: tuple[JobKind, ...] = ("changes", "identity", "reconcile", "embed")


@dataclass(frozen=True, slots=True)
class Job:
    kind: JobKind
    source: str | None = None  # None only for "embed"

    def __post_init__(self) -> None:
        if self.kind not in JOB_KINDS:
            raise ValueError(f"unknown job kind {self.kind!r}")
        if (self.source is None) != (self.kind == "embed"):
            raise ValueError("a sync job needs a source; the embed job takes none")

    @property
    def lock(self) -> str:
        """At most one queued job per (kind, source)."""
        return f"parag:{self.kind}:{self.source or '*'}"


class JobQueue(Protocol):
    def enqueue(self, job: Job) -> None: ...


class UnknownSource(LookupError):
    """A job for a source no configured connector serves: refused, not silently skipped."""


@dataclass(slots=True)
class Runtime:
    """What a job needs: the ingest engine (never the owner's), the connectors, the embedder."""

    ingest: Engine
    connectors: Mapping[str, Connector]
    embedder: Embedder | None = None
    policy: SyncPolicy = field(default_factory=lambda: DEFAULT_POLICY)


def run_job(job: Job, rt: Runtime, queue: JobQueue | None = None) -> SyncReport | EmbedReport:
    """Run one job now. A failed pass is recorded (`last_error`) and re-raised; it vouches for
    nothing, so the source goes stale, then hidden, if it keeps failing. A change feed that cannot
    say what changed enqueues a reconcile."""
    if job.kind == "embed":
        if rt.embedder is None:
            raise RuntimeError("the embed job needs an embedder")
        return embed_pending(rt.ingest, rt.embedder)
    source, kind = job.source, job.kind
    if source is None:  # pragma: no cover - Job.__post_init__ refuses this
        raise ValueError("a sync job needs a source")
    connector = rt.connectors.get(source)
    if connector is None or connector.source != source:
        raise UnknownSource(f"no connector for source {source!r}")
    run = {"changes": passes.sync_changes, "identity": passes.sync_identity,
           "reconcile": passes.reconcile}[kind]  # fmt: skip
    try:
        with rt.ingest.begin() as conn:
            report = run(conn, connector, policy=rt.policy)
    except Exception as exc:
        try:
            with rt.ingest.begin() as conn:
                freshness.record_error(
                    conn, source, kind, f"{type(exc).__name__}: {exc}", rt.policy.max_age
                )
        except Exception as record_exc:  # never let the bookkeeping hide the real failure
            exc.add_note(f"(recording this error failed too: {record_exc!r})")
        raise
    if report.needs_reconcile:
        with rt.ingest.begin() as conn:
            freshness.record_error(
                conn, source, kind, "feed cannot say: reconcile queued", rt.policy.max_age
            )
        if queue is not None:
            queue.enqueue(Job("reconcile", source))
    return report


@dataclass(slots=True)
class InlineQueue:
    """Runs each job at once, in this process (tests and the CLI). Follow-up jobs run too."""

    rt: Runtime
    ran: list[tuple[Job, SyncReport | EmbedReport]] = field(default_factory=list)

    def enqueue(self, job: Job) -> None:
        self.ran.append((job, run_job(job, self.rt, self)))


@dataclass(frozen=True, slots=True)
class Schedule:
    every: Mapping[JobKind, timedelta]

    @classmethod
    def default(cls) -> "Schedule":
        return cls({"changes": timedelta(minutes=1), "identity": timedelta(minutes=5),
                    "reconcile": timedelta(hours=1), "embed": timedelta(minutes=1)})  # fmt: skip


def due_jobs(conn: Connection, schedule: Schedule, sources: Iterable[str]) -> list[Job]:
    """What should be queued now (ingest or owner connection): each kind of pass whose last run
    (success or failure) is older than its interval, by the database clock. A source never
    reconciled gets only a reconcile (a change feed has nothing to resume from yet). The embed
    catch-up is always due: it is cheap when nothing is pending."""
    now = freshness.clock(conn)
    rows = conn.execute(
        text("SELECT source, kind, last_run_at, cursor FROM parag.sync_state")
    ).all()
    last = {(r.source, r.kind): r.last_run_at for r in rows}
    reconciled = {r.source for r in rows if r.kind == "changes" and r.cursor is not None}
    due: list[Job] = []
    for source in sorted(set(sources)):
        kinds: tuple[freshness.Kind, ...] = (
            freshness.KINDS if source in reconciled else ("reconcile",)
        )
        for kind in kinds:
            ran = last.get((source, kind))
            if ran is None or ran + schedule.every[kind] <= now:
                due.append(Job(kind, source))
    due.append(Job("embed"))
    return due
