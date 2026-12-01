"""The query API against the phase-1 Kestrel seed, embedded with the offline hash embedder."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine

from permission_aware_rag import demo
from permission_aware_rag.config import Settings
from permission_aware_rag.ingest.embed import HashEmbedder, embed_pending

KEY = "test-key-0123456789"
AUTH = {"Authorization": f"Bearer {KEY}"}


class OtherModel(HashEmbedder):
    name = "other-v1"


@pytest.fixture
def seeded(clean_db: None, ingest_engine: Engine) -> None:
    with ingest_engine.begin() as conn:
        demo.seed(conn)
    embed_pending(ingest_engine, HashEmbedder())


def make_client(query_engine: Engine, embedder: HashEmbedder | None = None) -> TestClient:
    from permission_aware_rag.api.app import create_app

    settings = Settings(api_key=SecretStr(KEY), embedding_model="hash")
    return TestClient(create_app(settings, query_engine=query_engine,
                                 embedder=embedder or HashEmbedder()))  # fmt: skip


@pytest.fixture
def client(seeded: None, query_engine: Engine) -> Iterator[TestClient]:
    with make_client(query_engine) as c:
        yield c


def ask(client: TestClient, email: str, question: str, k: int = 8) -> dict:  # type: ignore[type-arg]
    r = client.post("/query", json={"question": question, "k": k},
                    headers={**AUTH, "X-Parag-User": email})  # fmt: skip
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def titles(body: dict) -> list[str]:  # type: ignore[type-arg]
    return [r["citation"]["title"] for r in body["results"]]


def test_same_question_different_cited_answers(client: TestClient) -> None:
    q = "Who approves refunds over 500?"
    dave = ask(client, "dave@contractor.example", q)
    alice = ask(client, "alice@kestrel.example", q)
    assert titles(dave)[0] == "Refund playbook"
    assert "Refund playbook" not in titles(alice)
    assert set(titles(alice)) <= {"Staff handbook", "FY27 budget"}
    first = dave["results"][0]
    assert first["citation"] == {"source": "confluence", "external_id": "refunds",
                                 "title": "Refund playbook", "url": None, "chunk": 0}  # fmt: skip
    assert first["text"] == "Refunds over 500 need a team lead's approval."
    assert -1.0 <= first["score"] <= 1.0


def test_response_says_complete_or_not_and_nothing_more(client: TestClient) -> None:
    body = ask(client, "dave@contractor.example", "refunds", k=8)
    assert set(body) == {"results", "path", "complete"}
    assert body["complete"] is False  # dave can see one chunk
    assert body["path"] == "exact"
    assert set(body["results"][0]) == {"text", "score", "citation"}


def test_email_header_is_case_insensitive(client: TestClient) -> None:
    assert titles(ask(client, "Dave@Contractor.Example", "refunds")) == ["Refund playbook"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer not-the-key-7f3a"},
        {"Authorization": KEY},  # no "Bearer "
        {"Authorization": "Bearer "},
    ],
)
def test_missing_or_wrong_key_is_401_and_never_echoed(
    client: TestClient, headers: dict[str, str]
) -> None:
    r = client.post("/query", json={"question": "refunds"},
                    headers={**headers, "X-Parag-User": "dave@contractor.example"})  # fmt: skip
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert KEY not in r.text and "7f3a" not in r.text


@pytest.mark.parametrize("email", [None, "", "dave", "dave@contractor.example\nalice@x.example"])
def test_malformed_user_is_422(client: TestClient, email: str | None) -> None:
    headers = dict(AUTH) if email is None else {**AUTH, "X-Parag-User": email}
    r = client.post("/query", json={"question": "refunds"}, headers=headers)
    assert r.status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        {"question": ""},
        {"question": "x" * 2001},
        {"question": "x", "k": 0},
        {"question": "x", "k": 21},
        {"question": "x", "extra": 1},
    ],
)
def test_bad_body_is_422(client: TestClient, body: dict) -> None:  # type: ignore[type-arg]
    r = client.post("/query", json=body, headers={**AUTH, "X-Parag-User": "a@kestrel.example"})
    assert r.status_code == 422


def test_unknown_person_sees_only_public_and_domain(client: TestClient) -> None:
    body = ask(client, "stranger@elsewhere.example", "holiday budget refunds checkout")
    assert body["results"] == []


def test_model_mismatch_is_503(seeded: None, query_engine: Engine) -> None:
    with make_client(query_engine, OtherModel()) as c:
        r = c.post("/query", json={"question": "refunds"},
                   headers={**AUTH, "X-Parag-User": "dave@contractor.example"})  # fmt: skip
    assert r.status_code == 503
    assert "Refund" not in r.text


def test_healthz_needs_no_key_and_says_nothing(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_no_docs_endpoints(client: TestClient) -> None:
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 200  # the schema itself is public


def test_create_app_refuses_without_a_key(query_engine: Engine) -> None:
    from permission_aware_rag.api.app import create_app

    with pytest.raises(ValueError, match="PARAG_API_KEY"):
        create_app(Settings(api_key=None), query_engine=query_engine, embedder=HashEmbedder())
