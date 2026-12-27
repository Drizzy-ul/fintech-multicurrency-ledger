from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, Optional
from pydantic import BaseModel, Field, EmailStr, field_validator


def _ensure_utc(dt: datetime) -> datetime:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class FXRatesResponse(BaseModel):
    rates: Dict[str, str]
    timestamp: datetime


class FXQuoteRequest(BaseModel):
    source_currency: str = Field(..., min_length=3, max_length=3, description="Source currency (USD, GHS, GBP)")
    target_currency: str = Field(..., min_length=3, max_length=3, description="Target currency (USD, GHS, GBP)")
    amount: Decimal = Field(..., ge=Decimal("0.01"), le=Decimal("1000000000.00"), description="Source amount to convert (>= 0.01)")


class FXQuoteResponse(BaseModel):
    quote_id: str
    source_currency: str
    target_currency: str
    source_amount: Decimal
    target_amount: Decimal
    exchange_rate: Decimal
    fee_amount: Decimal
    fee_currency: str
    expires_at: datetime
    is_cached: bool

    @field_validator("expires_at", mode="after")
    @classmethod
    def normalize_expires_at(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


class CurrencyConvertRequest(BaseModel):
    source_currency: str = Field(..., min_length=3, max_length=3, description="Currency to convert from")
    target_currency: str = Field(..., min_length=3, max_length=3, description="Currency to convert to")
    amount: Decimal = Field(..., ge=Decimal("0.01"), le=Decimal("1000000000.00"), description="Amount in source currency (>= 0.01)")
    quote_id: Optional[str] = Field(default=None, max_length=64, description="Optional locked FX quote ID")
    reference_id: Optional[str] = Field(default=None, max_length=64, description="Optional idempotency reference")


class P2PTransferRequest(BaseModel):
    recipient_email: EmailStr = Field(..., description="Recipient user's registered email")
    source_currency: str = Field(..., min_length=3, max_length=3, description="Source currency to send (e.g. USD)")
    target_currency: str = Field(..., min_length=3, max_length=3, description="Target currency for recipient (e.g. GHS, GBP, USD)")
    amount: Decimal = Field(..., ge=Decimal("0.01"), le=Decimal("1000000000.00"), description="Amount to send in source currency (>= 0.01)")
    description: Optional[str] = Field(default="P2P Transfer", max_length=200, description="Transfer memo/description")
    reference_id: Optional[str] = Field(default=None, max_length=64, description="Optional idempotency reference")


class TransferResponse(BaseModel):
    reference_id: str
    status: str
    entry_type: str
    source_currency: str
    target_currency: str
    source_amount: Decimal
    target_amount: Decimal
    exchange_rate: Decimal
    fee_amount: Decimal
    fee_currency: str
    timestamp: datetime
    message: str

    @field_validator("timestamp", mode="after")
    @classmethod
    def normalize_timestamp(cls, v: datetime) -> datetime:
        return _ensure_utc(v)
