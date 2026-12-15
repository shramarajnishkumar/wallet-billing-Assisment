from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from wallet.models import RechargeTransaction, Wallet, WalletTransaction


class WalletError(Exception):
    """Base domain error for wallet operations."""


class InsufficientBalanceError(WalletError):
    """Raised when a wallet cannot cover the requested debit."""


def get_or_create_wallet(user) -> Wallet:
    """Return the user's wallet, creating one if missing."""
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return wallet


MAX_RECHARGE_AMOUNT = Decimal("100000.00")


def initiate_recharge(user, amount: Decimal) -> RechargeTransaction:
    """Create a pending mock recharge transaction for the given user."""
    if amount <= Decimal("0.00"):
        raise WalletError("Recharge amount must be greater than zero.")
    if amount > MAX_RECHARGE_AMOUNT:
        raise WalletError(f"Recharge amount cannot exceed {MAX_RECHARGE_AMOUNT}.")
    get_or_create_wallet(user)
    return RechargeTransaction.objects.create(user=user, amount=amount)


@transaction.atomic
def process_recharge_callback(
    reference: str,
    callback_status: str,
    amount: Decimal | None = None,
) -> tuple[RechargeTransaction, bool]:
    """Process a mock recharge webhook idempotently.

    Returns (transaction, credited_now). A duplicate success callback is a safe
    no-op so the wallet is never credited more than once for the same reference.
    """
    try:
        recharge_tx = RechargeTransaction.objects.select_for_update().get(reference=reference)
    except RechargeTransaction.DoesNotExist as exc:
        raise WalletError("Recharge transaction not found.") from exc

    if callback_status not in (
        RechargeTransaction.Status.SUCCESS,
        RechargeTransaction.Status.FAILED,
    ):
        raise WalletError("Callback status must be 'success' or 'failed'.")

    if amount is not None and amount != recharge_tx.amount:
        raise WalletError("Callback amount does not match transaction amount.")

    now = timezone.now()
    claimed = RechargeTransaction.objects.filter(
        pk=recharge_tx.pk,
        status=RechargeTransaction.Status.PENDING,
    ).update(status=callback_status, updated_at=now)

    if claimed == 0:
        recharge_tx.refresh_from_db(fields=["status", "updated_at"])
        if recharge_tx.status == RechargeTransaction.Status.SUCCESS:
            if callback_status == RechargeTransaction.Status.SUCCESS:
                return recharge_tx, False
            raise WalletError("Cannot mark a succeeded recharge transaction as failed.")
        if recharge_tx.status == RechargeTransaction.Status.FAILED:
            if callback_status == RechargeTransaction.Status.FAILED:
                return recharge_tx, False
            raise WalletError("Cannot mark a failed recharge transaction as success.")
        raise WalletError("Recharge transaction is in an unexpected state.")

    recharge_tx.refresh_from_db(fields=["status", "updated_at"])
    if callback_status == RechargeTransaction.Status.FAILED:
        return recharge_tx, False

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=recharge_tx.user)
    updated = Wallet.objects.filter(pk=wallet.pk).update(
        balance=F("balance") + recharge_tx.amount,
        updated_at=now,
    )
    if updated != 1:
        raise WalletError("Failed to credit wallet.")
    wallet.refresh_from_db(fields=["balance", "updated_at"])
    WalletTransaction.objects.create(
        wallet=wallet,
        tx_type=WalletTransaction.TxType.CREDIT,
        amount=recharge_tx.amount,
        balance_after=wallet.balance,
        reference=f"recharge:{recharge_tx.reference}",
    )
    return recharge_tx, True


@transaction.atomic
def debit_wallet(user, amount: Decimal, reference: str = "") -> Wallet:
    """Atomically deduct amount from the user's wallet if sufficient balance exists."""
    if amount <= Decimal("0.00"):
        raise WalletError("Debit amount must be greater than zero.")

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=user)
    updated = Wallet.objects.filter(pk=wallet.pk, balance__gte=amount).update(
        balance=F("balance") - amount,
        updated_at=timezone.now(),
    )
    if updated == 0:
        raise InsufficientBalanceError("Insufficient wallet balance.")

    wallet.refresh_from_db(fields=["balance", "updated_at"])
    WalletTransaction.objects.create(
        wallet=wallet,
        tx_type=WalletTransaction.TxType.DEBIT,
        amount=amount,
        balance_after=wallet.balance,
        reference=reference,
    )
    return wallet
