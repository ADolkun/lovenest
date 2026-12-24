"""Native history coverage: synthetic pages only, no network or account data."""

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from app.providers import onchain
from app.providers.onchain_transport import JsonValue
from tests.test_providers_onchain import (
    BASE,
    BTC,
    BTC_A,
    BTC_B,
    COIN,
    EVM,
    JAN23,
    SOL,
    A,
    B,
    _blockscout_item,
    _btc_tx,
    _settings,
    _sig,
    _tx,
)

pytestmark = pytest.mark.asyncio
DAY = 86400
AT = datetime.fromtimestamp(JAN23, UTC)


async def _solana(
    pages: Sequence[JsonValue], txs: Mapping[str, dict[str, Any]] | None = None, **window: Any
) -> tuple[onchain.Transfers, list[tuple[str, list[Any], dict[str, Any]]]]:
    calls = []
    remaining = iter(pages)

    async def rpc(chain: onchain.Chain, method: str, params: list[Any], **kwargs: Any) -> JsonValue:
        calls.append((method, params, kwargs))
        if method == "getSignaturesForAddress":
            return next(remaining)
        assert method == "getTransaction"
        return (txs or {}).get(params[0])

    with patch.object(onchain, "_json_rpc", rpc), patch.object(onchain, "SOLANA_SIGNATURE_PAGE", 3):
        result = await onchain.transfers(SOL, A, limit=window.pop("limit", 25), **window)
    return result, calls


def _payloads(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row["signature"]: _tx(row["blockTime"], {A: -COIN, B: COIN}) for row in rows}


async def test_ceiling_only_reaches_the_second_page_before_examining_payloads() -> None:
    newer = [_sig(f"new-{i}", JAN23 + (6 - 2 * i) * DAY) for i in range(3)]
    wanted = [_sig("wanted", JAN23)]
    result, calls = await _solana([newer, wanted], _payloads(wanted), until=AT)
    assert result.coverage is not None
    coverage = result.coverage
    assert result.complete
    assert [t.reference for t in result.items] == ["wanted"]
    assert calls[1][1][1]["before"] == "new-2"
    assert coverage.pages_read == 2
    assert coverage.signatures_read == coverage.rows_read == 4
    assert coverage.payloads_requested == coverage.payloads_read == 1
    assert coverage.since_reached is None
    assert coverage.until_reached is True
    assert coverage.provider_exhausted is True
    assert coverage.next_cursor is None
    assert coverage.observed_newest == AT + timedelta(days=6)
    assert coverage.examined_oldest == coverage.examined_newest == AT
    assert asdict(coverage)["omitted_transfers"] is None


async def test_inclusive_floor_and_ceiling_keep_equal_timestamps_across_pages() -> None:
    first = [_sig("new", JAN23 + 4 * DAY), _sig("newer", JAN23 + 2 * DAY), _sig("tie-a", JAN23)]
    second = [_sig("tie-b", JAN23), _sig("old", JAN23 - 2 * DAY)]
    result, calls = await _solana([first, second], _payloads(first + second), since=AT, until=AT)
    assert result.complete
    assert {t.reference for t in result.items} == {"tie-a", "tie-b"}
    assert sum(method == "getSignaturesForAddress" for method, _, _ in calls) == 2


async def test_crossing_floor_is_complete_without_claiming_provider_exhaustion() -> None:
    rows = [_sig("new", JAN23 + 4 * DAY), _sig("at", JAN23), _sig("old", JAN23 - 2 * DAY)]
    result, calls = await _solana([rows], _payloads(rows), since=AT)
    assert result.coverage is not None
    assert result.complete
    assert len(result.items) == 2
    assert result.coverage.since_reached is True
    assert result.coverage.provider_exhausted is False
    assert result.coverage.next_cursor == "old"
    assert len(calls) == 3


