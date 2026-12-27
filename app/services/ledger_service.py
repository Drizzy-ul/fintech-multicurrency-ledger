import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Optional, List, Tuple
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, tuple_

from app.models.wallet import Wallet
from app.models.user import User
from app.models.ledger import (
    JournalEntry,
    LedgerPosting,
    EntryType,
    PostingDirection,
    AccountType,
    EntryStatus,
)
from app.services.fx_service import fx_service

logger = logging.getLogger(__name__)


class InsufficientFundsError(Exception):
    pass


class LedgerUnbalancedError(Exception):
    pass


class WalletNotFoundError(Exception):
    pass


class WalletInactiveError(Exception):
    pass


class IdempotencyConflictError(Exception):
    pass


class LedgerService:
    @staticmethod
    def _supports_for_update(db: Session) -> bool:
        try:
            bind = db.get_bind()
            return bind is not None and bind.dialect.name != "sqlite"
        except Exception:
            return False

    @classmethod
    def _lock_wallets(
        cls,
        db: Session,
        specs: List[Tuple[int, str]]
    ) -> Dict[Tuple[int, str], Wallet]:
        """
        Fetches and locks one or more wallets in deterministic primary-key order
        to eliminate lost-update race conditions and AB/BA deadlocks.
        Also enforces that every participating wallet is ACTIVE.
        """
        unique_specs = sorted({(uid, curr.upper()) for uid, curr in specs})
        query = db.query(Wallet).filter(
            tuple_(Wallet.user_id, Wallet.currency).in_(unique_specs)
        ).order_by(Wallet.id.asc())

        if cls._supports_for_update(db):
            query = query.with_for_update()

        wallets = query.all()
        wallet_map = {(w.user_id, w.currency.upper()): w for w in wallets}

        for uid, curr in unique_specs:
            wallet = wallet_map.get((uid, curr))
            if not wallet:
                raise WalletNotFoundError(f"Wallet not found for user #{uid} in {curr}")
            if wallet.status != "ACTIVE":
                raise WalletInactiveError(f"{curr} wallet #{wallet.id} is {wallet.status} and cannot transact")

        return wallet_map

    @staticmethod
    def _check_idempotency(
        db: Session,
        reference_id: str,
        expected_type: EntryType,
        actor_user_id: int,
        expected_source_currency: str,
        expected_source_amount: Decimal,
        expected_direction: PostingDirection
    ) -> Optional[JournalEntry]:
        """
        Verifies idempotency safely: returns the existing JournalEntry only if it
        belongs to the same actor, entry_type, currency, and amount; otherwise raises
        IdempotencyConflictError so users cannot hijack or collide on reference IDs.
        """
        existing = (
            db.query(JournalEntry)
            .options(joinedload(JournalEntry.postings).joinedload(LedgerPosting.wallet))
            .filter(JournalEntry.reference_id == reference_id)
            .first()
        )
        if not existing:
            return None

        if existing.entry_type != expected_type or existing.source_currency != expected_source_currency:
            raise IdempotencyConflictError(
                f"Reference ID '{reference_id}' is already used by a different transaction."
            )

        actor_posting = next(
            (
                p for p in existing.postings
                if p.wallet is not None
                and p.wallet.user_id == actor_user_id
                and p.currency == expected_source_currency
                and p.direction == expected_direction
            ),
            None
        )
        if actor_posting is None:
            raise IdempotencyConflictError(
                f"Reference ID '{reference_id}' belongs to another account or transaction."
            )

        quantized_existing = Decimal(str(actor_posting.amount)).quantize(Decimal("0.0001"))
        quantized_expected = Decimal(str(expected_source_amount)).quantize(Decimal("0.0001"))
        if quantized_existing != quantized_expected:
            raise IdempotencyConflictError(
                f"Reference ID '{reference_id}' was already committed with a different amount."
            )

        return existing

    @staticmethod
    def initialize_user_wallets(
        db: Session,
        user: User,
        currencies: Optional[List[str]] = None
    ) -> List[Wallet]:
        """Creates empty wallets in all supported currencies for a user."""
        if currencies is None:
            currencies = ["USD", "GHS", "GBP"]
        wallets = []
        for curr in currencies:
            curr_upper = curr.upper()
            existing = db.query(Wallet).filter(
                Wallet.user_id == user.id,
                Wallet.currency == curr_upper
            ).first()
            if not existing:
                wallet = Wallet(
                    user_id=user.id,
                    currency=curr_upper,
                    balance=Decimal("0.0000"),
                    status="ACTIVE"
                )
                db.add(wallet)
                wallets.append(wallet)
            else:
                wallets.append(existing)
        db.commit()
        for w in wallets:
            db.refresh(w)
        return wallets

    @staticmethod
    def _verify_journal_balance(postings: List[LedgerPosting]):
        """
        Double-Entry Invariant:
          1. Must contain at least two postings.
          2. Every posting amount must be strictly positive (> 0).
          3. For each currency in a journal entry, Total Debits MUST EQUAL Total Credits.
        """
        if len(postings) < 2:
            raise LedgerUnbalancedError("A double-entry journal must have at least 2 postings.")

        currency_balance: Dict[str, Dict[str, Decimal]] = {}
        for p in postings:
            if p.amount is None:
                raise LedgerUnbalancedError("Posting amount cannot be None.")
            amt = Decimal(str(p.amount))
            if amt <= Decimal("0.0000"):
                raise LedgerUnbalancedError(
                    f"Posting amount must be strictly positive; got {amt} for {p.currency}."
                )

            curr = p.currency
            if curr not in currency_balance:
                currency_balance[curr] = {"debits": Decimal("0.0000"), "credits": Decimal("0.0000")}

            if p.direction == PostingDirection.DEBIT:
                currency_balance[curr]["debits"] += amt
            elif p.direction == PostingDirection.CREDIT:
                currency_balance[curr]["credits"] += amt
            else:
                raise LedgerUnbalancedError(f"Unknown posting direction: {p.direction}")

        for curr, totals in currency_balance.items():
            if totals["debits"] != totals["credits"]:
                raise LedgerUnbalancedError(
                    f"Ledger imbalance detected for {curr}: Debits ({totals['debits']}) != Credits ({totals['credits']})"
                )

    @classmethod
    def deposit_funds(
        cls,
        db: Session,
        user_id: int,
        currency: str,
        amount: Decimal,
        description: str = "External Deposit",
        reference_id: Optional[str] = None
    ) -> JournalEntry:
        """
        Deposits external funds into a user's wallet.
        Double-Entry:
          - DEBIT  User Wallet (Asset increase)
          - CREDIT System Reserve Account (External liability/funding source)
        """
        amount = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if amount <= Decimal("0.00"):
            raise ValueError("Deposit amount must be at least 0.01")

        currency = currency.upper()
        ref = reference_id or f"dep_{uuid.uuid4().hex[:16]}"

        existing_entry = cls._check_idempotency(
            db=db,
            reference_id=ref,
            expected_type=EntryType.DEPOSIT,
            actor_user_id=user_id,
            expected_source_currency=currency,
            expected_source_amount=amount,
            expected_direction=PostingDirection.DEBIT
        )
        if existing_entry:
            return existing_entry

        locked = cls._lock_wallets(db, [(user_id, currency)])
        wallet = locked[(user_id, currency)]

        wallet.balance = (Decimal(str(wallet.balance)) + amount).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        journal = JournalEntry(
            reference_id=ref,
            entry_type=EntryType.DEPOSIT,
            description=description,
            status=EntryStatus.POSTED,
            source_currency=currency,
            target_currency=currency,
            exchange_rate=Decimal("1.00000000"),
            fee_amount=Decimal("0.0000"),
            fee_currency=currency,
            extra_metadata={"user_id": user_id}
        )
        db.add(journal)
        db.flush()

        posting_debit = LedgerPosting(
            journal_entry_id=journal.id,
            wallet_id=wallet.id,
            account_type=AccountType.USER_WALLET,
            currency=currency,
            direction=PostingDirection.DEBIT,
            amount=amount,
            balance_after=wallet.balance
        )
        posting_credit = LedgerPosting(
            journal_entry_id=journal.id,
            wallet_id=None,
            account_type=AccountType.SYSTEM_RESERVE,
            currency=currency,
            direction=PostingDirection.CREDIT,
            amount=amount,
            balance_after=None
        )

        postings = [posting_debit, posting_credit]
        cls._verify_journal_balance(postings)

        db.add_all(postings)
        db.commit()
        db.refresh(journal)
        return journal

    @classmethod
    async def convert_currency(
        cls,
        db: Session,
        user_id: int,
        source_currency: str,
        target_currency: str,
        source_amount: Decimal,
        quote_id: Optional[str] = None,
        reference_id: Optional[str] = None
    ) -> JournalEntry:
        """
        Converts money from user's source wallet to target wallet.
        Double-Entry Multi-Currency Structure:
          Leg 1 (Source Currency):
            - CREDIT User Source Wallet: `source_amount`
            - DEBIT  System FX Clearing: `source_amount - fee`
            - DEBIT  System Fee Revenue: `fee_amount`
          Leg 2 (Target Currency):
            - DEBIT  User Target Wallet: `target_amount`
            - CREDIT System FX Clearing: `target_amount`
        """
        source_curr = source_currency.upper()
        target_curr = target_currency.upper()
        source_amount = Decimal(str(source_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        if source_amount <= Decimal("0.00"):
            raise ValueError("Conversion amount must be at least 0.01")

        if source_curr == target_curr:
            raise ValueError("Source and target currencies must be distinct for conversion")

        ref = reference_id or f"fx_{uuid.uuid4().hex[:16]}"
        existing = cls._check_idempotency(
            db=db,
            reference_id=ref,
            expected_type=EntryType.FX_CONVERSION,
            actor_user_id=user_id,
            expected_source_currency=source_curr,
            expected_source_amount=source_amount,
            expected_direction=PostingDirection.CREDIT
        )
        if existing:
            return existing

        # Fetch & Strictly Validate Quote
        consumed_quote_id: Optional[str] = None
        if quote_id:
            quote = fx_service.get_valid_quote(quote_id)
            if not quote:
                raise ValueError("Quote has expired or is invalid. Please request a fresh quote.")
            if quote.get("user_id") is not None and quote["user_id"] != user_id:
                raise ValueError("Quote belongs to a different user session.")
            if quote["source_currency"] != source_curr or quote["target_currency"] != target_curr:
                raise ValueError("Quote currency mismatch.")
            quoted_source = Decimal(str(quote["source_amount"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if quoted_source != source_amount:
                raise ValueError(
                    f"Conversion amount ({source_amount} {source_curr}) does not match locked quote amount ({quoted_source} {source_curr})."
                )
            rate = quote["exchange_rate"]
            fee_amount = quote["fee_amount"]
            target_amount = quote["target_amount"]
            consumed_quote_id = quote["quote_id"]
        else:
            quote = await fx_service.create_quote(source_curr, target_curr, source_amount, user_id=user_id)
            rate = quote["exchange_rate"]
            fee_amount = quote["fee_amount"]
            target_amount = quote["target_amount"]
            consumed_quote_id = quote["quote_id"]

        net_source_amount = source_amount - fee_amount
        if net_source_amount <= Decimal("0.00") or target_amount <= Decimal("0.00"):
            raise ValueError("Conversion amount is too small after fees.")

        # Deterministically lock both wallets to prevent race conditions and deadlocks
        locked = cls._lock_wallets(db, [(user_id, source_curr), (user_id, target_curr)])
        src_wallet = locked[(user_id, source_curr)]
        tgt_wallet = locked[(user_id, target_curr)]

        if Decimal(str(src_wallet.balance)) < source_amount:
            raise InsufficientFundsError(
                f"Insufficient funds in {source_curr} wallet. Available: {src_wallet.balance}, Required: {source_amount}"
            )

        src_wallet.balance = (Decimal(str(src_wallet.balance)) - source_amount).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        tgt_wallet.balance = (Decimal(str(tgt_wallet.balance)) + target_amount).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        journal = JournalEntry(
            reference_id=ref,
            entry_type=EntryType.FX_CONVERSION,
            description=f"Exchange {source_amount} {source_curr} to {target_amount} {target_curr} @ {rate}",
            status=EntryStatus.POSTED,
            source_currency=source_curr,
            target_currency=target_curr,
            exchange_rate=rate,
            fee_amount=fee_amount,
            fee_currency=source_curr,
            extra_metadata={"quote_id": quote.get("quote_id"), "user_id": user_id}
        )
        db.add(journal)
        db.flush()

        postings = [
            LedgerPosting(
                journal_entry_id=journal.id,
                wallet_id=src_wallet.id,
                account_type=AccountType.USER_WALLET,
                currency=source_curr,
                direction=PostingDirection.CREDIT,
                amount=source_amount,
                balance_after=src_wallet.balance
            ),
            LedgerPosting(
                journal_entry_id=journal.id,
                wallet_id=None,
                account_type=AccountType.FX_CLEARING,
                currency=source_curr,
                direction=PostingDirection.DEBIT,
                amount=net_source_amount,
                balance_after=None
            ),
        ]

        if fee_amount > Decimal("0.00"):
            postings.append(
                LedgerPosting(
                    journal_entry_id=journal.id,
                    wallet_id=None,
                    account_type=AccountType.FEE_REVENUE,
                    currency=source_curr,
                    direction=PostingDirection.DEBIT,
                    amount=fee_amount,
                    balance_after=None
                )
            )

        postings.extend([
            LedgerPosting(
                journal_entry_id=journal.id,
                wallet_id=None,
                account_type=AccountType.FX_CLEARING,
                currency=target_curr,
                direction=PostingDirection.CREDIT,
                amount=target_amount,
                balance_after=None
            ),
            LedgerPosting(
                journal_entry_id=journal.id,
                wallet_id=tgt_wallet.id,
                account_type=AccountType.USER_WALLET,
                currency=target_curr,
                direction=PostingDirection.DEBIT,
                amount=target_amount,
                balance_after=tgt_wallet.balance
            ),
        ])

        cls._verify_journal_balance(postings)

        db.add_all(postings)
        db.commit()
        fx_service.consume_quote(consumed_quote_id)
        db.refresh(journal)
        return journal

    @classmethod
    async def p2p_transfer(
        cls,
        db: Session,
        sender_user: User,
        recipient_email: str,
        source_currency: str,
        target_currency: str,
        amount: Decimal,
        description: str = "P2P Transfer",
        reference_id: Optional[str] = None
    ) -> JournalEntry:
        """
        Transfers funds from sender to recipient (supports same-currency and cross-currency P2P)
        with deadlock-free multi-wallet locking.
        """
        source_curr = source_currency.upper()
        target_curr = target_currency.upper()
        amount = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        if amount <= Decimal("0.00"):
            raise ValueError("Transfer amount must be at least 0.01")

        if sender_user.email.lower() == recipient_email.strip().lower():
            raise ValueError("Sender and recipient cannot be the same user for P2P transfer")

        recipient = db.query(User).filter(func.lower(User.email) == recipient_email.strip().lower()).first()
        if not recipient:
            raise ValueError(f"Recipient with email {recipient_email} not found")
        if not recipient.is_active:
            raise ValueError("Recipient user account is inactive")

        ref = reference_id or f"p2p_{uuid.uuid4().hex[:16]}"
        existing = cls._check_idempotency(
            db=db,
            reference_id=ref,
            expected_type=EntryType.P2P_TRANSFER,
            actor_user_id=sender_user.id,
            expected_source_currency=source_curr,
            expected_source_amount=amount,
            expected_direction=PostingDirection.CREDIT
        )
        if existing:
            return existing

        # Compute FX before acquiring DB row locks to keep lock hold duration minimal
        consumed_quote_id: Optional[str] = None
        if source_curr == target_curr:
            rate = Decimal("1.00000000")
            fee_amount = Decimal("0.0000")
            target_amount = amount
            net_source = amount
        else:
            quote = await fx_service.create_quote(source_curr, target_curr, amount, user_id=sender_user.id)
            rate = quote["exchange_rate"]
            fee_amount = quote["fee_amount"]
            target_amount = quote["target_amount"]
            net_source = amount - fee_amount
            consumed_quote_id = quote["quote_id"]

        # Deterministically lock sender and recipient wallets by Wallet.id ASC
        locked = cls._lock_wallets(db, [(sender_user.id, source_curr), (recipient.id, target_curr)])
        sender_wallet = locked[(sender_user.id, source_curr)]
        recipient_wallet = locked[(recipient.id, target_curr)]

        if Decimal(str(sender_wallet.balance)) < amount:
            raise InsufficientFundsError(
                f"Insufficient funds in sender's {source_curr} wallet. Available: {sender_wallet.balance}, Required: {amount}"
            )

        sender_wallet.balance = (Decimal(str(sender_wallet.balance)) - amount).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        recipient_wallet.balance = (Decimal(str(recipient_wallet.balance)) + target_amount).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        clean_desc = (description or "P2P Transfer").strip()
        entry_desc = (
            f"{clean_desc} (Sent to {recipient.email})"
            if source_curr == target_curr
            else f"P2P FX: {amount} {source_curr} -> {target_amount} {target_curr} to {recipient.email} ({clean_desc})"
        )

        journal = JournalEntry(
            reference_id=ref,
            entry_type=EntryType.P2P_TRANSFER,
            description=entry_desc[:255],
            status=EntryStatus.POSTED,
            source_currency=source_curr,
            target_currency=target_curr,
            exchange_rate=rate,
            fee_amount=fee_amount,
            fee_currency=source_curr,
            extra_metadata={"sender_id": sender_user.id, "recipient_id": recipient.id}
        )
        db.add(journal)
        db.flush()

        if source_curr == target_curr:
            postings = [
                LedgerPosting(
                    journal_entry_id=journal.id,
                    wallet_id=sender_wallet.id,
                    account_type=AccountType.USER_WALLET,
                    currency=source_curr,
                    direction=PostingDirection.CREDIT,
                    amount=amount,
                    balance_after=sender_wallet.balance
                ),
                LedgerPosting(
                    journal_entry_id=journal.id,
                    wallet_id=recipient_wallet.id,
                    account_type=AccountType.USER_WALLET,
                    currency=target_curr,
                    direction=PostingDirection.DEBIT,
                    amount=amount,
                    balance_after=recipient_wallet.balance
                ),
            ]
        else:
            postings = [
                LedgerPosting(
                    journal_entry_id=journal.id,
                    wallet_id=sender_wallet.id,
                    account_type=AccountType.USER_WALLET,
                    currency=source_curr,
                    direction=PostingDirection.CREDIT,
                    amount=amount,
                    balance_after=sender_wallet.balance
                ),
                LedgerPosting(
                    journal_entry_id=journal.id,
                    wallet_id=None,
                    account_type=AccountType.FX_CLEARING,
                    currency=source_curr,
                    direction=PostingDirection.DEBIT,
                    amount=net_source,
                    balance_after=None
                ),
            ]
            if fee_amount > Decimal("0.00"):
                postings.append(
                    LedgerPosting(
                        journal_entry_id=journal.id,
                        wallet_id=None,
                        account_type=AccountType.FEE_REVENUE,
                        currency=source_curr,
                        direction=PostingDirection.DEBIT,
                        amount=fee_amount,
                        balance_after=None
                    )
                )

            postings.extend([
                LedgerPosting(
                    journal_entry_id=journal.id,
                    wallet_id=None,
                    account_type=AccountType.FX_CLEARING,
                    currency=target_curr,
                    direction=PostingDirection.CREDIT,
                    amount=target_amount,
                    balance_after=None
                ),
                LedgerPosting(
                    journal_entry_id=journal.id,
                    wallet_id=recipient_wallet.id,
                    account_type=AccountType.USER_WALLET,
                    currency=target_curr,
                    direction=PostingDirection.DEBIT,
                    amount=target_amount,
                    balance_after=recipient_wallet.balance
                ),
            ])

        cls._verify_journal_balance(postings)
        db.add_all(postings)
        db.commit()
        fx_service.consume_quote(consumed_quote_id)
        db.refresh(journal)
        return journal

    @staticmethod
    def audit_ledger_integrity(db: Session) -> dict:
        """
        Audits all journal entries across the system to verify:
          1. Debits == Credits for every currency in every journal entry (0 unbalanced entries).
          2. Every Wallet.balance equals SUM(DEBIT postings) - SUM(CREDIT postings) (0 drift).
        Uses eager loading to eliminate N+1 SQL queries.
        """
        all_entries = (
            db.query(JournalEntry)
            .options(joinedload(JournalEntry.postings))
            .all()
        )
        unbalanced_entry_ids: List[int] = []
        currency_totals: Dict[str, Dict[str, Decimal]] = {}
        wallet_computed: Dict[int, Decimal] = {}

        total_postings = 0

        for entry in all_entries:
            curr_map: Dict[str, Dict[str, Decimal]] = {}
            for p in entry.postings:
                total_postings += 1
                curr = p.currency
                amt = Decimal(str(p.amount))
                if curr not in curr_map:
                    curr_map[curr] = {"debit": Decimal("0.0000"), "credit": Decimal("0.0000")}
                if curr not in currency_totals:
                    currency_totals[curr] = {"debit": Decimal("0.0000"), "credit": Decimal("0.0000")}

                if p.direction == PostingDirection.DEBIT:
                    curr_map[curr]["debit"] += amt
                    currency_totals[curr]["debit"] += amt
                    if p.wallet_id is not None:
                        wallet_computed[p.wallet_id] = wallet_computed.get(p.wallet_id, Decimal("0.0000")) + amt
                else:
                    curr_map[curr]["credit"] += amt
                    currency_totals[curr]["credit"] += amt
                    if p.wallet_id is not None:
                        wallet_computed[p.wallet_id] = wallet_computed.get(p.wallet_id, Decimal("0.0000")) - amt

            if not curr_map or any(val["debit"] != val["credit"] for val in curr_map.values()):
                unbalanced_entry_ids.append(entry.id)

        # Reconcile every Wallet row against its double-entry postings sum
        all_wallets = db.query(Wallet).all()
        wallet_discrepancy_ids: List[int] = []
        for w in all_wallets:
            expected_bal = wallet_computed.get(w.id, Decimal("0.0000")).quantize(Decimal("0.0001"))
            actual_bal = Decimal(str(w.balance)).quantize(Decimal("0.0001"))
            if expected_bal != actual_bal:
                wallet_discrepancy_ids.append(w.id)

        is_balanced = len(unbalanced_entry_ids) == 0 and len(wallet_discrepancy_ids) == 0

        return {
            "is_balanced": is_balanced,
            "total_journal_entries": len(all_entries),
            "total_postings": total_postings,
            "currency_balances": {
                c: {
                    "total_debits": str(v["debit"]),
                    "total_credits": str(v["credit"]),
                    "net_difference": str(v["debit"] - v["credit"])
                }
                for c, v in currency_totals.items()
            },
            "unbalanced_entries_count": len(unbalanced_entry_ids),
            "unbalanced_entry_ids": unbalanced_entry_ids,
            "wallet_discrepancies_count": len(wallet_discrepancy_ids),
            "wallet_discrepancy_ids": wallet_discrepancy_ids,
            "message": (
                "All double-entry ledger journals and wallet balances are in mathematical balance."
                if is_balanced
                else "WARNING: Ledger or wallet balance discrepancy detected!"
            )
        }
