import pytest
from typer.testing import CliRunner

from permission_aware_rag import __version__
from permission_aware_rag.cli.main import app


def test_version_prints_the_version() -> None:
    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"permission-aware-rag {__version__}"


def test_serve_refuses_without_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARAG_API_KEY", raising=False)
    result = CliRunner().invoke(app, ["serve"])
    assert result.exit_code == 2
    assert "PARAG_API_KEY" in result.output
