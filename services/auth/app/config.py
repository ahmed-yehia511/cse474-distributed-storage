"""Configuration for Auth Service."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    service_name: str = "auth"
    version: str = "0.2.0"
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./auth.db")
    jwt_secret: str = os.getenv("JWT_SECRET", "dev-only-change-me-in-production-32bytes!")
    jwt_algorithm: str = os.getenv("JWT_ALGORITHM", "HS256")
    access_token_expire_minutes: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
    refresh_token_expire_days: int = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))
    internal_service_token: str = os.getenv("INTERNAL_SERVICE_TOKEN", "")
    bcrypt_rounds: int = int(os.getenv("BCRYPT_ROUNDS", "12"))


def load_settings() -> Settings:
    return Settings(
        service_name="auth",
        version="0.2.0",
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        database_url=os.getenv("DATABASE_URL", "sqlite:///./auth.db"),
        jwt_secret=os.getenv("JWT_SECRET", "dev-only-change-me-in-production-32bytes!"),
        jwt_algorithm=os.getenv("JWT_ALGORITHM", "HS256"),
        access_token_expire_minutes=int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30")),
        refresh_token_expire_days=int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7")),
        internal_service_token=os.getenv("INTERNAL_SERVICE_TOKEN", ""),
        bcrypt_rounds=int(os.getenv("BCRYPT_ROUNDS", "12")),
    )
