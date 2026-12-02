"""`parag sync …` and `parag worker` against a real database, with the small fake world."""

import pytest
from conftest import Dsns
from typer.testing import CliRunner

from permission_aware_rag.cli.main import app
from permission_aware_rag.cli.sync import parse_duration

runner = CliRunner()


@pytest.fixture
def env(dsns: Dsns, clean_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARAG_INGEST_DATABASE_URL", dsns.ingest)
    monkeypatch.setenv("PARAG_QUERY_DATABASE_URL", dsns.query)
    monkeypatch.setenv("PARAG_CONNECTORS", "demo-small")
    monkeypatch.setenv("PARAG_EMBEDDING_MODEL", "hash")
    monkeypatch.setenv("COLUMNS", "200")


def invoke(*args: str, code: int = 0) -> str:
    result = runner.invoke(app, list(args))
    assert result.exit_code == code, result.output
    return result.output


@pytest.mark.usefixtures("env")
def test_run_then_status() -> None:
    assert "No sources yet" in invoke("sync", "status")
    out = invoke("sync", "run", "gdrive")
    assert "SyncReport(source='gdrive'" in out
    status = invoke("sync", "status")
    assert "gdrive" in status and "fresh" in status and "(frozen)" in status
    assert "hidden" not in status
    invoke("sync", "run", "gdrive", "--kind", "changes")
    invoke("sync", "run", "gdrive", "--kind", "identity")


@pytest.mark.usefixtures("env")
def test_changes_before_any_reconcile_runs_one() -> None:
    out = invoke("sync", "run", "github", "--kind", "changes")
    assert out.index("needs_reconcile=False") < out.index("needs_reconcile=True")


@pytest.mark.usefixtures("env")
def test_limits_are_set_per_source_and_kind() -> None:
    invoke("sync", "run", "confluence")
    invoke("sync", "limits", "confluence", "reconcile", "2d")
    assert "max age 2 days" in invoke("sync", "limits", "confluence", "identity", "2d")
    invoke("sync", "limits", "nowhere", "identity", "2d", code=2)
    invoke("sync", "limits", "confluence", "identity", "soon", code=2)


@pytest.mark.usefixtures("env")
def test_unknown_source_and_bad_options() -> None:
    invoke("sync", "run", "nowhere", code=2)
    invoke("sync", "run", "gdrive", "--kind", "changes", "--allow-mass-delete", code=2)
    invoke("sync", "run", "gdrive", "--kind", "everything", code=2)


@pytest.mark.usefixtures("env")
def test_worker_once_reconciles_every_source_and_embeds() -> None:
    out = invoke("worker", "--once")
    assert "Worker: confluence, gdrive, github" in out
    status = invoke("sync", "status")
    assert status.count("fresh") >= 9 and "STALE" not in status


def test_the_owner_is_refused(dsns: Dsns, clean_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARAG_INGEST_DATABASE_URL", dsns.owner)
    monkeypatch.setenv("PARAG_CONNECTORS", "demo-small")
    out = invoke("sync", "run", "gdrive", code=1)
    assert "owns (or can become the owner of) parag.documents" in out


@pytest.mark.parametrize(("text", "seconds"), [("90s", 90), ("15m", 900), ("3h", 10800),
                                               ("2d", 172800)])  # fmt: skip
def test_parse_duration(text: str, seconds: int) -> None:
    assert parse_duration(text).total_seconds() == seconds
