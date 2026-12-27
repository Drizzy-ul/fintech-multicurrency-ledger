from typing import List, Optional
from fastapi import APIRouter, Depends, Query, HTTPException, status
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models.user import User
from app.models.wallet import Wallet
from app.models.ledger import JournalEntry, LedgerPosting
from app.schemas.ledger import JournalEntryResponse, LedgerPostingResponse, AuditIntegrityCheck
from app.services.ledger_service import LedgerService
from app.api.deps import get_current_user

router = APIRouter(prefix="/ledger", tags=["Double-Entry Ledger"])


@router.get("/audit", response_model=AuditIntegrityCheck)
def run_ledger_audit(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Executes a system-wide mathematical integrity audit across all journal entries, postings,
    and wallet balances. Verifies Debits == Credits across every currency and zero balance drift.
    """
    return LedgerService.audit_ledger_integrity(db)


@router.get("/history", response_model=List[LedgerPostingResponse])
def get_user_ledger_postings(
    currency: Optional[str] = None,
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Returns itemized double-entry postings for the authenticated user's wallets.
    """
    query = db.query(LedgerPosting).join(Wallet, LedgerPosting.wallet_id == Wallet.id).filter(
        Wallet.user_id == current_user.id
    )

    if currency:
        query = query.filter(LedgerPosting.currency == currency.upper())

    postings = query.order_by(LedgerPosting.created_at.desc(), LedgerPosting.id.desc()).limit(limit).all()
    return postings


@router.get("/journal/{reference_id}", response_model=JournalEntryResponse)
def get_journal_entry_by_reference(
    reference_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Fetches an atomic journal entry along with all debit and credit legs.
    Enforces authorization (caller must be a participant) and masks counterparties' private balances.
    """
    entry = (
        db.query(JournalEntry)
        .options(joinedload(JournalEntry.postings).joinedload(LedgerPosting.wallet))
        .filter(JournalEntry.reference_id == reference_id)
        .first()
    )
    if not entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Journal entry with reference '{reference_id}' not found."
        )

    is_participant = any(
        p.wallet is not None and p.wallet.user_id == current_user.id
        for p in entry.postings
    )
    if not is_participant:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to view this journal entry."
        )

    # Mask counterparty wallet_id and balance_after so peer balances are never leaked in P2P journals
    sanitized_postings = []
    for p in entry.postings:
        is_own_wallet = p.wallet is not None and p.wallet.user_id == current_user.id
        sanitized_postings.append(
            LedgerPostingResponse(
                id=p.id,
                wallet_id=p.wallet_id if is_own_wallet else None,
                account_type=p.account_type.value if hasattr(p.account_type, "value") else str(p.account_type),
                currency=p.currency,
                direction=p.direction.value if hasattr(p.direction, "value") else str(p.direction),
                amount=p.amount,
                balance_after=p.balance_after if is_own_wallet else None,
                created_at=p.created_at,
            )
        )

    return JournalEntryResponse(
        id=entry.id,
        reference_id=entry.reference_id,
        entry_type=entry.entry_type.value if hasattr(entry.entry_type, "value") else str(entry.entry_type),
        description=entry.description,
        status=entry.status.value if hasattr(entry.status, "value") else str(entry.status),
        source_currency=entry.source_currency,
        target_currency=entry.target_currency,
        exchange_rate=entry.exchange_rate,
        fee_amount=entry.fee_amount,
        fee_currency=entry.fee_currency,
        created_at=entry.created_at,
        postings=sanitized_postings,
    )
