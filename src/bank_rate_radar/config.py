from functools import lru_cache

from pydantic import PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CATEGORIES = ("RESIDENTIAL_MORTGAGES", "TRANS_AND_SAVINGS_ACCOUNTS", "TERM_DEPOSITS")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RADAR_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://radar:radar@localhost:5432/radar"
    register_url: str = "https://api.cdr.gov.au/cdr-register/v1/banking/data-holders/brands/summary"
    user_agent: str = "bank-rate-radar/0.1"
    request_timeout: float = 20.0
    # Product-detail requests in flight per bank. Public CDR endpoints are rate
    # limited, so stay polite.
    concurrency_per_brand: int = 4
    # Banks read at once. Limit simultaneous connections across the register.
    brand_concurrency: PositiveInt = 12
    retry_backoff_seconds: float = 1.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
