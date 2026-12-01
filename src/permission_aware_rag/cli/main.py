"""The `parag` command line."""

import typer

from permission_aware_rag import __version__

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)


@app.callback()
def main() -> None:
    """permission-aware-rag: documents and their source permissions, enforced in Postgres."""


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(f"permission-aware-rag {__version__}")