async def test_dense_solana_page_before_floor_keeps_the_inclusive_payment() -> None:
    first = [_sig("new", JAN23 + 4 * DAY), _sig("newer", JAN23 + 2 * DAY), _sig("payment", JAN23)]
    older = [_sig(f"old-{i}", JAN23 - i - 1) for i in range(3)]
    result, calls = await _solana([first, older], _payloads(first), since=AT, until=AT)
    assert result.coverage is not None
    assert result.complete
    assert result.saturated is None
    assert [t.reference for t in result.items] == ["payment"]
    assert result.coverage.pages_read == 2
    assert result.coverage.since_reached is True
    assert result.coverage.provider_exhausted is False
    assert result.coverage.next_cursor == "old-2"
    assert [params[0] for method, params, _ in calls if method == "getTransaction"] == ["payment"]


@pytest.mark.parametrize("newest", [0, 1])
async def test_dense_solana_page_touching_floor_keeps_activity_stop(newest: int) -> None:
    first = [_sig(f"new-{i}", JAN23 + (6 - 2 * i) * DAY) for i in range(3)]
    dense = [_sig(f"dense-{i}", JAN23 + newest - i) for i in range(3)]
    result, calls = await _solana([first, dense], since=AT)
    assert result.coverage is not None
    assert not result.complete
    assert result.saturated == onchain.SATURATED_POOLED
    assert result.coverage.stop_reasons == ["high_activity"]
    assert all(method == "getSignaturesForAddress" for method, _, _ in calls)


async def test_open_window_requires_exhaustion_after_a_full_page() -> None:
    rows = [_sig(f"s{i}", JAN23 - i * 2 * DAY) for i in range(3)]
    result, calls = await _solana([rows, []], _payloads(rows))
    assert result.coverage is not None
    assert result.complete
    assert result.coverage.pages_read == 2
    assert result.coverage.provider_exhausted is True
    assert calls[1][1][1]["before"] == "s2"


async def test_four_page_limit_keeps_cursor_and_unreached_ceiling() -> None:
    pages = [[_sig(f"s{p}-{i}", JAN23 + (30 - p * 6 - i * 2) * DAY) for i in range(3)] for p in range(4)]
    result, calls = await _solana(pages, until=AT)
    assert result.coverage is not None
    assert len(calls) == 4
    assert result.items == []
    assert not result.complete
    assert result.coverage.next_cursor == "s3-2"
    assert result.coverage.until_reached is False
    assert result.coverage.provider_exhausted is False
    assert set(result.coverage.stop_reasons) == {"provider_page_limit", "window_not_reached"}


@pytest.mark.parametrize("page", [None, {}, "bad", 3, [None], [{"blockTime": JAN23}]])
async def test_malformed_signature_pages_cannot_prove_empty_history(page: JsonValue) -> None:
    result, _ = await _solana([page])
    assert result.coverage is not None
    assert result.items == []
    assert not result.complete
    assert set(result.coverage.stop_reasons) & {"invalid_page", "invalid_row"}


@pytest.mark.parametrize("stamp", [None, True, "unknown", float("inf"), 10**30])
async def test_unknown_signature_time_survives_short_page_exhaustion(stamp: object) -> None:
    result, _ = await _solana([[_sig("unknown", cast("int | None", stamp))]])
    assert result.coverage is not None
    assert not result.complete
    assert result.coverage.provider_exhausted is True
    assert result.coverage.missing_timestamps == 1
    assert result.coverage.payloads_requested == 0
    assert "missing_timestamp" in result.coverage.stop_reasons


async def test_full_page_with_unknown_timestamp_keeps_gap_despite_exhaustion() -> None:
    rows = [_sig("a", JAN23 + 4 * DAY), _sig("b", JAN23 + 2 * DAY), _sig("unknown", None)]
    result, _ = await _solana([rows, []], until=AT)
    assert result.coverage is not None
    assert result.coverage.provider_exhausted is True
    assert result.coverage.missing_timestamps == 1
    assert not result.complete


