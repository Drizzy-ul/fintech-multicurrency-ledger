import pytest
from decimal import Decimal
from sqlalchemy.orm import Session

from app.models.user import User
from app.models.wallet import Wallet
from app.models.ledger import LedgerPosting, EntryType, PostingDirection, AccountType
from app.services.fx_service import fx_service
from app.services.ledger_service import (
    LedgerService,
    InsufficientFundsError,
    LedgerUnbalancedError,
    WalletInactiveError,
    IdempotencyConflictError,
)


def test_deposit_double_entry_balance(db_session: Session, test_user: User):
    deposit_amount = Decimal("500.00")
    journal = LedgerService.deposit_funds(
        db=db_session,
        user_id=test_user.id,
        currency="USD",
        amount=deposit_amount,
        description="Initial USD Deposit"
    )

    assert journal.entry_type == EntryType.DEPOSIT
    assert len(journal.postings) == 2

    debit_posting = next(p for p in journal.postings if p.direction == PostingDirection.DEBIT)
    credit_posting = next(p for p in journal.postings if p.direction == PostingDirection.CREDIT)

    assert debit_posting.account_type == AccountType.USER_WALLET
    assert debit_posting.amount == deposit_amount
    assert debit_posting.currency == "USD"

    assert credit_posting.account_type == AccountType.SYSTEM_RESERVE
    assert credit_posting.amount == deposit_amount
    assert credit_posting.currency == "USD"

    usd_wallet = db_session.query(Wallet).filter(Wallet.user_id == test_user.id, Wallet.currency == "USD").first()
    assert usd_wallet.balance == deposit_amount


@pytest.mark.asyncio
async def test_currency_conversion_zero_sum_balance(db_session: Session, test_user: User):
    LedgerService.deposit_funds(
        db=db_session,
        user_id=test_user.id,
        currency="USD",
        amount=Decimal("1000.00"),
        description="Deposit for FX Conversion"
    )

    conv_amount = Decimal("200.00")
    journal = await LedgerService.convert_currency(
        db=db_session,
        user_id=test_user.id,
        source_currency="USD",
        target_currency="GHS",
        source_amount=conv_amount
    )

    assert journal.entry_type == EntryType.FX_CONVERSION
    assert journal.source_currency == "USD"
    assert journal.target_currency == "GHS"

    usd_debits = sum(p.amount for p in journal.postings if p.currency == "USD" and p.direction == PostingDirection.DEBIT)
    usd_credits = sum(p.amount for p in journal.postings if p.currency == "USD" and p.direction == PostingDirection.CREDIT)
    assert usd_debits == usd_credits == conv_amount

    ghs_debits = sum(p.amount for p in journal.postings if p.currency == "GHS" and p.direction == PostingDirection.DEBIT)
    ghs_credits = sum(p.amount for p in journal.postings if p.currency == "GHS" and p.direction == PostingDirection.CREDIT)
    assert ghs_debits == ghs_credits > Decimal("0.00")

    usd_wallet = db_session.query(Wallet).filter(Wallet.user_id == test_user.id, Wallet.currency == "USD").first()
    ghs_wallet = db_session.query(Wallet).filter(Wallet.user_id == test_user.id, Wallet.currency == "GHS").first()

    assert usd_wallet.balance == Decimal("800.00")
    assert ghs_wallet.balance == ghs_debits

    audit = LedgerService.audit_ledger_integrity(db_session)
    assert audit["is_balanced"] is True
    assert audit["unbalanced_entries_count"] == 0
    assert audit["wallet_discrepancies_count"] == 0


