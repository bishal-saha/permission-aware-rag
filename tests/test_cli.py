from typer.testing import CliRunner

from permission_aware_rag import __version__
from permission_aware_rag.cli.main import app


def test_version_prints_the_version() -> None:
    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"permission-aware-rag {__version__}"
