"""Settings, read from PARAG_* environment variables.

Three connections, three roles:
    PARAG_OWNER_DATABASE_URL   owns the schema; runs migrations only
    PARAG_INGEST_DATABASE_URL  member of parag_ingest; sync and ingest write through it
    PARAG_QUERY_DATABASE_URL   member of parag_query only; every user query reads through it
"""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PARAG_")

    owner_database_url: str | None = None
    ingest_database_url: str | None = None
    query_database_url: str | None = None
    # How long an expanded principal set may be reused (seconds). A membership change
    # invalidates it sooner; this is only the backstop.
    principal_cache_ttl_s: float = 60.0
    # The embedding model: a sentence-transformers model name (needs `uv sync --extra local`), or
    # "hash" for the offline test embedder. Must be 384-dimensional (the chunks.embedding column).
    embedding_model: str = "ibm-granite/granite-embedding-small-english-r2"
    # The query API: the calling service authenticates with this key and names the user in the
    # X-Parag-User header. `parag serve` refuses to start without a key.
    api_key: SecretStr | None = None
    # Readers whose estimated breadth is at or below this many chunks get the exact query path.
    exact_path_max_chunks: int = 5000
