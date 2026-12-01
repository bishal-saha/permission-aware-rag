"""The CLI against a real database: the phase-1 demo, end to end."""

import pytest
from conftest import Dsns
from typer.testing import CliRunner

from permission_aware_rag.cli.main import app

runner = CliRunner()


@pytest.fixture
def env(dsns: Dsns, clean_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARAG_OWNER_DATABASE_URL", dsns.owner)
    monkeypatch.setenv("PARAG_INGEST_DATABASE_URL", dsns.ingest)
    monkeypatch.setenv("PARAG_QUERY_DATABASE_URL", dsns.query)
    monkeypatch.setenv("COLUMNS", "200")  # keep Rich tables on one line per row
    monkeypatch.setenv("PARAG_EMBEDDING_MODEL", "hash")  # offline: no model download in tests


def seed() -> None:
    result = runner.invoke(app, ["demo", "seed", "--reset"])
    assert result.exit_code == 0, result.output


@pytest.mark.usefixtures("env")
def test_upgrade_is_idempotent() -> None:
    result = runner.invoke(app, ["db", "upgrade"])
    assert result.exit_code == 0, result.output


@pytest.mark.usefixtures("env")
@pytest.mark.parametrize(
    ("email", "visible", "hidden"),
    [
        ("alice@kestrel.example", {"Staff handbook", "FY27 budget"}, {"Architecture overview"}),
        (
            "bob@kestrel.example",
            {"Staff handbook", "Architecture overview", "checkout-service README"},
            {"FY27 budget", "Refund playbook"},
        ),
        ("dave@contractor.example", {"Refund playbook"}, {"Staff handbook", "FY27 budget"}),
        ("eve@elsewhere.example", set(), {"Staff handbook", "Refund playbook"}),
    ],
)
def test_peek_shows_only_what_the_user_may_read(
    email: str, visible: set[str], hidden: set[str]
) -> None:
    seed()
    result = runner.invoke(app, ["peek", "--as", email])
    assert result.exit_code == 0, result.output
    for title in visible:
        assert title in result.output
    for title in hidden:
        assert title not in result.output
    assert f"{len(visible)} chunk" in result.output


@pytest.mark.usefixtures("env")
def test_principals_shows_nested_groups() -> None:
    seed()
    result = runner.invoke(app, ["principals", "bob@kestrel.example"])
    assert result.exit_code == 0, result.output
    assert "repo-team:kestrel/platform" in result.output.splitlines()
    assert "group:gdrive:engineering" in result.output.splitlines()


@pytest.mark.usefixtures("env")
def test_seed_refuses_to_overwrite_without_reset() -> None:
    seed()
    result = runner.invoke(app, ["demo", "seed"])
    assert result.exit_code == 1
    assert "--reset" in result.output


@pytest.mark.usefixtures("env")
def test_doctor_ok_for_query_role() -> None:
    result = runner.invoke(app, ["db", "doctor"])
    assert result.exit_code == 0, result.output
    assert "OK" in result.output


def test_doctor_fails_for_owner(env: None, dsns: Dsns, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARAG_QUERY_DATABASE_URL", dsns.owner)
    result = runner.invoke(app, ["db", "doctor"])
    assert result.exit_code == 1
    assert "UNSAFE" in result.output


def test_peek_refuses_an_unsafe_query_url(
    env: None, dsns: Dsns, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PARAG_QUERY_DATABASE_URL", dsns.owner)
    result = runner.invoke(app, ["peek", "--as", "alice@kestrel.example"])
    assert result.exit_code == 1
    assert "unsafe query role" in result.output


@pytest.mark.usefixtures("env")
def test_bad_email_is_a_usage_error() -> None:
    result = runner.invoke(app, ["peek", "--as", "not-an-email"])
    assert result.exit_code == 2


def test_missing_url_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PARAG_QUERY_DATABASE_URL", raising=False)
    result = runner.invoke(app, ["db", "doctor"])
    assert result.exit_code == 2
    assert "PARAG_QUERY_DATABASE_URL" in result.output


@pytest.mark.usefixtures("env")
def test_demo_synth_check_is_clean() -> None:
    result = runner.invoke(
        app, ["demo", "synth", "--people", "10", "--documents", "80", "--reset", "--check"]
    )
    assert result.exit_code == 0, result.output
    assert "Embedded" in result.output and "with hash-v1" in result.output
    assert "Checked 14 people x 80 documents = 1,120 pairs, 6 searches each" in result.output
    assert "0 leaks, 0 over-denials." in result.output


@pytest.mark.usefixtures("env")
def test_demo_synth_refuses_to_mix_with_existing_data() -> None:
    seed()
    result = runner.invoke(app, ["demo", "synth", "--people", "10", "--documents", "80"])
    assert result.exit_code == 1
    assert "use --reset" in result.output


@pytest.mark.usefixtures("env")
def test_demo_synth_too_small() -> None:
    result = runner.invoke(app, ["demo", "synth", "--people", "3"])
    assert result.exit_code == 2
    assert "at least" in result.output


@pytest.mark.usefixtures("env")
def test_ingest_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARAG_EMBEDDING_MODEL", "hash")
    seed()
    result = runner.invoke(app, ["ingest", "embed"])
    assert result.exit_code == 0, result.output
    assert "Embedded 5 chunks with hash-v1" in result.output
    again = runner.invoke(app, ["ingest", "embed"])
    assert "Embedded 0 chunks" in again.output


@pytest.mark.usefixtures("env")
def test_ask_cites_only_what_the_user_may_read() -> None:
    seed()
    assert runner.invoke(app, ["ingest", "embed"]).exit_code == 0
    dave = runner.invoke(app, ["ask", "Who approves refunds over 500?",
                               "--as", "dave@contractor.example"])  # fmt: skip
    assert dave.exit_code == 0, dave.output
    assert "Refund playbook" in dave.output
    assert "1 cited chunks, exact path; fewer than 5 chunks found." in dave.output
    alice = runner.invoke(app, ["ask", "Who approves refunds over 500?",
                                "--as", "alice@kestrel.example"])  # fmt: skip
    assert alice.exit_code == 0, alice.output
    assert "Refund playbook" not in alice.output


@pytest.mark.usefixtures("env")
def test_ask_refuses_a_different_model(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    assert runner.invoke(app, ["ingest", "embed"]).exit_code == 0
    monkeypatch.setenv("PARAG_EMBEDDING_MODEL", "some/other-model")
    result = runner.invoke(app, ["ask", "refunds", "--as", "dave@contractor.example"])
    assert result.exit_code in (1, 2)  # 2 without the local extra, 1 with it (model mismatch)
    assert "Refund playbook" not in result.output


@pytest.mark.usefixtures("env")
def test_reset_also_unbinds_the_embedding_model(monkeypatch: pytest.MonkeyPatch) -> None:
    seed()
    assert runner.invoke(app, ["ingest", "embed"]).exit_code == 0  # bound to hash-v1
    from permission_aware_rag.ingest.embed import HashEmbedder

    class Other(HashEmbedder):
        name = "other-v1"

    monkeypatch.setattr("permission_aware_rag.ingest.embed.make_embedder", lambda _: Other())
    seed()  # --reset
    result = runner.invoke(app, ["ingest", "embed"])
    assert result.exit_code == 0, result.output
    assert "with other-v1" in result.output
