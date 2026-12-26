"""Auth Service FastAPI application."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from fastapi import FastAPI, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.common import AppError, create_service_app, get_request_id, success_response
from app.config import Settings, load_settings
from app.db import (
    RefreshToken,
    User,
    check_db_health,
    create_db_engine,
    init_db,
    make_session_factory,
)
from app.security import (
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    verify_password,
)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class RegisterRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=512)


def _normalize_email(email: str) -> str:
    cleaned = email.strip().lower()
    if not EMAIL_RE.match(cleaned):
        raise AppError("INVALID_EMAIL", "Please provide a valid email address.", status_code=422)
    return cleaned


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _issue_session(
    db: Any,
    user: User,
    settings: Settings,
) -> dict[str, Any]:
    access_token, expires_in = create_access_token(
        user_id=user.id,
        email=user.email,
        role=user.role,
        secret=settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
        expire_minutes=settings.access_token_expire_minutes,
    )
    raw_refresh = generate_refresh_token()
    expires_at = datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days)
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_refresh_token(raw_refresh),
            expires_at=expires_at,
        )
    )
    return {
        "user_id": user.id,
        "token": access_token,
        "refresh_token": raw_refresh,
        "role": user.role,
        "expires_in": expires_in,
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    engine = create_db_engine(cfg.database_url)
    session_factory = make_session_factory(engine)

    app = create_service_app(
        service_name=cfg.service_name,
        version=cfg.version,
        log_level=cfg.log_level,
        readiness_checks={"database": lambda: check_db_health(engine)},
    )
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if not cfg.jwt_secret or not cfg.jwt_secret.strip():
            raise RuntimeError("JWT_SECRET must be set and non-empty.")
        if not cfg.internal_service_token or not cfg.internal_service_token.strip():
            raise RuntimeError("INTERNAL_SERVICE_TOKEN must be set and non-empty.")
        init_db(engine)
        yield
        engine.dispose()

    app.router.lifespan_context = lifespan

    @app.post("/auth/register", tags=["auth"])
    def register(payload: RegisterRequest, request: Request):
        email = _normalize_email(payload.email)
        name = payload.name.strip()
        if not name:
            raise AppError("INVALID_NAME", "Name cannot be blank.", status_code=422)

        with session_factory() as db:
            existing = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if existing is not None:
                raise AppError("EMAIL_EXISTS", "Email is already registered.", status_code=409)

            user = User(
                name=name,
                email=email,
                password_hash=hash_password(payload.password, rounds=cfg.bcrypt_rounds),
                role="user",
            )
            db.add(user)
            try:
                db.flush()
                data = _issue_session(db, user, cfg)
                db.commit()
            except IntegrityError:
                db.rollback()
                raise AppError(
                    "EMAIL_EXISTS", "Email is already registered.", status_code=409
                ) from None

        return success_response(cfg.service_name, data, get_request_id(request), status_code=201)

    @app.post("/auth/login", tags=["auth"])
    def login(payload: LoginRequest, request: Request):
        email = _normalize_email(payload.email)
        with session_factory() as db:
            user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if user is None or not verify_password(payload.password, user.password_hash):
                raise AppError(
                    "INVALID_CREDENTIALS", "Invalid email or password.", status_code=401
                )
            data = _issue_session(db, user, cfg)
            db.commit()
        return success_response(cfg.service_name, data, get_request_id(request), status_code=200)

    @app.post("/auth/refresh", tags=["auth"])
    def refresh(payload: RefreshRequest, request: Request):
        token_hash = hash_refresh_token(payload.refresh_token)
        now = datetime.now(UTC)

        with session_factory() as db:
            stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash)
            if engine.dialect.name != "sqlite":
                stmt = stmt.with_for_update()
            row = db.execute(stmt).scalar_one_or_none()
            if row is None:
                raise AppError(
                    "INVALID_REFRESH_TOKEN", "Refresh token is invalid or revoked.", status_code=401
                )
            if _as_utc(row.expires_at) <= now:
                db.delete(row)
                db.commit()
                raise AppError(
                    "REFRESH_TOKEN_EXPIRED", "Refresh token has expired.", status_code=401
                )

            user = db.execute(select(User).where(User.id == row.user_id)).scalar_one_or_none()
            if user is None:
                db.delete(row)
                db.commit()
                raise AppError("INVALID_REFRESH_TOKEN", "User no longer exists.", status_code=401)

            # Rotate refresh token atomically
            db.delete(row)
            db.flush()
            data = _issue_session(db, user, cfg)
            db.commit()

        return success_response(cfg.service_name, data, get_request_id(request), status_code=200)

    @app.get("/auth/verify", tags=["auth"])
    def verify(
        request: Request,
        authorization: str | None = Header(default=None),
    ):
        if not authorization or not authorization.lower().startswith("bearer "):
            raise AppError(
                "MISSING_TOKEN", "Authorization Bearer token is required.", status_code=401
            )
        token = authorization[7:].strip()
        if not token:
            raise AppError(
                "MISSING_TOKEN", "Authorization Bearer token is required.", status_code=401
            )
        try:
            claims = decode_access_token(
                token,
                secret=cfg.jwt_secret,
                algorithm=cfg.jwt_algorithm,
            )
        except jwt.ExpiredSignatureError:
            raise AppError("TOKEN_EXPIRED", "Access token has expired.", status_code=401) from None
        except jwt.PyJWTError:
            raise AppError("INVALID_TOKEN", "Access token is invalid.", status_code=401) from None

        data = {
            "valid": True,
            "user_id": int(claims["sub"]),
            "email": claims["email"],
            "role": claims["role"],
        }
        return success_response(cfg.service_name, data, get_request_id(request), status_code=200)

    return app


app = create_app()
