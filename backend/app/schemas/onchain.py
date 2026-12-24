import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, field_serializer, field_validator, model_validator


class ChainRead(BaseModel):
    key: str
    display_name: str
    symbol: str
    kind: str
    # False when the deployment has no history source for the chain — EVM
    # tracing needs an Etherscan key that balances do not. The UI reads this
    # to disable the chain rather than let a trace fail on submit.
    traceable: bool
    historical_evidence: str = "unsupported"
    capabilities: dict[str, str] = Field(default_factory=dict)


class TraceRequest(BaseModel):
    chain: str
    address: str
    direction: Literal["out", "in"] = "out"
    max_hops: int = Field(default=3, ge=1, le=6)
    max_branches: int = Field(default=3, ge=1, le=5)
    min_amount: Decimal | None = Field(default=None, ge=Decimal(0))
    since: datetime | None = None
    until: datetime | None = None
    continuation_token: str | None = Field(default=None, max_length=256)

    @field_validator("since", "until")
    @classmethod
    def utc_dates(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        try:
            return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)
        except (OverflowError, ValueError) as exc:
            raise ValueError("Date is outside the supported UTC range.") from exc

    @model_validator(mode="after")
    def ordered_window(self) -> Self:
        if self.since is not None and self.until is not None and self.since > self.until:
            raise ValueError("The end date must be on or after the start date.")
        return self


class TraceWindowRead(BaseModel):
    since: datetime | None = None
    until: datetime | None = None


class UnfinishedWindowRead(TraceWindowRead):
    reason: str


class TransferCoverageRead(BaseModel):
    requested_since: datetime | None = None
    requested_until: datetime | None = None
    fetched_at: datetime | None = None
    observed_oldest: datetime | None = None
    observed_newest: datetime | None = None
    examined_oldest: datetime | None = None
    examined_newest: datetime | None = None
    since_reached: bool | None = None
    until_reached: bool | None = None
    provider_exhausted: bool | None = None
    pages_read: int | None = Field(default=None, ge=0)
    rows_read: int | None = Field(default=None, ge=0)
    signatures_read: int | None = Field(default=None, ge=0)
    payloads_requested: int | None = Field(default=None, ge=0)
    payloads_read: int | None = Field(default=None, ge=0)
    missing_timestamps: int | None = Field(default=None, ge=0)
    missing_payloads: int | None = Field(default=None, ge=0)
    failed_payloads: int | None = Field(default=None, ge=0)
    pending_payloads: int | None = Field(default=None, ge=0)
    unsupported_payloads: int | None = Field(default=None, ge=0)
    omitted_signatures: int | None = Field(default=None, ge=0)
    omitted_transfers: int | None = Field(default=None, ge=0)
    next_cursor: str | None = None
    stop_reasons: list[str] = Field(default_factory=list)


class TraceNodeRead(BaseModel):
    id: str
    chain: str
    address: str
    depth: int
    symbol: str
    balance: Decimal | None = None
    balance_observed_at: datetime | None = None
    terminal_reason: str | None = None
    effective_window: TraceWindowRead = Field(default_factory=TraceWindowRead)
    coverage: TransferCoverageRead | None = None
    window_coverages: list[TransferCoverageRead] = Field(default_factory=list)
    unfinished_windows: list[UnfinishedWindowRead] = Field(default_factory=list)
    stop_reasons: list[str] = Field(default_factory=list)
    branch_omitted_transfers: int = Field(default=0, ge=0)


class TraceEdgeRead(BaseModel):
    source: str
    target: str
    chain: str
    symbol: str
    amount: Decimal
    reference: str
    occurred_at: datetime


class TraceInterruptionRead(BaseModel):
    code: Literal["deadline_exceeded", "upstream_rate_limited"]
    phase: Literal["history", "balances"]
    retry_after_seconds: int | None = Field(default=None, ge=0)


class TraceContinuationRead(BaseModel):
    # Availability of remaining work is independent of history completeness.
    status: Literal["available", "not_needed", "unavailable"] = "not_needed"
    token: str | None = None
    expires_at: datetime | None = None
    reason: str | None = None


class TraceRead(BaseModel):
    root: str
    direction: str
    nodes: list[TraceNodeRead]
    edges: list[TraceEdgeRead]
    # True for any unread, unsupported or omitted history/traversal window.
    # Optional current balance reads do not change history completion.
    truncated: bool
    interruption: TraceInterruptionRead | None = None
    scope: Literal["native_coin"] = "native_coin"
    root_window: TraceWindowRead = Field(default_factory=TraceWindowRead)
    complete: bool
    request: TraceRequest | None = None
    workspace_id: uuid.UUID | None = None
    started_at: datetime | None = None
    retrieved_at: datetime | None = None
    continuation: TraceContinuationRead = Field(default_factory=TraceContinuationRead)

    @field_serializer("request")
    def serialize_request(self, request: TraceRequest | None) -> dict[str, Any] | None:
        if request is None:
            return None
        return request.model_dump(exclude={"continuation_token"}, exclude_none=True)


class WatchedAddressRead(BaseModel):
    """An address already connected in this workspace, for one-click tracing."""

    chain: str
    address: str
    label: str
    connection_id: uuid.UUID
    connection_name: str
