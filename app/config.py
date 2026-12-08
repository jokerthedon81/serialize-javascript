from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://joker:joker@localhost:5432/joker"
    redis_url: str = "redis://localhost:6379/0"
    github_webhook_secret: str = ""
    webhook_max_age_seconds: int = 300
    approval_token: str = ""
    max_webhook_bytes: int = 1_048_576

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
