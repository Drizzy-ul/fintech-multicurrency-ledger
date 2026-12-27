from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


def _ensure_utc(dt: datetime) -> datetime:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class LedgerPostingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    wallet_id: Optional[int] = None
    account_type: str
    currency: str
    direction: str
    amount: Decimal
    balance_after: Optional[Decimal] = None
    created_at: datetime

    @field_validator("created_at", mode="after")
    @classmethod
    def normalize_created_at(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


class JournalEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    reference_id: str
    entry_type: str
    description: str
    status: str
    source_currency: Optional[str] = None
    target_currency: Optional[str] = None
    exchange_rate: Optional[Decimal] = None
    fee_amount: Optional[Decimal] = None
    fee_currency: Optional[str] = None
    created_at: datetime
    postings: List[LedgerPostingResponse]

    @field_validator("created_at", mode="after")
    @classmethod
    def normalize_created_at(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


class AuditIntegrityCheck(BaseModel):
    is_balanced: bool
    total_journal_entries: int
    total_postings: int
    currency_balances: dict
    unbalanced_entries_count: int
    unbalanced_entry_ids: List[int]
    wallet_discrepancies_count: int = 0
    wallet_discrepancy_ids: List[int] = Field(default_factory=list)
    message: str