@pytest.mark.parametrize(
    "pages",
    [
        [[_sig("a", JAN23), _sig("b", JAN23 + DAY)]],
        [[_sig(f"s{i}", JAN23 - i * DAY) for i in range(4)]],
        [
            [_sig("a", JAN23 + 6 * DAY), _sig("b", JAN23 + 4 * DAY), _sig("c", JAN23 + 2 * DAY)],
            [_sig("d", JAN23 + 3 * DAY)],
        ],
    ],
)
async def test_reordered_or_oversized_signature_data_retains_invalid_gap(pages: list[list[dict[str, Any]]]) -> None:
    result, _ = await _solana(pages, until=AT)
    assert result.coverage is not None
    assert not result.complete
    assert set(result.coverage.stop_reasons) & {"invalid_row", "invalid_page"}


async def test_repeated_cursor_stops_and_does_not_duplicate_payload_requests() -> None:
    rows = [_sig(f"s{i}", JAN23 - i * 2 * DAY) for i in range(3)]
    result, calls = await _solana([rows, rows], _payloads(rows))
    assert result.coverage is not None
    assert not result.complete
    assert len(result.items) == 3
    assert "nonadvancing_cursor" in result.coverage.stop_reasons
    assert sum(method == "getTransaction" for method, _, _ in calls) == 3


async def test_payload_limit_reports_omitted_signatures_and_preserves_nearest_floor() -> None:
    rows = [_sig(f"s{i}", JAN23 - i * 2 * DAY) for i in range(3)]
    result, _ = await _solana([rows, []], _payloads(rows), limit=1, since=AT - timedelta(days=5))
    assert result.coverage is not None
    assert [t.reference for t in result.items] == ["s2"]
    assert result.coverage.omitted_signatures == 2
    assert result.coverage.payloads_requested == result.coverage.payloads_read == 1
    assert "payload_limit" in result.coverage.stop_reasons
    assert not result.complete


async def test_good_missing_and_unsupported_payloads_keep_distinct_counts() -> None:
    rows = [_sig(f"s{i}", JAN23 - i * 2 * DAY) for i in range(3)]
    txs = {"s0": _payloads(rows)["s0"], "s2": {"blockTime": JAN23 - 4 * DAY, "meta": ["bad"]}}
    result, _ = await _solana([rows, []], txs)
    assert result.coverage is not None
    assert [t.reference for t in result.items] == ["s0"]
    assert not result.complete
    assert result.unreadable == 2
    assert result.coverage.payloads_requested == 3
    assert result.coverage.payloads_read == 2
    assert result.coverage.missing_payloads == result.coverage.unsupported_payloads == 1
    assert set(result.coverage.stop_reasons) == {"missing_payload", "unsupported_payload"}
    assert result.coverage.examined_oldest == AT - timedelta(days=4)


async def test_epoch_zero_and_naive_dates_are_utc_and_inclusive() -> None:
    rows = [_sig("epoch", 0)]
    epoch = datetime(1970, 1, 1)  # noqa: DTZ001 -- a naive date is what is under test
    result, _ = await _solana([rows], _payloads(rows), since=epoch, until=epoch)
    assert result.coverage is not None
    assert result.complete
    assert result.items[0].occurred_at == epoch.replace(tzinfo=UTC)
    assert result.coverage.requested_since == result.coverage.requested_until == epoch.replace(tzinfo=UTC)


async def test_inverted_provider_window_rejects_before_rpc() -> None:
    rpc = AsyncMock()
    with patch.object(onchain, "_json_rpc", rpc), pytest.raises(ValueError, match="since"):
        await onchain.transfers(SOL, A, limit=25, since=AT, until=AT - timedelta(seconds=1))
    rpc.assert_not_called()


async def test_signature_payload_timestamp_disagreement_does_not_escape_window() -> None:
    result, _ = await _solana([[_sig("x", JAN23)]], {"x": _tx(JAN23 + DAY, {A: -COIN, B: COIN})}, until=AT)
    assert result.coverage is not None
    assert result.items == []
    assert not result.complete
    assert "invalid_row" in result.coverage.stop_reasons


async def test_later_signature_page_error_keeps_earlier_evidence_and_gap() -> None:
    rows = [_sig(f"s{i}", JAN23 - i * 2 * DAY) for i in range(3)]
    result, _ = await _solana([rows], _payloads(rows))  # exhausted mock iterator is a failed second read
    assert result.coverage is not None
    assert len(result.items) == 3
    assert not result.complete
    assert result.coverage.pages_read == 1
    assert "provider_unavailable" in result.coverage.stop_reasons


