import pytest
from httpx import AsyncClient

from app.core.config import get_settings


@pytest.mark.parametrize("enabled", [True, False])
async def test_info_reports_whether_wallet_tracing_is_on(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, *, enabled: bool
) -> None:
    monkeypatch.setattr(get_settings(), "onchain_enabled", enabled)

    response = await client.get("/api/info")

    assert response.json()["features"]["onchain"] is enabled
