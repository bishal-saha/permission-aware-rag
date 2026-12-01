"""Settings, read from PARAG_* environment variables."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PARAG_")

    # The owner/ingest connection: runs migrations, sync and ingest. Never used for queries.
    database_url: str | None = None
    # The query connection: a login role that is a member of parag_query and nothing more.
    query_database_url: str | None = None
    # How long an expanded principal set may be reused (seconds). A membership change
    # invalidates it sooner; this is only the backstop.
    principal_cache_ttl_s: float = 60.0