async def test_etherscan_permanent_error_is_not_empty_history() -> None:
    with (
        patch.object(
            onchain,
            "_get_json",
            AsyncMock(return_value={"status": "0", "message": "NOTOK", "result": "Invalid API Key"}),
        ),
        pytest.raises(RuntimeError, match="unexpected payload"),
    ):
        await onchain._etherscan_page(BASE, EVM, "txlist", "synthetic", None)


async def test_etherscan_one_unfinished_stream_keeps_aggregate_partial() -> None:
    rows = [
        {"hash": f"synthetic-{i}", "timeStamp": str(JAN23 - i * 2 * DAY), "value": "0", "from": EVM, "to": EVM}
        for i in range(3)
    ]
    with (
        _settings(etherscan_api_key="synthetic"),
        patch.object(onchain, "EVM_HISTORY_PAGE", 3),
        patch.object(
            onchain,
            "_get_json",
            AsyncMock(side_effect=[{"status": "1", "result": rows}, {"status": "1", "result": []}]),
        ),
    ):
        result = await onchain.transfers(BASE, EVM, limit=25)
    assert result.coverage is not None
    assert not result.complete
    assert result.coverage.provider_exhausted is False
    assert result.coverage.pages_read == 2
    assert result.coverage.rows_read == 3
    assert result.coverage.signatures_read is result.coverage.payloads_requested is None
    assert result.coverage.next_cursor is None
    assert "provider_page_limit" in result.coverage.stop_reasons


@pytest.mark.parametrize("payload", [{}, {"items": None}, {"items": "bad"}, {"items": [], "next_page_params": 1}])
async def test_blockscout_malformed_page_is_not_complete(payload: dict[str, Any]) -> None:
    with _settings(), patch.object(onchain, "_get_json", AsyncMock(return_value=payload)):
        result = await onchain.transfers(BASE, EVM, limit=25)
    assert result.coverage is not None
    assert not result.complete
    assert "invalid_page" in result.coverage.stop_reasons
    assert result.coverage.provider_exhausted is None


async def test_blockscout_missing_timestamp_is_not_confirmed_absence() -> None:
    payload: dict[str, Any] = {"items": [{"timestamp": None}], "next_page_params": None}
    with _settings(), patch.object(onchain, "_get_json", AsyncMock(return_value=payload)):
        result = await onchain.transfers(BASE, EVM, limit=25)
    assert result.coverage is not None
    assert result.coverage.provider_exhausted is True
    assert not result.complete
    assert result.coverage.missing_timestamps == 2


async def test_blockscout_decoded_transfer_limit_has_transfer_units() -> None:
    rows = [
        _blockscout_item(sender=EVM, recipient="synthetic-other", value="100", at=JAN23 - i * DAY) for i in range(2)
    ]
    with (
        _settings(),
        patch.object(
            onchain,
            "_get_json",
            AsyncMock(side_effect=[{"items": rows, "next_page_params": None}, {"items": [], "next_page_params": None}]),
        ),
    ):
        result = await onchain.transfers(BASE, EVM, limit=1)
    assert result.coverage is not None
    assert result.coverage.omitted_transfers == 1
    assert result.coverage.omitted_signatures is None
    assert not result.complete
    assert "transfer_limit" in result.coverage.stop_reasons


