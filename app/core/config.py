from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    app_name: str = "HireTrack"
    database_url: str
    db_echo: bool = False
    # Worker processes. WEB_CONCURRENCY is also what `fastapi run` (uvicorn)
    # reads for its worker count, so one variable sets both. Each worker has
    # its own connection pool and hashing slots, so budgets divide by this.
    web_concurrency: int = 1

    # Connection pool: at most pool_size + max_overflow connections per
    # process (so workers x that in total). A request that can't get one waits pool_timeout seconds, then
    # fails. Load testing (Day 17) is how you find the right numbers; it also
    # showed that a 30 second wait is worse than failing fast with a 503.
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: float = 5.0
    # Redis cache (Day 18). If Redis is down the API still works, just slower.
    redis_url: str = "redis://localhost:6379/0"

    # Object storage for resume files (Day 22): any S3-compatible store.
    # Locally SeaweedFS from docker-compose; for AWS S3 leave the endpoint empty.
    s3_endpoint_url: str | None = "http://localhost:8333"
    s3_public_endpoint_url: str | None = None  # if browsers reach it elsewhere
    s3_access_key: str = "hiretrack"
    s3_secret_key: str = "hiretrack-local-secret"
    s3_region: str = "us-east-1"
    s3_bucket: str = "hiretrack-resumes"
    upload_url_seconds: int = 600  # how long an upload form stays valid
    download_url_seconds: int = 300  # how long a download link stays valid
    cache_enabled: bool = True
    cache_ttl_seconds: int = 30  # job lists and job pages
    embedding_cache_ttl_seconds: int = 86_400  # a query's vector never changes

    # Rate limits (Day 19), shared by every worker through Redis. Turn off only
    # for load tests, which send every request from one address.
    rate_limit_enabled: bool = True
    login_ip_limit: int = 20  # sign-in attempts per minute from one address
    login_failure_limit: int = 5  # failed sign-ins per account...
    login_failure_window_seconds: int = 900  # ...in 15 minutes
    register_ip_limit: int = 10  # new accounts per hour from one address
    resume_parse_limit: int = 10  # AI resume parses per user per hour

    # Email notifications (Day 23). Locally Mailpit from docker-compose catches
    # everything (inbox at http://localhost:8025); nothing reaches real people.
    email_enabled: bool = True
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = False  # turn on for real providers
    email_from: str = "HireTrack <no-reply@hiretrack.local>"
    public_base_url: str = "http://localhost:8000"  # for links in emails

    # Background tasks (Day 21): a Postgres-backed queue and worker.
    task_max_attempts: int = 5  # then the task is dead-lettered
    task_lease_seconds: int = 300  # a crashed worker's task is retried after this
    task_backoff_base_seconds: float = 5.0  # retries wait up to 5, 10, 20, 40 s...
    task_backoff_max_seconds: float = 600.0  # ...but never more than 10 minutes
    worker_poll_seconds: float = 1.0  # how often an idle worker checks for work

    # Requests beyond the pool size wait this long for a turn, then get 503.
    request_queue_seconds: float = 10.0

    # Argon2 is slow on purpose (that's what makes password guessing
    # expensive), so only this many hashes run at once per worker; 0 means half
    # the CPU cores shared across all workers. Extra sign-ins wait up to password_hash_wait_seconds (short, since a
    # waiting sign-in holds a worker thread), then get 503 with Retry-After.
    password_hash_concurrency: int = 0  # 0 = half the cores / workers, at least 1
    password_hash_wait_seconds: float = 1.0

    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    refresh_token_days: int = 7

    # Browser origins allowed to call the API (set as a JSON list in .env).
    cors_origins: list[str] = ["http://localhost:3000"]

    # AI. "fake" runs without an API key (offline development and tests).
    llm_provider: Literal["anthropic", "fake"] = "anthropic"
    anthropic_api_key: str | None = None
    llm_model: str = "claude-haiku-5-5"
    llm_timeout_seconds: float = 30.0
    # Prompt-injection defenses for resume parsing. Turn off only to see what
    # an attack does without them (Day 15 demo); never in production.
    guardrails_enabled: bool = True

    # Embeddings run locally with fastembed. "fake" skips the model download.
    embedding_provider: Literal["fastembed", "fake"] = "fastembed"
    embedding_model: str = "BAAI/bge-small-en-v1.5"


settings = Settings()
