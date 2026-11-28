"""Typed application settings, loaded from environment variables prefixed ``OM_``."""

from enum import StrEnum
from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PROD = "prod"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Office-Mates"
    environment: Environment = Environment.LOCAL
    git_sha: str = "dev"

    log_level: str = "INFO"
    log_json: bool = True

    cors_origins: list[str] = Field(default_factory=list)

    # Redis: Celery broker (db 0), Celery results (db 1); later rate limits and caches.
    # Unset means "no Redis": the API still runs, without the Redis readiness check.
    redis_url: SecretStr | None = None

    # MySQL, as mysql+asyncmy://user:password@host:port/database.
    # database_url is the application account (app_rw: data only, no schema changes).
    # database_migration_url is the migrator account and is given only to the migration job.
    database_url: SecretStr | None = None
    database_migration_url: SecretStr | None = None
    database_pool_size: int = 5

    # Object storage through the S3 API. Locally: SeaweedFS from Docker Compose, so set the
    # endpoint and keys. On AWS: leave endpoint and keys unset and boto3 uses the server's
    # IAM role, which is how credentials should reach a deployed app.
    s3_bucket: str | None = None
    s3_endpoint_url: str | None = None
    s3_region: str = "us-east-1"
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None

    # Embeddings (BLUEPRINT D4): a local fastembed model, run in the worker. The cache dir
    # defaults to ~/.cache/officemates/fastembed; the Docker image bakes the model in.
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_cache_dir: str | None = None
    embedding_threads: int = Field(default=1, ge=1, le=32)  # per worker process

    # Pinecone (ADR 003): one serverless index per environment, one namespace per tenant.
    pinecone_api_key: SecretStr | None = None
    pinecone_index: str | None = None  # e.g. om-chunks-local-v1

    # Upload limits (BLUEPRINT §6.1; per-tenant limits come later).
    max_upload_bytes: int = Field(default=25 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)
    max_document_pages: int = Field(default=300, ge=1, le=5000)

    # OpenAPI docs UI is only exposed where we explicitly allow it (never in prod by default).
    docs_enabled: bool | None = None

    # Auth (ADR/blueprint D10). The signing key must be set wherever the app is deployed;
    # locally an unset key means a random one per process (sessions end on restart).
    jwt_secret: SecretStr | None = None
    access_token_minutes: int = Field(default=15, ge=1, le=60)
    refresh_token_days: int = Field(default=14, ge=1, le=90)
    # Self-service sign-up creates a tenant and its owner. Never available when deployed.
    allow_registration: bool = True

    @model_validator(mode="after")
    def _deployed_requirements(self) -> "Settings":
        if self.is_deployed:
            if self.jwt_secret is None or len(self.jwt_secret.get_secret_value()) < 32:
                raise ValueError("OM_JWT_SECRET must be set (32+ characters) when deployed")
            self.allow_registration = False
        return self

    @property
    def cookie_secure(self) -> bool:
        return self.is_deployed

    @property
    def is_deployed(self) -> bool:
        return self.environment in {Environment.STAGING, Environment.PROD}

    @property
    def show_docs(self) -> bool:
        if self.docs_enabled is not None:
            return self.docs_enabled
        return not self.is_deployed


@lru_cache
def get_settings() -> Settings:
    return Settings()
