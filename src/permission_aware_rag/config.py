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
    # Mass-delete guard: a pass that would delete at least this many documents AND more than this
    # share of a source holds the deletes and hides the source until an operator confirms
    # (`parag sync run <source> --reconcile --allow-mass-delete`) or the documents come back.
    mass_delete_min: int = 50
    mass_delete_fraction: float = 0.2
    # Default staleness limits (seconds) per kind of pass, copied to a source's sync_state rows
    # when they are created; `parag sync limits` changes them per source.
    max_age_changes_s: int = 15 * 60
    max_age_identity_s: int = 30 * 60
    max_age_reconcile_s: int = 3 * 60 * 60
    # How often the worker runs each kind of pass (seconds).
    every_changes_s: int = 60
    every_identity_s: int = 5 * 60
    every_reconcile_s: int = 60 * 60
    every_embed_s: int = 60
    # Which connectors the worker runs: "demo" (the seeded fake Kestrel world) until real
    # connectors arrive.
    connectors: str = "demo"
