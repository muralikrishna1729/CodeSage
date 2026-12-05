import os
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))


class Settings(BaseSettings):
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    gemini_api_key: str = ""
    tavily_api_key: str = ""
    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    qdrant_api_key: str = ""
    qdrant_https: bool = False
    embed_model: str = "gemini-embedding-001"
    embedding_dimensions: int = 768
    embedding_batch_size: int = 32
    max_concurrent_ingest_jobs: int = 2
    ingest_worker_concurrency: int = 1
    ingest_poll_interval_seconds: int = 3
    ingest_lease_seconds: int = 90
    ingest_max_attempts: int = 3
    ingest_retry_delay_seconds: int = 15
    collection_name: str = "codesage_gemini_768"
    groq_model: str = "openai/gpt-oss-120b"
    groq_fast_model: str = "openai/gpt-oss-20b"
    openrouter_model: str = "meta-llama/llama-3.3-70b-instruct:free"
    api_key: str = Field(default="", validation_alias="CODESAGE_API_KEY")
    chunk_target_tokens: int = 400
    chunk_overlap_tokens: int = 40
    context_max_tokens: int = 4000

    @model_validator(mode="after")
    def _validate_settings(self) -> "Settings":
        if self.chunk_target_tokens <= 0:
            raise ValueError("chunk_target_tokens must be positive")
        if self.chunk_overlap_tokens < 0:
            raise ValueError("chunk_overlap_tokens must be non-negative")
        if self.chunk_overlap_tokens >= self.chunk_target_tokens:
            raise ValueError("chunk_overlap_tokens must be smaller than chunk_target_tokens")
        for name in ("context_max_tokens", "embedding_dimensions", "embedding_batch_size",
                     "max_concurrent_ingest_jobs", "ingest_worker_concurrency",
                     "ingest_poll_interval_seconds", "ingest_lease_seconds",
                     "ingest_max_attempts"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.ingest_retry_delay_seconds < 0:
            raise ValueError("ingest_retry_delay_seconds must be non-negative")
        return self

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
