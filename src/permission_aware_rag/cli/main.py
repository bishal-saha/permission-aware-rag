"""The `parag` command line."""

import time
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from permission_aware_rag import __version__, demo
from permission_aware_rag.cli import sync as sync_cli
from permission_aware_rag.config import Settings
from permission_aware_rag.db import scoped
from permission_aware_rag.doctor import (
    UnsafeQueryRole,
    check_query_role,
    make_query_engine,
)
from permission_aware_rag.doctor import warnings as doctor_warnings
from permission_aware_rag.identity.expand import expand
from permission_aware_rag.principals import InvalidPrincipal
from permission_aware_rag.store import migrate
from permission_aware_rag.sync import freshness

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
db_app = typer.Typer(no_args_is_help=True, help="Database: migrations and checks.")
demo_app = typer.Typer(no_args_is_help=True, help="The Kestrel Outfitters demo workspace.")
ingest_app = typer.Typer(no_args_is_help=True, help="Ingest: embeddings.")
app.add_typer(db_app, name="db")
app.add_typer(ingest_app, name="ingest")
app.add_typer(demo_app, name="demo")
app.add_typer(sync_cli.sync_app, name="sync")
app.command("worker")(sync_cli.worker)
console = Console()

# Questions `demo synth --check` searches for every person, on both query paths.
SYNTH_PROBES = ["Who approves refunds?", "What is the FY27 marketing budget?",
                "How does checkout talk to payments?"]  # fmt: skip

# The deliberately unfiltered query `peek` runs: no WHERE, no permission join. Only row-level
# security decides what comes back.
PEEK_SQL = text(
    "SELECT d.source, d.title, c.text FROM parag.chunks c "
    "JOIN parag.documents d ON d.id = c.document_id ORDER BY d.source, d.title"
)


@app.callback()
def main() -> None:
    """permission-aware-rag: documents and their source permissions, enforced in Postgres."""


def _url(value: str | None, env: str) -> str:
    if not value:
        console.print(f"[red]Set {env}[/red] (see the README quick start).")
        raise typer.Exit(2)
    return value


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(f"permission-aware-rag {__version__}")


@db_app.command("upgrade")
def db_upgrade() -> None:
    """Apply migrations (as the schema owner)."""
    migrate.upgrade(_url(Settings().owner_database_url, "PARAG_OWNER_DATABASE_URL"))
    console.print("Database is up to date.")


@db_app.command("doctor")
def db_doctor() -> None:
    """Check that the query connection cannot read around row-level security."""
    url = _url(Settings().query_database_url, "PARAG_QUERY_DATABASE_URL")
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            user = conn.execute(text("SELECT current_user")).scalar_one()
            problems = check_query_role(conn)
            notes = [] if problems else doctor_warnings(conn)
    finally:
        engine.dispose()
    if problems:
        console.print(f"[red]UNSAFE[/red] query role {escape(user)}:")
        for p in problems:
            console.print(f"  - {escape(p)}")
        raise typer.Exit(1)
    console.print(
        f"[green]OK[/green] query role {escape(user)} cannot read around row-level security."
    )
    for note in notes:
        console.print(f"[yellow]note[/yellow] {escape(note)}")


def _embed(settings: Settings, *, reembed: bool = False) -> None:
    from permission_aware_rag.ingest.embed import (
        EmbedderUnavailable,
        ModelMismatch,
        embed_pending,
        make_embedder,
    )

    engine = create_engine(
        _url(settings.ingest_database_url, "PARAG_INGEST_DATABASE_URL"), poolclass=NullPool
    )
    started = time.monotonic()
    try:
        report = embed_pending(engine, make_embedder(settings.embedding_model), reembed=reembed)
    except EmbedderUnavailable as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    except ModelMismatch as exc:
        console.print(f"[red]{escape(str(exc))}[/red] (use --reembed to switch models)")
        raise typer.Exit(1) from None
    finally:
        engine.dispose()
    noun = "chunk" if report.embedded == 1 else "chunks"
    console.print(
        f"Embedded {report.embedded} {noun} with {escape(report.model)} "
        f"in {time.monotonic() - started:.1f}s."
    )


