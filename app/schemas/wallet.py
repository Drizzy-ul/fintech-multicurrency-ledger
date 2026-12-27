from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional
from pydantic import BaseModel, Field, ConfigDict, field_validator


def _ensure_utc(dt: datetime) -> datetime:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class WalletResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    currency: str
    balance: Decimal
    status: str
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def normalize_timestamps(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


class DepositRequest(BaseModel):
    currency: str = Field(..., min_length=3, max_length=3, description="Currency code (GHS, USD, GBP)")
    amount: Decimal = Field(..., ge=Decimal("0.01"), le=Decimal("1000000000.00"), description="Deposit amount (>= 0.01)")
    description: str = Field(default="External Wallet Deposit", max_length=200, description="Description of the deposit")
    reference_id: Optional[str] = Field(default=None, max_length=64, description="Optional custom idempotency reference")


class UserWalletsOverview(BaseModel):
    user_id: int
    wallets: List[WalletResponse]
    total_in_usd_estimate: Optional[Decimal] = None
