import uuid
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.models.workspace import Workspace
from app.providers.base import HoldingData
from app.services.asset_transaction_service import _type_from_quote
from app.services.cash_equivalent import CASH_EQUIVALENT_TYPE, is_cash_equivalent_ticker
from app.services.connection_service import _upsert_asset_from_holding


def test_known_money_market_and_stablecoin_tickers_are_cash_equivalents() -> None:
    assert is_cash_equivalent_ticker("SPAXX")
    assert is_cash_equivalent_ticker("VMFXX")
    assert is_cash_equivalent_ticker("USDC")


def test_ticker_match_ignores_case_and_surrounding_space() -> None:
    assert is_cash_equivalent_ticker("  spaxx ")


def test_ordinary_and_missing_tickers_are_not_cash_equivalents() -> None:
    assert not is_cash_equivalent_ticker("VOO")
    assert not is_cash_equivalent_ticker("BTC")
    assert not is_cash_equivalent_ticker(None)
    assert not is_cash_equivalent_ticker("")


def test_spcxx_is_a_money_market_fund_and_spcx_is_spacex() -> None:
    # One letter apart and both held at Fidelity: SPCXX is a money-market share
    # class, SPCX is pre-IPO SpaceX stock. Treating the second as cash would
    # drop a real position out of allocation entirely.
    assert is_cash_equivalent_ticker("SPCXX")
    assert not is_cash_equivalent_ticker("SPCX")


def test_type_from_quote_prefers_the_ticker_over_the_quote_type() -> None:
    # yfinance reports SPAXX as a mutual fund; it is still Liquid Cash.
    assert _type_from_quote("MUTUALFUND", "SPAXX") == CASH_EQUIVALENT_TYPE


def test_type_from_quote_maps_money_market_quotes() -> None:
    assert _type_from_quote("MONEYMARKET", "XYZXX") == CASH_EQUIVALENT_TYPE


def test_type_from_quote_leaves_ordinary_holdings_alone() -> None:
    assert _type_from_quote("EQUITY", "AAPL") == "stock"
    assert _type_from_quote("ETF", "VOO") == "etf"
    assert _type_from_quote(None, "VOO") == "investment"


def _holding(ticker: str) -> HoldingData:
    return HoldingData(
        external_id=f"h-{ticker}",
        name=ticker,
        currency="USD",
        current_value=Decimal("100"),
        quantity=Decimal("1"),
        ticker=ticker,
    )


@pytest.mark.asyncio
async def test_sync_classifies_a_known_cash_equivalent_on_create(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    asset = await _upsert_asset_from_holding(
        session, None, _holding("SPAXX"), test_user.id, uuid.uuid4(), "simplefin", test_workspace.id
    )

    assert asset.type == CASH_EQUIVALENT_TYPE


@pytest.mark.asyncio
async def test_sync_leaves_an_ordinary_holding_as_an_investment(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    asset = await _upsert_asset_from_holding(
        session, None, _holding("VOO"), test_user.id, uuid.uuid4(), "simplefin", test_workspace.id
    )

    assert asset.type == "investment"


@pytest.mark.asyncio
async def test_a_later_sync_never_overwrites_the_users_classification(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    asset = await _upsert_asset_from_holding(
        session, None, _holding("VOO"), test_user.id, uuid.uuid4(), "simplefin", test_workspace.id
    )
    asset.type = CASH_EQUIVALENT_TYPE

    resynced = await _upsert_asset_from_holding(
        session, asset, _holding("VOO"), test_user.id, uuid.uuid4(), "simplefin", test_workspace.id
    )

    assert resynced.type == CASH_EQUIVALENT_TYPE


@pytest.mark.asyncio
async def test_sync_types_a_crypto_exchange_holding_as_crypto(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    """A crypto exchange reports nothing but crypto, and asset class is what
    decides whether the Wash Sale rule reaches a holding at all (Lovenest ADR 0004).
    """
    asset = await _upsert_asset_from_holding(
        session, None, _holding("BTC"), test_user.id, uuid.uuid4(), "coinbase", test_workspace.id
    )

    assert asset.type == "crypto"


@pytest.mark.asyncio
async def test_a_stablecoin_on_a_crypto_exchange_is_still_cash(
    session: AsyncSession, test_user: User, test_workspace: Workspace
) -> None:
    asset = await _upsert_asset_from_holding(
        session, None, _holding("USDC"), test_user.id, uuid.uuid4(), "coinbase", test_workspace.id
    )

    assert asset.type == CASH_EQUIVALENT_TYPE
