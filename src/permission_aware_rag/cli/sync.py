"""`parag sync …` and `parag worker`: run passes, show freshness, change limits."""

import re
from datetime import timedelta
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.pool import NullPool

from permission_aware_rag.config import Settings
from permission_aware_rag.sync import freshness
from permission_aware_rag.sync.engine import SyncPolicy

sync_app = typer.Typer(no_args_is_help=True, help="Sync: run passes, freshness, limits.")
console = Console()

PassKind = Literal["changes", "identity", "reconcile"]
_DURATION = re.compile(r"^(\d+)([smhd])$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_duration(value: str) -> timedelta:
    """`90s`, `15m`, `3h`, `2d`."""
    m = _DURATION.match(value.strip())
    if m is None or int(m.group(1)) <= 0:
        raise typer.BadParameter(f"{value!r}: use a positive number with s, m, h or d (e.g. 15m)")
    return timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})


def format_age(age: timedelta) -> str:
    """15m, 3h, 2d, 90s: the same form `parse_duration` reads."""
    seconds = int(age.total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0 and seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def summary(report: object) -> str:
    """One line per pass, for people."""
    from permission_aware_rag.ingest.embed import EmbedReport
    from permission_aware_rag.sync.engine import SyncReport

    if isinstance(report, EmbedReport):
        return f"embed: {report.embedded} chunks with {report.model}"
    if not isinstance(report, SyncReport):
        return str(report)
    if report.needs_reconcile:
        return f"{report.source}: the change feed cannot say what changed; a reconcile is needed"
    parts = [
        f"{n} {label}"
        for n, label in (
            (report.changes, "feed entries"),
            (report.added, "added"),
            (report.acl_updated, "ACLs updated"),
            (report.content_updated, "content updated"),
            (report.metadata_updated, "renamed"),
            (report.deleted, "deleted"),
            (report.expired, "expired re-read"),
            (report.unresolved_users, "unresolved users"),
            (report.failed, "failed"),
        )
        if n
    ]
    line = f"{report.source}: " + (", ".join(parts) if parts else "no changes")
    if report.blocked:
        line += f"; BLOCKED: {report.held_deletes} deletes held by the mass-delete guard"
    return line


def policy_from(settings: Settings) -> SyncPolicy:
    return SyncPolicy(
        mass_delete_min=settings.mass_delete_min,
        mass_delete_fraction=settings.mass_delete_fraction,
        max_age={
            "changes": timedelta(seconds=settings.max_age_changes_s),
            "identity": timedelta(seconds=settings.max_age_identity_s),
            "reconcile": timedelta(seconds=settings.max_age_reconcile_s),
        },
    )


INGEST_ROLE_PROBLEMS = text(
    "SELECT problem FROM ("
    " SELECT 'connected as a superuser' AS problem FROM pg_roles"
    "  WHERE rolname = current_user AND rolsuper"
    " UNION ALL"
    " SELECT 'owns (or can become the owner of) parag.documents' FROM pg_class c"
    "  JOIN pg_namespace n ON n.oid = c.relnamespace"
    "  WHERE n.nspname = 'parag' AND c.relname = 'documents'"
    "    AND pg_has_role(current_user, c.relowner, 'MEMBER')"
    " UNION ALL"
    " SELECT 'not a member of parag_ingest' WHERE to_regrole('parag_ingest') IS NULL"
    "  OR NOT pg_has_role(current_user, 'parag_ingest', 'MEMBER')"
    ") AS p"
)


def ingest_role_problems(conn: Connection) -> list[str]:
    """Jobs write as parag_ingest; never as the owner (who could change policies) or a superuser
    (who skips row-level security)."""
    return [str(p) for p in conn.execute(INGEST_ROLE_PROBLEMS).scalars()]


def _ingest(settings: Settings) -> Engine:
    if not settings.ingest_database_url:
        console.print("[red]Set PARAG_INGEST_DATABASE_URL[/red] (see the README quick start).")
        raise typer.Exit(2)
    engine = create_engine(settings.ingest_database_url, poolclass=NullPool)
    with engine.connect() as conn:
        problems = ingest_role_problems(conn)
    if problems:
        engine.dispose()
        console.print("[red]Refusing to sync with this connection:[/red]")
        for p in problems:
            console.print(f"  - {escape(p)}")
        raise typer.Exit(1)
    return engine


def _runtime(settings: Settings, ingest: Engine):  # type: ignore[no-untyped-def]
    from permission_aware_rag.connectors.registry import load_connectors
    from permission_aware_rag.ingest.embed import make_embedder
    from permission_aware_rag.jobs import Runtime

    with ingest.connect() as conn:
        now = freshness.clock(conn)
    try:
        connectors = load_connectors(settings.connectors, now=now)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    return Runtime(
        ingest, connectors, make_embedder(settings.embedding_model), policy_from(settings)
    )


@sync_app.command("run")
def sync_run(
    source: str,
    kind: Annotated[str, typer.Option(help="changes, identity or reconcile.")] = "reconcile",
    allow_mass_delete: Annotated[
        bool, typer.Option(help="Reconcile only: apply deletes the mass-delete guard would hold.")
    ] = False,
) -> None:
    """Run one pass over one source now, in this process."""
    from permission_aware_rag.jobs import InlineQueue, Job, UnknownSource
    from permission_aware_rag.sync.engine import reconcile

    if kind not in ("changes", "identity", "reconcile"):
        raise typer.BadParameter("kind must be changes, identity or reconcile")
    if allow_mass_delete and kind != "reconcile":
        raise typer.BadParameter("--allow-mass-delete goes with --kind reconcile")
    settings = Settings()
    ingest = _ingest(settings)
    try:
        rt = _runtime(settings, ingest)
        if allow_mass_delete:
            connector = rt.connectors.get(source)
            if connector is None:
                console.print(f"[red]No connector for source {escape(source)}[/red]")
                raise typer.Exit(2)
            with ingest.begin() as conn:
                reports: list[object] = [
                    reconcile(conn, connector, policy=rt.policy, allow_mass_delete=True)
                ]
        else:
            queue = InlineQueue(rt)
            try:
                queue.enqueue(Job(kind, source))  # type: ignore[arg-type]
            except UnknownSource as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                raise typer.Exit(2) from None
            reports = [r for _, r in queue.ran]
    finally:
        ingest.dispose()
    for r in reports:
        console.print(escape(summary(r)))


@sync_app.command("status")
def sync_status() -> None:
    """Freshness per source and kind of pass; which sources are hidden, and why."""
    settings = Settings()
    url = settings.ingest_database_url or settings.owner_database_url
    if not url:
        console.print("[red]Set PARAG_INGEST_DATABASE_URL[/red]")
        raise typer.Exit(2)
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            now = freshness.clock(conn)
            rows = freshness.status(conn)
            frozen = conn.execute(text("SELECT frozen_at FROM parag.sync_clock")).scalar()
    finally:
        engine.dispose()
    table = Table(
        title=f"Sync freshness at {now:%Y-%m-%d %H:%M:%S %Z}" + (" (frozen)" if frozen else "")
    )
    for col in ("source", "kind", "fresh as of", "max age", "last run", "state"):
        table.add_column(col)
    for s in rows:
        for k in s.kinds:
            state = "[green]fresh[/green]" if k.fresh else "[red]STALE[/red]"
            if k.last_error:
                state += f" (last error: {escape(k.last_error[:60])})"
            table.add_row(
                s.source,
                k.kind,
                f"{k.fresh_as_of:%Y-%m-%d %H:%M:%S}" if k.fresh_as_of else "never",
                format_age(k.max_age),
                f"{k.last_run_at:%H:%M:%S}" if k.last_run_at else "-",
                state,
            )
    console.print(table)
    for s in rows:
        if s.blocked:
            console.print(f"[red]{s.source} is BLOCKED[/red]: {escape(s.blocked)}")
        elif s.hidden:
            console.print(f"[red]{s.source} is hidden[/red] until every kind is fresh again.")
    if not rows:
        console.print("No sources yet.")


@sync_app.command("limits")
def sync_limits(
    source: str,
    kind: Annotated[str, typer.Argument(help="changes, identity or reconcile.")],
    max_age: Annotated[str, typer.Argument(help="e.g. 15m, 3h, 2d.")],
) -> None:
    """Set how old a kind of pass may get before the source is hidden."""
    if kind not in freshness.KINDS:
        raise typer.BadParameter("kind must be changes, identity or reconcile")
    age = parse_duration(max_age)
    ingest = _ingest(Settings())
    try:
        with ingest.begin() as conn:
            if (
                conn.execute(
                    text("SELECT 1 FROM parag.sources WHERE name = :s"), {"s": source}
                ).first()
                is None
            ):
                console.print(f"[red]Unknown source {escape(source)}[/red]")
                raise typer.Exit(2)
            freshness.set_max_age(conn, source, kind, age)
    finally:
        ingest.dispose()
    console.print(f"{source} {kind}: max age {format_age(age)}")


def worker(
    once: Annotated[
        bool, typer.Option(help="Run what is due and queued, then exit (no waiting).")
    ] = False,
) -> None:
    """Run the background worker: every minute it queues the passes that are due, and runs them."""
    from permission_aware_rag.jobs import Schedule
    from permission_aware_rag.jobs.procrastinate_app import ParagJobs

    settings = Settings()
    ingest = _ingest(settings)
    url = settings.ingest_database_url or ""  # _ingest exits when it is unset
    schedule = Schedule(
        {
            "changes": timedelta(seconds=settings.every_changes_s),
            "identity": timedelta(seconds=settings.every_identity_s),
            "reconcile": timedelta(seconds=settings.every_reconcile_s),
            "embed": timedelta(seconds=settings.every_embed_s),
        }
    )
    jobs = ParagJobs(url, schedule)
    jobs.runtime = _runtime(settings, ingest)
    console.print(
        f"Worker: {', '.join(sorted(jobs.runtime.connectors))} "
        f"(changes every {format_age(schedule.every['changes'])}, "
        f"identity {format_age(schedule.every['identity'])}, "
        f"reconcile {format_age(schedule.every['reconcile'])})"
    )
    try:
        if once:
            with jobs.app.open():
                jobs._tick(0)
        jobs.run_worker(wait=not once)
    finally:
        ingest.dispose()
