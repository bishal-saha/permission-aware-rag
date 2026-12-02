"""Jobs: the scheduler, the runner, and real round trips through Procrastinate."""

from datetime import timedelta

import pytest
from conftest import Dsns
from sqlalchemy import Engine, text
from test_full_sync import ALICE, Doc, ListConnector

from permission_aware_rag.connectors.base import Acl
from permission_aware_rag.connectors.fake.world import NOW
from permission_aware_rag.ingest.embed import HashEmbedder
from permission_aware_rag.jobs import (
    InlineQueue,
    Job,
    Runtime,
    Schedule,
    UnknownSource,
    due_jobs,
    run_job,
)
from permission_aware_rag.sync import freshness

pytestmark = pytest.mark.usefixtures("clean_db")

QUEUED = text(
    "SELECT task_name, args->>'kind' AS kind, args->>'source' AS source "
    "FROM parag_jobs.procrastinate_jobs WHERE status = 'todo' ORDER BY id"
)


def connector(source: str = "list") -> ListConnector:
    return ListConnector(source=source, docs={"d1": Doc("D", "budget", Acl(frozenset({ALICE})))})


@pytest.fixture
def empty_queue(owner_engine: Engine) -> None:
    with owner_engine.begin() as conn:
        conn.execute(text("TRUNCATE parag_jobs.procrastinate_jobs CASCADE"))


def test_job_shape() -> None:
    assert Job("embed").lock == "parag:embed:*"
    assert Job("changes", "gdrive").lock == "parag:changes:gdrive"
    for bad in (lambda: Job("changes"), lambda: Job("embed", "gdrive"),
                lambda: Job("rebuild", "gdrive")):  # type: ignore[arg-type]  # fmt: skip
        with pytest.raises(ValueError):
            bad()


def test_due_jobs_follow_the_schedule(ingest_engine: Engine, owner_engine: Engine) -> None:
    schedule = Schedule.default()
    with ingest_engine.begin() as conn:
        assert due_jobs(conn, schedule, ["list"]) == [Job("reconcile", "list"), Job("embed")]
    InlineQueue(Runtime(ingest_engine, {"list": connector()})).enqueue(Job("reconcile", "list"))
    with ingest_engine.begin() as conn:
        assert due_jobs(conn, schedule, ["list"]) == [Job("embed")]  # all three just ran
    with owner_engine.begin() as conn:
        freshness.freeze_clock(conn, NOW + timedelta(minutes=5))
    with ingest_engine.begin() as conn:
        assert due_jobs(conn, schedule, ["list"]) == [
            Job("changes", "list"), Job("identity", "list"), Job("embed")]  # fmt: skip


def test_a_failed_pass_is_recorded_and_vouches_for_nothing(ingest_engine: Engine) -> None:
    c = connector()
    rt = Runtime(ingest_engine, {"list": c})
    run_job(Job("reconcile", "list"), rt)
    c.docs["d1"].content = "changed"
    c.fail_on = "d1"
    with ingest_engine.begin() as conn:
        before = {s.kind: s.fresh_as_of for s in freshness.status(conn)[0].kinds}
    with pytest.raises(RuntimeError, match="source went away"):
        run_job(Job("reconcile", "list"), rt)
    with ingest_engine.begin() as conn:
        status = freshness.status(conn)[0]
    errors = {k.kind: k.last_error for k in status.kinds}
    assert errors["reconcile"] == "RuntimeError: source went away"
    assert {k.kind: k.fresh_as_of for k in status.kinds} == before


def test_an_unknown_source_is_refused(ingest_engine: Engine) -> None:
    with pytest.raises(UnknownSource):
        run_job(Job("changes", "nowhere"), Runtime(ingest_engine, {}))
    with pytest.raises(UnknownSource):  # registered under another source's name
        run_job(Job("changes", "gdrive"), Runtime(ingest_engine, {"gdrive": connector("list")}))


def test_an_incomplete_feed_queues_a_reconcile(ingest_engine: Engine) -> None:
    queue = InlineQueue(Runtime(ingest_engine, {"list": connector()}))
    queue.enqueue(Job("changes", "list"))  # never reconciled: the feed has no cursor yet
    assert [job for job, _ in queue.ran] == [Job("reconcile", "list"), Job("changes", "list")]
    with ingest_engine.begin() as conn:
        assert freshness.hidden_sources(conn) == []


@pytest.mark.usefixtures("empty_queue")
def test_procrastinate_round_trip(dsns: Dsns, ingest_engine: Engine) -> None:
    from permission_aware_rag.jobs.procrastinate_app import ParagJobs

    jobs = ParagJobs(dsns.ingest)
    jobs.runtime = Runtime(ingest_engine, {"list": connector()}, HashEmbedder())
    with jobs.app.open():
        jobs.queue().enqueue(Job("reconcile", "list"))
        jobs.queue().enqueue(Job("reconcile", "list"))  # deduped by the queueing lock
    with ingest_engine.connect() as conn:
        assert [tuple(r) for r in conn.execute(QUEUED)] == [("parag.run_job", "reconcile", "list")]
    jobs.run_worker(wait=False)
    with ingest_engine.connect() as conn:
        assert conn.execute(QUEUED).all() == []
        assert freshness.hidden_sources(conn) == []
        assert conn.execute(text("SELECT count(*) FROM parag.documents")).scalar_one() == 1


@pytest.mark.usefixtures("empty_queue")
def test_tick_enqueues_what_is_due(dsns: Dsns, ingest_engine: Engine) -> None:
    from permission_aware_rag.jobs.procrastinate_app import ParagJobs

    jobs = ParagJobs(dsns.ingest)
    jobs.runtime = Runtime(ingest_engine, {"list": connector(), "other": connector("other")})
    with jobs.app.open():
        jobs._tick(0)
        jobs._tick(60)  # a second tick before the worker ran adds nothing
    with ingest_engine.connect() as conn:
        assert [tuple(r)[1:] for r in conn.execute(QUEUED)] == [
            ("reconcile", "list"), ("reconcile", "other"), ("embed", None)]  # fmt: skip