@pytest.mark.parametrize("offsets", [[[-2, 2, 0], [1]], [[2, 0], [1, -2]]])
@pytest.mark.parametrize("exhausted", [False, True])
async def test_blockscout_disorder_keeps_later_evidence_without_false_boundary(
    offsets: list[list[int]], exhausted: bool
) -> None:
    pages = [
        {
            "items": [
                _blockscout_item(
                    sender=EVM,
                    recipient="synthetic-other",
                    value="100",
                    at=JAN23 + days * DAY,
                    hash=f"page-{p}-row-{i}",
                )
                for i, days in enumerate(page)
            ],
            "next_page_params": None if p == 1 and exhausted else {"block_number": 2 - p},
        }
        for p, page in enumerate(offsets)
    ]
    get = AsyncMock(side_effect=[*pages, {"items": [], "next_page_params": None}])
    with _settings(), patch.object(onchain, "_get_json", get):
        result = await onchain.transfers(BASE, EVM, limit=25, since=AT, until=AT + timedelta(days=3))
    assert result.coverage is not None
    assert get.call_count == 3
    assert result.coverage.pages_read == 3
    assert [call.args[0].rsplit("/", 1)[-1] for call in get.call_args_list] == [
        "transactions",
        "transactions",
        "internal-transactions",
    ]
    assert {t.reference for t in result.items} == {
        f"page-{p}-row-{i}" for p, page in enumerate(offsets) for i, days in enumerate(page) if days >= 0
    }
    assert not result.complete
    assert "invalid_row" in result.coverage.stop_reasons
    assert result.coverage.provider_exhausted is exhausted
    assert result.coverage.since_reached is result.coverage.until_reached is exhausted
    assert result.coverage.observed_oldest == AT - timedelta(days=2)
    if not exhausted:
        assert {"provider_page_limit", "window_not_reached"} <= set(result.coverage.stop_reasons)


@pytest.mark.parametrize(
    ("second", "following", "complete"),
    [
        ([0, -2], None, True),
        ([0, -2], {"block_number": 1}, True),
        ([0], {"block_number": 1}, False),
    ],
)
async def test_blockscout_inclusive_ties_need_strict_crossing_or_exhaustion(
    second: list[int], following: dict[str, int] | None, complete: bool
) -> None:
    pages = [
        {
            "items": [
                _blockscout_item(
                    sender=EVM,
                    recipient="synthetic-other",
                    value="100",
                    at=JAN23 + days * DAY,
                    hash=f"page-{p}-row-{i}",
                )
                for i, days in enumerate(page)
            ],
            "next_page_params": {"block_number": 2} if p == 0 else following,
        }
        for p, page in enumerate([[2, 0], second])
    ]
    get = AsyncMock(side_effect=[*pages, {"items": [], "next_page_params": None}])
    with _settings(), patch.object(onchain, "_get_json", get):
        result = await onchain.transfers(BASE, EVM, limit=25, since=AT, until=AT)
    assert result.coverage is not None
    assert get.call_count == 3
    assert {t.reference for t in result.items} == {"page-0-row-1", "page-1-row-0"}
    assert result.complete is complete
    assert result.coverage.since_reached is complete
    assert result.coverage.provider_exhausted is (following is None)
    assert result.coverage.until_reached is True
    assert "invalid_row" not in result.coverage.stop_reasons


async def test_bitcoin_malformed_page_is_not_exhausted() -> None:
    with patch.object(onchain, "_esplora", AsyncMock(return_value=None)):
        result = await onchain.transfers(BTC, BTC_A, limit=25)
    assert result.coverage is not None
    assert not result.complete
    assert result.coverage.provider_exhausted is None
    assert result.coverage.stop_reasons == ["invalid_page"]


async def test_bitcoin_floor_crossing_is_not_provider_exhaustion() -> None:
    rows = [_btc_tx(f"s{i}", JAN23 - i * 2 * DAY, [(BTC_A, COIN)], [(BTC_B, COIN)]) for i in range(3)]
    with (
        patch.object(onchain, "BITCOIN_HISTORY_PAGE", 3),
        patch.object(onchain, "_esplora", AsyncMock(return_value=rows)),
    ):
        result = await onchain.transfers(BTC, BTC_A, limit=25, since=AT - timedelta(days=3))
    assert result.coverage is not None
    assert result.complete
    assert result.coverage.provider_exhausted is False
    assert result.coverage.since_reached is True
    assert result.coverage.pages_read == 1


async def test_bitcoin_pending_timestamp_stays_unknown_in_history() -> None:
    rows = [_btc_tx("pending", JAN23, [(BTC_A, COIN)], [(BTC_B, COIN)], confirmed=False)]
    with patch.object(onchain, "_esplora", AsyncMock(return_value=rows)):
        result = await onchain.transfers(BTC, BTC_A, limit=25)
    assert result.items == []
    assert not result.complete
    assert result.coverage is not None
    assert result.coverage.missing_timestamps == 1
    assert result.coverage.observed_oldest is result.coverage.examined_oldest is None


