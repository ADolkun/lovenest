"""Sessions issued before the password stamp end once; OIDC accounts get back in.

Everyone signs in again after the update. An account that only ever used OIDC
has no password to fall back on, so the provider sign-in has to work for it
whatever its stamp says.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi_users.jwt import generate_jwt
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import oidc_auth
from app.core.config import get_settings
from app.models.user import User
from tests.test_oidc_auth import FakeRedis
from tests.test_oidc_auth import oidc_settings as oidc_settings

_ISSUER = "https://id.example.com"
_SUBJECT = "linked-sub"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    redis = FakeRedis()

    async def get_redis() -> FakeRedis:
        return redis

    async def discover() -> dict[str, str]:
        return {"issuer": _ISSUER}

    async def exchange(*_args: object, **_kwargs: object) -> dict[str, str]:
        return {"id_token": "id-token", "access_token": "provider-token"}

    async def decode(*_args: object, **_kwargs: object) -> dict[str, str]:
        return {"sub": _SUBJECT}

    async def userinfo(*_args: object) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(oidc_auth, "get_redis", get_redis)
    monkeypatch.setattr(oidc_auth, "_discover", discover)
    monkeypatch.setattr(oidc_auth, "_exchange_code", exchange)
    monkeypatch.setattr(oidc_auth, "_decode_id_token", decode)
    monkeypatch.setattr(oidc_auth, "_fetch_userinfo", userinfo)
    return redis


async def _sign_in_with_provider(client: AsyncClient, redis: FakeRedis) -> str:
    await redis.set("oidc_state:again", json.dumps({"nonce": "nonce"}))
    response = await client.get("/api/auth/oidc/callback?code=abc&state=again", follow_redirects=False)
    assert response.status_code == 307, response.text
    return parse_qs(urlparse(response.headers["location"]).fragment)["access_token"][0]


async def _whoami(client: AsyncClient, token: str) -> int:
    return (await client.get("/api/users/me", headers={"Authorization": f"Bearer {token}"})).status_code


@pytest.mark.usefixtures("oidc_settings")
@pytest.mark.parametrize("password_set_at", [None, datetime(2026, 1, 1, tzinfo=UTC)], ids=["never-set", "stamped"])
@pytest.mark.parametrize("local_auth_enabled", [True, False], ids=["local-auth-on", "oidc-only-instance"])
async def test_an_account_without_a_usable_password_signs_in_again(
    client: AsyncClient,
    session: AsyncSession,
    test_user: User,
    provider: FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
    *,
    password_set_at: datetime | None,
    local_auth_enabled: bool,
) -> None:
    monkeypatch.setattr(get_settings(), "local_auth_enabled", local_auth_enabled)
    test_user.oidc_issuer = _ISSUER
    test_user.oidc_subject = _SUBJECT
    test_user.password_set_at = password_set_at
    session.add(test_user)
    await session.commit()
    before_the_update = generate_jwt(
        {"sub": str(test_user.id), "aud": ["fastapi-users:auth"]},
        get_settings().secret_key.get_secret_value(),
        int(timedelta(hours=1).total_seconds()),
    )

    assert await _whoami(client, before_the_update) == 401
    assert await _whoami(client, await _sign_in_with_provider(client, provider)) == 200
