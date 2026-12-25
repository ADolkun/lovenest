from datetime import date
from decimal import Decimal
from typing import Optional
from uuid import UUID

from pydantic import BaseModel

from app.schemas.investment_evidence import (
    EvidenceDecision, EvidenceObservationInput, EvidenceOpeningBoundary, EvidencePreview,
)


class AssetOrderImport(BaseModel):
    """One buy, sell or split read from the file, before it reaches a holding."""

    row: int  # 1-based line in the source file, so an error can point at it
    ticker: str
    date: date
    #: `expire` is the one kind that never reaches the ledger: an option
    #: expiry closes the position in whichever direction it runs, which the
    #: file cannot know, so `import_orders` resolves it to a buy or a sell
    #: while replaying.
    kind: str  # buy | sell | split | expire
    quantity: Decimal  # 0 on a split
    price: Decimal  # 0 on a split
    fee: Decimal = Decimal("0")
    currency: Optional[str] = None
    name: Optional[str] = None
    notes: Optional[str] = None
    external_id: Optional[str] = None
    # Split only: `old_units` held before it became `new_units` after it.
    old_units: Optional[int] = None
    new_units: Optional[int] = None
    # Preview only: the file paid in another currency, and this is what the
    # price and the fee become at the row's own date's rate. They are shown,
    # never read back: the import converts the file's own numbers again.
    converted_price: Optional[Decimal] = None
    converted_fee: Optional[Decimal] = None
    converted_currency: Optional[str] = None


class AssetImportRowError(BaseModel):
    """A row that will not be imported, and why, named by its line number."""

    row: int
    # missing_ticker | invalid_date | invalid_quantity | below_ledger_scale | invalid_price
    # | invalid_proceeds | invalid_fee | invalid_kind | invalid_split | unknown_ticker | oversell
    # | option_assignment_unsupported | expiry_without_position | split_not_allowed
    # | split_in_future | nothing_held_before_split | too_large | no_fx_rate | possible_duplicate
    # | holding_moved | ambiguous_holding
    reason: str
    ticker: Optional[str] = None
    detail: Optional[str] = None


class AssetImportSkip(BaseModel):
    """A row deliberately left out, named the same way an error is.

    Distinct from `AssetImportRowError`: nothing is wrong with the row, it just
    creates no ledger entry — it is already imported, or it moves coins between
    wallets without changing anyone's cost basis.
    """

    row: int
    reason: str  # already_imported | transfer | unsupported_type | no_units
    ticker: Optional[str] = None
    detail: Optional[str] = None


class AssetImportWarning(BaseModel):
    """Not a reason to refuse a row, but something to see before confirming."""

    ticker: str
    reason: str  # exists_in_other_wallet | orders_already_in_other_wallet
                 # | units_differ_from_provider | unpriced_holding
    wallet: Optional[str] = None
    #: The two quantities `units_differ_from_provider` disagrees about. Numbers
    #: rather than a sentence, so the locale writes the sentence.
    imported_units: Optional[str] = None
    reported_units: Optional[str] = None


class AssetImportPreview(BaseModel):
    orders: list[AssetOrderImport] = []
    errors: list[AssetImportRowError] = []
    skips: list[AssetImportSkip] = []
    warnings: list[AssetImportWarning] = []
    csv_columns: list[str] = []
    #: Set when the file could not be read at all, so the UI can show the
    #: mapping dropdowns instead of an empty preview.
    parse_error: Optional[str] = None
    #: What the import would do, without doing it.
    holdings_created: int = 0
    holdings_matched: int = 0
    skipped: int = 0
    evidence: EvidencePreview | None = None
    column_mapping: dict[str, str] = {}
    unmapped_columns: list[str] = []


class AssetImportRequest(BaseModel):
    orders: list[AssetOrderImport] = []
    mode: str = "orders"
    observations: list[EvidenceObservationInput] = []
    decisions: list[EvidenceDecision] = []
    expected_revision: str | None = None
    connection_id: UUID | None = None
    opening_boundary: EvidenceOpeningBoundary | None = None
    group_id: Optional[UUID] = None
    #: Only for the history entry, so a past import is recognisable.
    filename: Optional[str] = None
    #: Create holdings for tickers no price provider knows — a delisted stock,
    #: or a token handed out by an insolvency estate. Off by default: an
    #: unrecognised ticker is usually a typo, not a dead asset.
    allow_unpriced: bool = False


class AssetImportResult(BaseModel):
    import_log_id: Optional[UUID] = None
    imported: int
    skipped: int
    holdings_created: int
    holdings_matched: int
    errors: list[AssetImportRowError] = []
    skips: list[AssetImportSkip] = []
    warnings: list[AssetImportWarning] = []
    retained: int = 0
    linked: int = 0
    evidence: EvidencePreview | None = None
