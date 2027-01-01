from decimal import Decimal
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    langgraph_strict_msgpack: bool = True

    database_url: str = "postgresql://app:app_password@localhost:5439/invoice_agent"
    direct_database_url: str = "postgresql://app:app_password@localhost:5439/invoice_agent"

    llm_provider: Literal["gemini", "mock"] = "mock"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_embedding_model: str = "text-embedding-004"

    auto_approve_max_amount: Decimal = Decimal("50000.00")
    tax_rounding_tolerance_inr: Decimal = Decimal("1.00")
    price_variance_tolerance_pct: Decimal = Decimal("2.00")


settings = Settings()