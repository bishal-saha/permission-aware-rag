"""The Procrastinate side of the job interface: the only module that imports Procrastinate.

- Jobs live in Postgres, in the `parag_jobs` schema migration 0004 installed (Procrastinate 3.12),
  reached as the INGEST login with `search_path=parag_jobs`.
- One task, `parag.run_job(kind, source)`, runs `jobs.run_job` with the worker's `Runtime`.
- `parag.tick` runs every minute and enqueues whatever `due_jobs` says is due. A `queueing_lock`
  per (kind, source) keeps at most one of each waiting, however many ticks fire meanwhile, and
  the per-source advisory lock in the engine keeps two passes of a source from running at once.
"""

from typing import Any

from procrastinate import App, PsycopgConnector
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy.engine import make_url

from permission_aware_rag.jobs import Job, JobKind, JobQueue, Runtime, Schedule, due_jobs, run_job

JOBS_SCHEMA = "parag_jobs"


def conninfo(sqlalchemy_url: str) -> str:
    """A libpq connection string from a SQLAlchemy URL (postgresql+psycopg://…)."""
    url = make_url(sqlalchemy_url).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


class ParagJobs:
    """The app, its tasks, and the runtime they run with (set by the worker before it starts)."""

    def __init__(self, ingest_url: str, schedule: Schedule | None = None) -> None:
        self.runtime: Runtime | None = None
        self.schedule = schedule or Schedule.default()
        self.app = App(
            connector=PsycopgConnector(
                conninfo=conninfo(ingest_url),
                kwargs={"options": f"-c search_path={JOBS_SCHEMA}"},
            )
        )
        self.app.task(name="parag.run_job", queue="parag", pass_context=False)(self._run)
        self.app.periodic(cron="* * * * *", periodic_id="parag.tick")(
            self.app.task(name="parag.tick", queue="parag", pass_context=False)(self._tick)
        )

    def _rt(self) -> Runtime:
        if self.runtime is None:
            raise RuntimeError("the worker has no runtime: set ParagJobs.runtime before running")
        return self.runtime

    def _run(self, kind: JobKind, source: str | None) -> None:
        run_job(Job(kind, source), self._rt(), self.queue())

    def _tick(self, timestamp: int) -> None:
        rt = self._rt()
        with rt.ingest.connect() as conn:
            due = due_jobs(conn, self.schedule, rt.connectors)
        queue = self.queue()
        for job in due:
            queue.enqueue(job)

    def queue(self) -> "ProcrastinateQueue":
        return ProcrastinateQueue(self.app)

    def run_worker(self, *, wait: bool = True, **kwargs: Any) -> None:
        # One slot per source plus one for the embed job, so a long reconcile of one source does
        # not starve the others' passes (they would go stale and be hidden). Two passes of the
        # same source still never overlap: the queueing lock and the engine's advisory lock.
        # A one-shot run (wait=False) stays single-slot: it must drain everything queued,
        # including what the tick queues while it runs, before it exits.
        sources = len(self.runtime.connectors) if self.runtime is not None else 1
        kwargs.setdefault("concurrency", sources + 1 if wait else 1)
        self.app.run_worker(queues=["parag"], wait=wait, install_signal_handlers=wait, **kwargs)


class ProcrastinateQueue(JobQueue):
    def __init__(self, app: App) -> None:
        self.app = app

    def enqueue(self, job: Job) -> None:
        task = self.app.configure_task("parag.run_job", queueing_lock=job.lock)
        try:
            task.defer(kind=job.kind, source=job.source)
        except AlreadyEnqueued:
            pass  # one is already waiting: it will see the latest state when it runs