async def test_bitcoin_nonpooled_page_budget_is_not_lost() -> None:
    rows = [_btc_tx(f"s{i}", JAN23 - i * 2 * DAY, [(BTC_A, COIN)], [(BTC_B, COIN)]) for i in range(3)]
    with (
        patch.object(onchain, "BITCOIN_HISTORY_PAGE", 3),
        patch.object(onchain, "BITCOIN_HISTORY_MAX_PAGES", 1),
        patch.object(onchain, "_esplora", AsyncMock(return_value=rows)),
    ):
        result = await onchain.transfers(BTC, BTC_A, limit=25)
    assert len(result.items) == 3
    assert not result.complete
    assert result.saturated is None
    assert result.coverage is not None
    assert result.coverage.stop_reasons == ["provider_page_limit"]


@pytest.mark.parametrize("value", [None, "unknown", -1, True])
async def test_bitcoin_malformed_inline_values_are_unknown_not_zero(value: object) -> None:
    row = _btc_tx("bad-value", JAN23, [(BTC_A, COIN)], [(BTC_B, value)])
    with patch.object(onchain, "_esplora", AsyncMock(return_value=[row])):
        result = await onchain.transfers(BTC, BTC_A, limit=25)
    assert not result.complete
    assert result.items == []
    assert result.coverage is not None
    assert result.coverage.unsupported_payloads == 1


async def test_bitcoin_repeated_page_does_not_duplicate_transfers() -> None:
    rows = [_btc_tx(f"s{i}", JAN23 - i * 2 * DAY, [(BTC_A, COIN)], [(BTC_B, COIN)]) for i in range(3)]
    with (
        patch.object(onchain, "BITCOIN_HISTORY_PAGE", 3),
        patch.object(onchain, "_esplora", AsyncMock(return_value=rows)),
    ):
        result = await onchain.transfers(BTC, BTC_A, limit=25)
    assert not result.complete
    assert len(result.items) == 3
    assert result.coverage is not None
    assert result.coverage.pages_read == 2
    assert "nonadvancing_cursor" in result.coverage.stop_reasons


@pytest.mark.parametrize("error", [False, True, 0, [], {}, ""])
async def test_invalid_signature_error_is_a_gap_with_usable_siblings(error: object) -> None:
    rows = [_sig("good", JAN23), _sig("bad", JAN23 - DAY, err=error)]
    result, _ = await _solana([rows], _payloads(rows))
    assert result.coverage is not None
    assert not result.complete
    assert result.coverage.stop_reasons == ["invalid_row"]
    assert [t.reference for t in result.items] == ["good"]


@pytest.mark.parametrize("error", [False, True, 0, [], {}, ""])
async def test_invalid_payload_error_is_unreadable_with_usable_siblings(error: object) -> None:
    rows = [_sig("good", JAN23), _sig("bad", JAN23 - DAY)]
    txs = _payloads(rows)
    txs["bad"]["meta"]["err"] = error
    result, _ = await _solana([rows], txs)
    assert result.coverage is not None
    assert not result.complete
    assert result.coverage.unsupported_payloads == 1
    assert [t.reference for t in result.items] == ["good"]


async def test_missing_signature_and_payload_error_fields_are_gaps() -> None:
    rows = [_sig("bad-signature", JAN23), _sig("bad-payload", JAN23 - DAY)]
    del rows[0]["err"]
    txs = _payloads(rows)
    del txs["bad-payload"]["meta"]["err"]
    result, _ = await _solana([rows], txs)
    assert result.coverage is not None
    assert not result.complete
    assert result.items == []
    assert set(result.coverage.stop_reasons) == {"invalid_row", "unsupported_payload"}


