from decimal import Decimal

from django.db import transaction

from wallet.models import RechargeTransaction, Wallet


class WalletError(Exception):
    """Base domain error for wallet operations."""


class InsufficientBalanceError(WalletError):
    """Raised when a wallet cannot cover the requested debit."""


def get_or_create_wallet(user) -> Wallet:
    """Return the user's wallet, creating one if missing."""
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return wallet


def initiate_recharge(user, amount: Decimal) -> RechargeTransaction:
    """Create a pending mock recharge transaction for the given user."""
    if amount <= Decimal("0.00"):
        raise WalletError("Recharge amount must be greater than zero.")
    get_or_create_wallet(user)
    return RechargeTransaction.objects.create(user=user, amount=amount)


@transaction.atomic
def process_recharge_callback(
    reference: str, callback_status: str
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

    if recharge_tx.status == RechargeTransaction.Status.SUCCESS:
        return recharge_tx, False

    if recharge_tx.status == RechargeTransaction.Status.FAILED:
        if callback_status == RechargeTransaction.Status.FAILED:
            return recharge_tx, False
        raise WalletError("Cannot mark a failed recharge transaction as success.")

    if callback_status == RechargeTransaction.Status.FAILED:
        recharge_tx.status = RechargeTransaction.Status.FAILED
        recharge_tx.save(update_fields=["status", "updated_at"])
        return recharge_tx, False

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=recharge_tx.user)
    wallet.balance += recharge_tx.amount
    wallet.save(update_fields=["balance", "updated_at"])

    recharge_tx.status = RechargeTransaction.Status.SUCCESS
    recharge_tx.save(update_fields=["status", "updated_at"])
    return recharge_tx, True


@transaction.atomic
def debit_wallet(user, amount: Decimal) -> Wallet:
    """Atomically deduct amount from the user's wallet if sufficient balance exists."""
    if amount <= Decimal("0.00"):
        raise WalletError("Debit amount must be greater than zero.")

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=user)
    if wallet.balance < amount:
        raise InsufficientBalanceError("Insufficient wallet balance.")

    wallet.balance -= amount
    wallet.save(update_fields=["balance", "updated_at"])
    return wallet
