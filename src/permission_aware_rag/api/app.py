"""The query API: `POST /query` returns the chunks nearest a question that the user may read.

Who is asking: the calling service (an internal assistant, a chat backend) authenticates with the
deployment's API key and names the user in `X-Parag-User`. parag trusts that header only from a
caller holding the key; verifying end-user tokens itself (OIDC) is a later option, recorded in the
threat model.

What comes back: chunks with citations, the query path used, and whether k chunks were found. Never
a count, a total or a reason for a short result: those would say something about documents the user
cannot see.
"""

import hmac
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine

from permission_aware_rag import __version__
from permission_aware_rag.config import Settings
from permission_aware_rag.doctor import UnsafeQueryRole, check_query_role, make_query_engine
from permission_aware_rag.identity.cache import PrincipalCache
from permission_aware_rag.ingest.embed import Embedder, ModelMismatch, make_embedder
from permission_aware_rag.principals import InvalidPrincipal, user
from permission_aware_rag.query.search import search


class QueryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    k: int = Field(default=8, ge=1, le=20)


class Citation(BaseModel):
    source: str
    external_id: str
    title: str
    url: str | None
    chunk: int


class ResultOut(BaseModel):
    text: str
    score: float  # cosine similarity, 1 = identical
    citation: Citation


class QueryOut(BaseModel):
    results: list[ResultOut]
    path: Literal["exact", "hnsw"]
    complete: bool  # False when fewer than k chunks were found; never says how many exist


def create_app(
    settings: Settings,
    *,
    query_engine: Engine | None = None,
    embedder: Embedder | None = None,
) -> FastAPI:
    if settings.api_key is None or not settings.api_key.get_secret_value():
        raise ValueError("PARAG_API_KEY is not set")
    key = settings.api_key.get_secret_value().encode()
    if query_engine is None:
        if not settings.query_database_url:
            raise ValueError("PARAG_QUERY_DATABASE_URL is not set")
        query_engine = make_query_engine(settings.query_database_url)
    engine = query_engine
    # Also for an engine handed in: it must not be able to read around row-level security.
    with engine.connect() as conn:
        problems = check_query_role(conn)
    if problems:
        raise UnsafeQueryRole(problems)
    model = embedder or make_embedder(settings.embedding_model)
    cache = PrincipalCache(settings.principal_cache_ttl_s)
    app = FastAPI(title="permission-aware-rag", version=__version__, docs_url=None,
                  redoc_url=None)  # fmt: skip

    def caller(authorization: Annotated[str | None, Header()] = None) -> None:
        scheme, _, given = (authorization or "").partition(" ")
        if scheme != "Bearer" or not hmac.compare_digest(given.encode(), key):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "missing or wrong API key",
                headers={"WWW-Authenticate": "Bearer"},
            )

    def asking_user(x_parag_user: Annotated[str | None, Header()] = None) -> str:
        try:
            return user(x_parag_user or "").value
        except InvalidPrincipal:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "X-Parag-User must be an email address"
            ) from None

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/query", dependencies=[Depends(caller)])
    def query(body: QueryIn, email: Annotated[str, Depends(asking_user)]) -> QueryOut:
        with engine.connect() as conn:
            principals = cache.get(conn, email)
        vector = model.embed([body.question])[0]
        try:  # the model is checked inside the search's own transaction
            result = search(engine, principals, vector, k=body.k, model=model.name,
                            exact_max=settings.exact_path_max_chunks)  # fmt: skip
        except ModelMismatch:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "the index was built with another embedding model; re-embed first",
            ) from None
        return QueryOut(
            results=[
                ResultOut(
                    text=h.text,
                    score=round(1.0 - h.distance, 6),
                    citation=Citation(
                        source=h.source,
                        external_id=h.external_id,
                        title=h.title,
                        url=h.url,
                        chunk=h.ordinal,
                    ),
                )
                for h in result.hits
            ],
            path=result.path,
            complete=result.complete,
        )

    return app
