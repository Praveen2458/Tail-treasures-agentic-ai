from functools import lru_cache
from typing import List, Optional

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    backend_base_url: str = "http://localhost:5000"
    ai_service_port: int = 8000
    allowed_origins: str = "http://localhost:8000"
    sqlite_path: str = "data/ai-service.sqlite3"
    max_batch_size: int = Field(default=25, gt=0)
    max_scan_results: int = Field(default=100, gt=0, le=250)
    approval_ttl_hours: int = Field(default=24, gt=0)
    backend_timeout_seconds: float = Field(default=30.0, gt=0)
    chat_rate_limit_per_minute: int = Field(default=30, gt=0, le=600)
    serve_demo_harness: Optional[bool] = None
    llm_provider: str = "fake"
    llm_base_url: Optional[str] = None
    llm_model: Optional[str] = None
    llm_api_key: Optional[SecretStr] = None
    llm_timeout_seconds: float = Field(default=30.0, gt=0)
    environment: str = "development"

    @field_validator("backend_base_url")
    @classmethod
    def validate_backend_base_url(cls, value: str) -> str:
        value = value.rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("BACKEND_BASE_URL must start with http:// or https://")
        return value

    @property
    def allowed_origins_list(self) -> List[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]

    @property
    def demo_harness_enabled(self) -> bool:
        if self.serve_demo_harness is not None:
            return self.serve_demo_harness
        return self.environment.lower() != "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