@ingest_app.command("embed")
def ingest_embed(
    reembed: Annotated[
        bool, typer.Option(help="Switch the index to the configured model: re-embed everything.")
    ] = False,
) -> None:
    """Embed every chunk that has no embedding yet (as the ingest role)."""
    _embed(Settings(), reembed=reembed)


@demo_app.command("seed")
def demo_seed(
    reset: Annotated[bool, typer.Option(help="Delete all existing data first.")] = False,
) -> None:
    """Load the Kestrel Outfitters demo (as the ingest role)."""
    engine = create_engine(
        _url(Settings().ingest_database_url, "PARAG_INGEST_DATABASE_URL"), poolclass=NullPool
    )
    try:
        with engine.begin() as conn:
            if reset:
                demo.reset(conn)
            elif conn.execute(text("SELECT count(*) FROM parag.documents")).scalar_one():
                console.print("Data exists already; use --reset to replace it.")
                raise typer.Exit(1)
            demo.seed(conn)
    finally:
        engine.dispose()
    console.print(f"Seeded {len(demo.DOCUMENTS)} documents. People:")
    for email, role in demo.PEOPLE.items():
        console.print(f"  {email}  {role}")


@demo_app.command("synth")
def demo_synth(
    seed: Annotated[int, typer.Option(help="Seed for the synthetic org.")] = 7,
    people: Annotated[int, typer.Option(help="Number of people.")] = 50,
    documents: Annotated[int, typer.Option(help="Number of documents.")] = 2000,
    reset: Annotated[bool, typer.Option(help="Delete all existing data first.")] = False,
    check: Annotated[
        bool, typer.Option(help="Compare what each person can see with the fake sources.")
    ] = False,
    embed: Annotated[bool, typer.Option(help="Embed the chunks after the sync.")] = True,
) -> None:
    """Sync the synthetic Kestrel org from three fake sources, and optionally run the leak check."""
    from permission_aware_rag.connectors.fake.world import kestrel_world, sync_world
    from permission_aware_rag.identity.cache import PrincipalCache
    from permission_aware_rag.leakcheck import check as leak_check

    try:
        world = kestrel_world(seed, people=people, documents=documents)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    settings = Settings()
    ingest = create_engine(
        _url(settings.ingest_database_url, "PARAG_INGEST_DATABASE_URL"), poolclass=NullPool
    )
    started = time.monotonic()
    try:
        with ingest.begin() as conn:
            if reset:
                demo.reset(conn)
            elif conn.execute(text("SELECT count(*) FROM parag.documents")).scalar_one():
                console.print("Data exists already; use --reset to replace it.")
                raise typer.Exit(1)
            # The fake sources run on the database's clock, so a planted expiry means the same
            # moment to the fake (the oracle) and to row-level security.
            world.drive.now = freshness.clock(conn)
            reports = sync_world(conn, world)
            for r in reports:  # a snapshot nothing will resync: vouch for it for a long time
                demo.vouch_for_demo(conn, r.source)
    finally:
        ingest.dispose()
    table = Table(title=f"Synced the synthetic org (seed {seed}, {people} people)")
    for col in ("source", "documents", "memberships", "identity links", "unresolved users"):
        table.add_column(col, justify="right" if col != "source" else "left")
    for r in reports:
        table.add_row(r.source, str(r.added), str(r.memberships), str(r.links),
                      str(r.unresolved_users))  # fmt: skip
    console.print(table)
    console.print(f"Synced in {time.monotonic() - started:.1f}s.")
    if embed:
        _embed(settings)
    if not check:
        return

    query = make_query_engine(
        _url(settings.query_database_url, "PARAG_QUERY_DATABASE_URL"), poolclass=NullPool
    )
    started = time.monotonic()
    try:
        probes = []
        if embed:  # search on both query paths too, for every person
            from permission_aware_rag.ingest.embed import make_embedder

            probes = make_embedder(settings.embedding_model).embed(SYNTH_PROBES)
        report = leak_check(
            query, PrincipalCache(), world.check_emails(), world.oracles(), probes=probes
        )
    except UnsafeQueryRole as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    finally:
        query.dispose()
    searched = f", {len(probes) * 2} searches each" if probes else ""
    console.print(
        f"Checked {report.people} people x {report.documents:,} documents = "
        f"{report.pairs:,} pairs{searched} in {time.monotonic() - started:.1f}s: "
        f"{len(report.leaks)} leaks, {len(report.over_denials)} over-denials."
    )
    for v in [*report.leaks, *report.over_denials][:20]:
        console.print(f"  [red]{escape(str(v))}[/red]")
    if not report.ok:
        raise typer.Exit(1)


