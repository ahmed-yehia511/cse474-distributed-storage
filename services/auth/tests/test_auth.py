"""Unit and API tests for Auth Service (T2)."""

from __future__ import annotations

import hashlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

SERVICE_DIR = Path(__file__).resolve().parent.parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

# Ensure service-local `app` package wins even when pytest runs across multiple services.
for mod_name in list(sys.modules):
    if mod_name == "app" or mod_name.startswith("app."):
        del sys.modules[mod_name]

from app.config import Settings  # noqa: E402
from app.db import RefreshToken, User  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture()
def auth_client(tmp_path: Path):
    db_file = tmp_path / "auth_test.db"
    settings = Settings(
        database_url=f"sqlite:///{db_file}",
        jwt_secret="test-secret-key-at-least-32-bytes-long",
        internal_service_token="test-service-token",
        jwt_algorithm="HS256",
        access_token_expire_minutes=30,
        refresh_token_expire_days=7,
        bcrypt_rounds=4,  # Fast bcrypt rounds for unit tests only
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, app, settings


def test_register_hashes_password_and_refresh_token(auth_client):
    client, app, _ = auth_client
    resp = client.post(
        "/auth/register",
        json={"name": "Ali", "email": "A@Mail.com", "password": "StrongPassword123"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["success"] is True
    assert body["meta"]["service"] == "auth"
    data = body["data"]
    assert data["user_id"] == 1
    assert data["role"] == "user"
    assert isinstance(data["token"], str) and len(data["token"]) > 20
    assert isinstance(data["refresh_token"], str) and len(data["refresh_token"]) > 20

    with app.state.session_factory() as db:
        user = db.execute(select(User).where(User.id == 1)).scalar_one()
        assert user.email == "a@mail.com"
        assert user.password_hash != "StrongPassword123"
        assert user.password_hash.startswith("$2")

        rt = db.execute(select(RefreshToken).where(RefreshToken.user_id == 1)).scalar_one()
        expected_hash = hashlib.sha256(data["refresh_token"].encode("utf-8")).hexdigest()
        assert rt.token_hash == expected_hash
        assert rt.token_hash != data["refresh_token"]


def test_duplicate_register_returns_409(auth_client):
    client, _, _ = auth_client
    payload = {"name": "Ali", "email": "ali@mail.com", "password": "StrongPassword123"}
    assert client.post("/auth/register", json=payload).status_code == 201
    dup = client.post("/auth/register", json=payload)
    assert dup.status_code == 409
    assert dup.json()["success"] is False
    assert dup.json()["error"]["code"] == "EMAIL_EXISTS"


def test_login_success_and_wrong_password(auth_client):
    client, _, _ = auth_client
    client.post(
        "/auth/register",
        json={"name": "Sara", "email": "sara@mail.com", "password": "CorrectPassword1"},
    )
    bad = client.post(
        "/auth/login",
        json={"email": "sara@mail.com", "password": "WrongPassword9"},
    )
    assert bad.status_code == 401
    assert bad.json()["success"] is False
    assert bad.json()["error"]["code"] == "INVALID_CREDENTIALS"

    unknown = client.post(
        "/auth/login",
        json={"email": "nobody@mail.com", "password": "CorrectPassword1"},
    )
    assert unknown.status_code == 401
    assert unknown.json()["error"]["code"] == "INVALID_CREDENTIALS"

    ok = client.post(
        "/auth/login",
        json={"email": "sara@mail.com", "password": "CorrectPassword1"},
    )
    assert ok.status_code == 200
    assert ok.json()["success"] is True
    assert ok.json()["data"]["token"]


def test_refresh_rotates_token_and_rejects_expired_or_reused(auth_client):
    client, app, _ = auth_client
    reg = client.post(
        "/auth/register",
        json={"name": "Mona", "email": "mona@mail.com", "password": "StrongPassword123"},
    ).json()["data"]
    old_refresh = reg["refresh_token"]

    refreshed = client.post("/auth/refresh", json={"refresh_token": old_refresh})
    assert refreshed.status_code == 200
    new_refresh = refreshed.json()["data"]["refresh_token"]
    assert new_refresh != old_refresh

    reused = client.post("/auth/refresh", json={"refresh_token": old_refresh})
    assert reused.status_code == 401
    assert reused.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"

    # Force expiry of the new refresh token
    new_hash = hashlib.sha256(new_refresh.encode("utf-8")).hexdigest()
    with app.state.session_factory() as db:
        rt = db.execute(
            select(RefreshToken).where(RefreshToken.token_hash == new_hash)
        ).scalar_one()
        rt.expires_at = datetime.now(UTC) - timedelta(seconds=10)
        db.commit()

    expired = client.post("/auth/refresh", json={"refresh_token": new_refresh})
    assert expired.status_code == 401
    assert expired.json()["error"]["code"] == "REFRESH_TOKEN_EXPIRED"


def test_verify_valid_invalid_and_expired_jwt(auth_client):
    client, _, settings = auth_client
    reg = client.post(
        "/auth/register",
        json={"name": "Omar", "email": "omar@mail.com", "password": "StrongPassword123"},
    ).json()["data"]

    ok = client.get("/auth/verify", headers={"Authorization": f"Bearer {reg['token']}"})
    assert ok.status_code == 200
    assert ok.json()["data"]["valid"] is True
    assert ok.json()["data"]["user_id"] == reg["user_id"]
    assert ok.json()["data"]["email"] == "omar@mail.com"

    missing = client.get("/auth/verify")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "MISSING_TOKEN"

    tampered = client.get("/auth/verify", headers={"Authorization": "Bearer not.a.valid.jwt"})
    assert tampered.status_code == 401
    assert tampered.json()["error"]["code"] == "INVALID_TOKEN"

    expired_token = jwt.encode(
        {
            "sub": str(reg["user_id"]),
            "email": "omar@mail.com",
            "role": "user",
            "type": "access",
            "iat": int((datetime.now(UTC) - timedelta(hours=2)).timestamp()),
            "exp": int((datetime.now(UTC) - timedelta(hours=1)).timestamp()),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    expired = client.get("/auth/verify", headers={"Authorization": f"Bearer {expired_token}"})
    assert expired.status_code == 401
    assert expired.json()["error"]["code"] == "TOKEN_EXPIRED"


def test_ready_checks_database(auth_client):
    client, _, _ = auth_client
    resp = client.get("/ready")
    assert resp.status_code == 200
    assert resp.json()["data"]["checks"]["database"]["ok"] is True


def test_startup_fails_with_empty_secrets(tmp_path: Path):
    db_file = tmp_path / "auth_bad.db"
    app_no_jwt = create_app(
        Settings(
            database_url=f"sqlite:///{db_file}",
            jwt_secret="",
            internal_service_token="test-service-token",
        )
    )
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        with TestClient(app_no_jwt):
            pass

    app_no_svc = create_app(
        Settings(
            database_url=f"sqlite:///{db_file}",
            jwt_secret="valid-jwt-secret-key-32-bytes-long",
            internal_service_token="   ",
        )
    )
    with pytest.raises(RuntimeError, match="INTERNAL_SERVICE_TOKEN"):
        with TestClient(app_no_svc):
            pass
