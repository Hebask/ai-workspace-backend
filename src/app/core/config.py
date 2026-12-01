from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    app_name: str = Field(default="AI Workspace Backend", alias="APP_NAME")
    env: str = Field(default="dev", alias="ENV")
    debug: bool = Field(default=False, alias="DEBUG")

    host: str = Field(default="0.0.0.0", alias="HOST")
    port: int = Field(default=8000, alias="PORT")

    cors_origins: str = Field(default="http://localhost:3000", alias="CORS_ORIGINS")

    jwt_secret: SecretStr | None = Field(default=None, alias="JWT_SECRET")
    jwt_alg: Literal["HS256", "HS384", "HS512"] = Field(default="HS256", alias="JWT_ALG")
    access_token_minutes: int = Field(default=60, alias="ACCESS_TOKEN_MINUTES", ge=1, le=1440)
    refresh_token_days: int = Field(default=30, alias="REFRESH_TOKEN_DAYS", ge=1, le=90)

    # Works for local docker-compose (mongo service named "mongo").
    # Atlas users override via .env
    mongo_uri: str = Field(default="mongodb://mongo:27017", alias="MONGO_URI", repr=False)
    mongo_db: str = Field(default="ai_workspace", alias="MONGO_DB")

    redis_url: str = Field(default="redis://redis:6379/0", alias="REDIS_URL", repr=False)

    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY", repr=False)
    openai_model: str = Field(default="gpt-4.1-mini", alias="OPENAI_MODEL")
    openai_timeout_sec: int = Field(default=60, alias="OPENAI_TIMEOUT_SEC", ge=1, le=300)

    openai_embed_model: str = Field(default="text-embedding-3-small", alias="OPENAI_EMBED_MODEL")
    rag_top_k: int = Field(default=5, alias="RAG_TOP_K", ge=1, le=50)
    rag_chunk_size: int = Field(default=1200, alias="RAG_CHUNK_SIZE", ge=1, le=20_000)
    rag_chunk_overlap: int = Field(default=200, alias="RAG_CHUNK_OVERLAP", ge=0)

    pdf_max_upload_bytes: int = Field(
        default=25 * 1024 * 1024, alias="PDF_MAX_UPLOAD_BYTES", ge=1, le=100 * 1024 * 1024
    )
    pdf_max_pages: int = Field(default=200, alias="PDF_MAX_PAGES", ge=1, le=1000)
    pdf_max_text_chars: int = Field(
        default=2_000_000, alias="PDF_MAX_TEXT_CHARS", ge=1, le=10_000_000
    )
    pdf_max_chunks: int = Field(default=800, alias="PDF_MAX_CHUNKS", ge=1, le=2000)
    ws_max_message_bytes: int = Field(
        default=40 * 1024 * 1024, alias="WS_MAX_MESSAGE_BYTES", ge=1024, le=140 * 1024 * 1024
    )

    storage_dir: str = Field(default="/app/storage", alias="STORAGE_DIR", min_length=1)

    free_chat_per_day: int = Field(default=50, alias="FREE_CHAT_PER_DAY")
    free_pdf_pages_per_day: int = Field(default=50, alias="FREE_PDF_PAGES_PER_DAY")
    free_image_per_day: int = Field(default=5, alias="FREE_IMAGE_PER_DAY")

    pro_chat_per_day: int = Field(default=500, alias="PRO_CHAT_PER_DAY")
    pro_pdf_pages_per_day: int = Field(default=1000, alias="PRO_PDF_PAGES_PER_DAY")
    pro_image_per_day: int = Field(default=100, alias="PRO_IMAGE_PER_DAY")

    openai_image_model: str = Field(default="gpt-image-1", alias="OPENAI_IMAGE_MODEL")
    openai_image_size: str = Field(default="1024x1024", alias="OPENAI_IMAGE_SIZE")
    public_base_url: str = Field(default="http://localhost:8000", alias="PUBLIC_BASE_URL")

    mcp_base_url: str = Field(default="http://mcp:9000", alias="MCP_BASE_URL")
    agent_max_hops: int = Field(default=3, alias="AGENT_MAX_HOPS", ge=1, le=20)

    stripe_secret_key: str = Field(default="", alias="STRIPE_SECRET_KEY", repr=False)
    stripe_webhook_secret: str = Field(default="", alias="STRIPE_WEBHOOK_SECRET", repr=False)
    stripe_price_pro_monthly: str = Field(default="", alias="STRIPE_PRICE_PRO_MONTHLY")
    stripe_success_url: str = Field(
        default="http://localhost:3000/billing/success", alias="STRIPE_SUCCESS_URL"
    )
    stripe_cancel_url: str = Field(
        default="http://localhost:3000/billing/cancel", alias="STRIPE_CANCEL_URL"
    )
    stripe_portal_return_url: str = Field(
        default="http://localhost:3000/settings/billing", alias="STRIPE_PORTAL_RETURN_URL"
    )

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            key = value.get_secret_value()
            if len(key.encode("utf-8")) < 32 or len(set(key)) < 8:
                raise ValueError("JWT_SECRET must be a randomly generated key of at least 32 bytes")
        return value

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if self.rag_chunk_overlap >= self.rag_chunk_size:
            raise ValueError("RAG_CHUNK_OVERLAP must be less than RAG_CHUNK_SIZE")
        if "*" in self.cors_origin_list():
            raise ValueError("CORS_ORIGINS must list explicit origins for credentialed requests")
        return self

    def signing_key(self) -> str:
        if self.jwt_secret is None:
            raise RuntimeError("JWT_SECRET must be set before starting the API")
        return self.jwt_secret.get_secret_value()

    def cors_origin_list(self) -> list[str]:
        return [x.strip() for x in self.cors_origins.split(",") if x.strip()]


settings = Settings()