@app.command()
def ask(
    question: str,
    as_user: Annotated[str, typer.Option("--as", help="Email of the user asking.")],
    k: Annotated[int, typer.Option(help="How many chunks to return.", min=1, max=20)] = 5,
) -> None:
    """Search as a user: the k nearest chunks they may read, with citations."""
    from permission_aware_rag.ingest.embed import (
        EmbedderUnavailable,
        ModelMismatch,
        check_model,
        make_embedder,
    )
    from permission_aware_rag.query.search import search

    settings = Settings()
    engine = make_query_engine(
        _url(settings.query_database_url, "PARAG_QUERY_DATABASE_URL"), poolclass=NullPool
    )
    try:
        embedder = make_embedder(settings.embedding_model)
        with engine.connect() as conn:
            check_model(conn, embedder)
            held = expand(conn, as_user)
        result = search(engine, held, embedder.embed([question])[0], k=k,
                        exact_max=settings.exact_path_max_chunks)  # fmt: skip
    except (InvalidPrincipal, EmbedderUnavailable) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    except (UnsafeQueryRole, ModelMismatch) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    finally:
        engine.dispose()
    table = Table(title=f"{escape(question)} (asked as {escape(as_user)})")
    for col in ("score", "source", "document", "chunk"):
        table.add_column(col, justify="right" if col == "score" else "left")
    for h in result.hits:
        table.add_row(f"{1 - h.distance:.2f}", escape(h.source), escape(h.title),
                      escape(h.text[:90] + ("…" if len(h.text) > 90 else "")))  # fmt: skip
    console.print(table)
    note = "" if result.complete else f"; fewer than {k} chunks found"
    console.print(f"{len(result.hits)} cited chunks, {result.path} path{note}.")


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Interface to listen on.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on.")] = 8080,
) -> None:
    """Run the query API (POST /query)."""
    import uvicorn

    from permission_aware_rag.api.app import create_app
    from permission_aware_rag.ingest.embed import EmbedderUnavailable

    settings = Settings()
    if settings.api_key is None or not settings.api_key.get_secret_value():
        console.print("[red]Set PARAG_API_KEY[/red]: callers authenticate with it.")
        raise typer.Exit(2)
    _url(settings.query_database_url, "PARAG_QUERY_DATABASE_URL")
    try:
        api = create_app(settings)
    except EmbedderUnavailable as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    uvicorn.run(api, host=host, port=port)


@app.command()
def principals(email: str) -> None:
    """List every principal a user holds (self, domain, publics, nested groups)."""
    engine = make_query_engine(
        _url(Settings().query_database_url, "PARAG_QUERY_DATABASE_URL"), poolclass=NullPool
    )
    try:
        with engine.connect() as conn:
            for p in sorted(expand(conn, email)):
                typer.echo(p)
    except InvalidPrincipal as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    except UnsafeQueryRole as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    finally:
        engine.dispose()


@app.command()
def peek(
    as_user: Annotated[str, typer.Option("--as", help="Email of the user to query as.")],
) -> None:
    """Run an UNFILTERED query as a user and show what row-level security lets through."""
    engine = make_query_engine(
        _url(Settings().query_database_url, "PARAG_QUERY_DATABASE_URL"), poolclass=NullPool
    )
    try:
        with engine.connect() as conn:
            held = expand(conn, as_user)
        with scoped(engine, held) as conn:
            rows = conn.execute(PEEK_SQL).all()
    except InvalidPrincipal as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(2) from None
    except UnsafeQueryRole as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    finally:
        engine.dispose()
    table = Table(title=f"Unfiltered chunk query, run as {escape(as_user)}")
    for col in ("source", "document", "chunk"):
        table.add_column(col)
    for row in rows:
        table.add_row(escape(row.source), escape(row.title), escape(row.text))
    console.print(table)
    noun = "chunk" if len(rows) == 1 else "chunks"
    console.print(f"{len(rows)} {noun} visible to {escape(as_user)}.")
