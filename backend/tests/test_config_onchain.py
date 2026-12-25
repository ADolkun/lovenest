from pathlib import Path

import pytest

from app.core.config import Settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Compose passes the variable through unset as an empty string, which is not JSON.
        pytest.param("", {}, id="blank"),
        pytest.param('{"solana":"https://node.example"}', {"solana": "https://node.example"}, id="json"),
    ],
)
def test_onchain_rpc_urls_load_from_the_env_file(tmp_path: Path, raw: str, expected: dict[str, str]) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"SECRET_KEY=x\nONCHAIN_RPC_URLS={raw}\n")

    settings = Settings(_env_file=str(env_file), _secrets_dir=str(tmp_path))

    assert settings.onchain_rpc_urls == expected