@pytest.mark.parametrize(
    "envelope",
    [
        {"status": "0", "message": "NOTOK", "result": []},
        {"result": []},
        {"status": "0", "result": []},
    ],
)
async def test_empty_etherscan_list_without_success_envelope_is_unavailable(envelope: dict[str, Any]) -> None:
    with (
        _settings(etherscan_api_key="synthetic"),
        patch.object(onchain, "_get_json", AsyncMock(return_value=envelope)),
        pytest.raises(RuntimeError, match="unexpected payload"),
    ):
        await onchain.transfers(BASE, EVM, limit=25)


async def test_etherscan_no_transactions_message_cannot_hide_nonempty_bad_data() -> None:
    payload = {"status": "0", "message": "No transactions found", "result": [{"unexpected": True}]}
    with (
        _settings(etherscan_api_key="synthetic"),
        patch.object(onchain, "_get_json", AsyncMock(return_value=payload)),
        pytest.raises(RuntimeError, match="unexpected payload"),
    ):
        await onchain.transfers(BASE, EVM, limit=25)


async def test_inline_evm_failed_payload_still_has_an_examined_timestamp() -> None:
    row = _blockscout_item(sender=EVM, recipient="synthetic-other", value="100", at=JAN23, status="error")
    with (
        _settings(),
        patch.object(
            onchain,
            "_get_json",
            AsyncMock(
                side_effect=[{"items": [row], "next_page_params": None}, {"items": [], "next_page_params": None}]
            ),
        ),
    ):
        result = await onchain.transfers(BASE, EVM, limit=25)
    assert result.complete
    assert result.items == []
    assert result.coverage is not None
    assert result.coverage.examined_oldest == result.coverage.examined_newest == AT


async def test_unrelated_evm_row_cannot_invent_a_transfer_to_the_requested_address() -> None:
    row = _blockscout_item(sender="synthetic-sender", recipient="synthetic-recipient", value="100", at=JAN23)
    with (
        _settings(),
        patch.object(
            onchain,
            "_get_json",
            AsyncMock(
                side_effect=[{"items": [row], "next_page_params": None}, {"items": [], "next_page_params": None}]
            ),
        ),
    ):
        result = await onchain.transfers(BASE, EVM, limit=25)
    assert not result.complete
    assert result.items == []
    assert result.coverage is not None
    assert result.coverage.unsupported_payloads == 1


@pytest.mark.parametrize("party", [None, "", {}, []])
async def test_bitcoin_unsupported_party_cannot_prove_no_movement(party: object) -> None:
    bad = _btc_tx("bad-party", JAN23, [(BTC_A, COIN)], [(party, COIN)])
    good = _btc_tx("good", JAN23 - DAY, [(BTC_A, COIN)], [(BTC_B, COIN)])
    with patch.object(onchain, "_esplora", AsyncMock(return_value=[bad, good])):
        result = await onchain.transfers(BTC, BTC_A, limit=25)
    assert result.coverage is not None
    assert not result.complete
    assert result.coverage.unsupported_payloads == 1
    assert [t.reference for t in result.items] == ["good"]


@pytest.mark.parametrize(("value", "complete"), [(0, True), (1, False), (None, False), ("0", False), (False, False)])
async def test_bitcoin_payment_with_zero_value_op_return_keeps_its_native_transfer(
    value: object, complete: bool
) -> None:
    row = _btc_tx("payment-with-data", JAN23, [(BTC_A, COIN)], [(BTC_B, COIN)])
    row["vout"].append(
        {
            "scriptpubkey": "6a",
            "scriptpubkey_asm": "OP_RETURN",
            "scriptpubkey_type": "op_return",
            "value": value,
        }
    )
    with patch.object(onchain, "_esplora", AsyncMock(return_value=[row])):
        result = await onchain.transfers(BTC, BTC_A, limit=25)
    assert result.coverage is not None
    assert result.complete is complete
    if complete:
        assert [(t.reference, t.recipient, t.amount) for t in result.items] == [("payment-with-data", BTC_B, 1)]
        assert result.coverage.unsupported_payloads == 0
        assert result.coverage.stop_reasons == []
    else:
        assert result.items == []
        assert result.coverage.unsupported_payloads == 1
        assert result.coverage.stop_reasons == ["unsupported_payload"]