@pytest.mark.asyncio
async def test_quote_amount_mismatch_and_replay_prevented(db_session: Session, test_user: User, test_user2: User):
    LedgerService.deposit_funds(db_session, test_user.id, "USD", Decimal("1000.00"))
    LedgerService.deposit_funds(db_session, test_user2.id, "USD", Decimal("1000.00"))

    quote = await fx_service.create_quote("USD", "GHS", Decimal("500.00"), user_id=test_user.id)

    # Exploit attempt 1: Trying to pay $1.00 using a $500.00 quote must fail
    with pytest.raises(ValueError, match="does not match locked quote amount"):
        await LedgerService.convert_currency(
            db=db_session,
            user_id=test_user.id,
            source_currency="USD",
            target_currency="GHS",
            source_amount=Decimal("1.00"),
            quote_id=quote["quote_id"]
        )

    # Exploit attempt 2: Different user attempting to hijack quote must fail
    with pytest.raises(ValueError, match="different user"):
        await LedgerService.convert_currency(
            db=db_session,
            user_id=test_user2.id,
            source_currency="USD",
            target_currency="GHS",
            source_amount=Decimal("500.00"),
            quote_id=quote["quote_id"]
        )

    # Legitimate conversion succeeds once
    await LedgerService.convert_currency(
        db=db_session,
        user_id=test_user.id,
        source_currency="USD",
        target_currency="GHS",
        source_amount=Decimal("500.00"),
        quote_id=quote["quote_id"]
    )

    # Exploit attempt 3: Replaying already-consumed quote must fail
    with pytest.raises(ValueError, match="expired or is invalid"):
        await LedgerService.convert_currency(
            db=db_session,
            user_id=test_user.id,
            source_currency="USD",
            target_currency="GHS",
            source_amount=Decimal("500.00"),
            quote_id=quote["quote_id"]
        )


def test_frozen_wallet_and_idempotency_conflict(db_session: Session, test_user: User, test_user2: User):
    # Idempotent replay with identical parameters returns original entry without double-crediting
    j1 = LedgerService.deposit_funds(db_session, test_user.id, "USD", Decimal("100.00"), reference_id="idem_ref_1")
    j2 = LedgerService.deposit_funds(db_session, test_user.id, "USD", Decimal("100.00"), reference_id="idem_ref_1")
    assert j1.id == j2.id

    # Reusing same reference_id with different amount or different user raises IdempotencyConflictError
    with pytest.raises(IdempotencyConflictError):
        LedgerService.deposit_funds(db_session, test_user.id, "USD", Decimal("999.00"), reference_id="idem_ref_1")

    with pytest.raises(IdempotencyConflictError):
        LedgerService.deposit_funds(db_session, test_user2.id, "USD", Decimal("100.00"), reference_id="idem_ref_1")

    # Freezing wallet blocks transactions
    usd_wallet = db_session.query(Wallet).filter(Wallet.user_id == test_user.id, Wallet.currency == "USD").first()
    usd_wallet.status = "FROZEN"
    db_session.commit()

    with pytest.raises(WalletInactiveError):
        LedgerService.deposit_funds(db_session, test_user.id, "USD", Decimal("50.00"))


@pytest.mark.asyncio
async def test_insufficient_funds_protection(db_session: Session, test_user: User):
    with pytest.raises(InsufficientFundsError):
        await LedgerService.convert_currency(
            db=db_session,
            user_id=test_user.id,
            source_currency="GBP",
            target_currency="USD",
            source_amount=Decimal("5000.00")
        )

    gbp_wallet = db_session.query(Wallet).filter(Wallet.user_id == test_user.id, Wallet.currency == "GBP").first()
    assert gbp_wallet.balance == Decimal("0.0000")


def test_custom_imbalance_and_negative_posting_prevention():
    imbalanced_postings = [
        LedgerPosting(currency="USD", direction=PostingDirection.DEBIT, amount=Decimal("100.00")),
        LedgerPosting(currency="USD", direction=PostingDirection.CREDIT, amount=Decimal("99.90")),
    ]
    with pytest.raises(LedgerUnbalancedError):
        LedgerService._verify_journal_balance(imbalanced_postings)

    negative_postings = [
        LedgerPosting(currency="USD", direction=PostingDirection.DEBIT, amount=Decimal("-50.00")),
        LedgerPosting(currency="USD", direction=PostingDirection.CREDIT, amount=Decimal("-50.00")),
    ]
    with pytest.raises(LedgerUnbalancedError, match="strictly positive"):
        LedgerService._verify_journal_balance(negative_postings)
