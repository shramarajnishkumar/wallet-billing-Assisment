from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import User
from consultations.models import BillingRecord, ConsultationSession
from wallet.models import Wallet, WalletTransaction

MINIMUM_START_MINUTES = 5
INSUFFICIENT_BALANCE_REASON = "Insufficient Balance"

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    ConsultationSession.Status.UNASSIGNED: {
        ConsultationSession.Status.ASSIGNED,
        ConsultationSession.Status.CANCELLED,
    },
    ConsultationSession.Status.ASSIGNED: {
        ConsultationSession.Status.ACCEPTED_BY_PROVIDER,
        ConsultationSession.Status.CANCELLED,
    },
    ConsultationSession.Status.ACCEPTED_BY_PROVIDER: {
        ConsultationSession.Status.IN_PROGRESS,
        ConsultationSession.Status.CANCELLED,
    },
    ConsultationSession.Status.IN_PROGRESS: {
        ConsultationSession.Status.COMPLETED,
    },
    ConsultationSession.Status.COMPLETED: set(),
    ConsultationSession.Status.CANCELLED: set(),
}


class SessionError(Exception):
    """Base domain error for consultation session operations."""


class PermissionDeniedError(Exception):
    """Raised when an actor lacks permission for a session operation."""


class InvalidTransitionError(SessionError):
    """Raised when an operation violates the session state machine."""


class InsufficientStartBalanceError(SessionError):
    """Raised when the user's wallet lacks 5x per_minute_cost to start."""


def _validate_transition(session: ConsultationSession, target_status: str) -> None:
    allowed = ALLOWED_TRANSITIONS.get(session.status, set())
    if target_status not in allowed:
        raise InvalidTransitionError(
            f"Cannot transition session from '{session.status}' to '{target_status}'."
        )


def create_session(user: User, per_minute_cost: Decimal) -> ConsultationSession:
    """Create a new unassigned consultation session."""
    if user.role != User.Role.USER:
        raise SessionError("Only users with the USER role can create a session.")
    if per_minute_cost <= Decimal("0.00"):
        raise SessionError("Per-minute cost must be greater than zero.")
    return ConsultationSession.objects.create(
        user=user,
        per_minute_cost=per_minute_cost,
        status=ConsultationSession.Status.UNASSIGNED,
    )


@transaction.atomic
def assign_session(session_id: int, acting_user: User, provider: User) -> ConsultationSession:
    """Assign a provider to an unassigned session."""
    session = ConsultationSession.objects.select_for_update().get(pk=session_id)
    if session.user_id != acting_user.id:
        raise PermissionDeniedError("You do not own this consultation session.")
    if provider.role != User.Role.PROVIDER:
        raise SessionError("Assigned account must have the PROVIDER role.")

    _validate_transition(session, ConsultationSession.Status.ASSIGNED)
    session.provider = provider
    session.status = ConsultationSession.Status.ASSIGNED
    session.save(update_fields=["provider", "status", "updated_at"])
    return session


@transaction.atomic
def accept_session(session_id: int, provider: User) -> ConsultationSession:
    """Provider accepts an assigned session."""
    session = ConsultationSession.objects.select_for_update().get(pk=session_id)
    if provider.role != User.Role.PROVIDER or session.provider_id != provider.id:
        raise PermissionDeniedError("Only the assigned provider can accept this session.")

    _validate_transition(session, ConsultationSession.Status.ACCEPTED_BY_PROVIDER)
    session.status = ConsultationSession.Status.ACCEPTED_BY_PROVIDER
    session.save(update_fields=["status", "updated_at"])
    return session


@transaction.atomic
def start_session(session_id: int, acting_user: User) -> ConsultationSession:
    """Start an accepted session if the user has no active session and >= 5x balance."""
    session = ConsultationSession.objects.select_for_update().get(pk=session_id)
    if session.user_id != acting_user.id:
        raise PermissionDeniedError("Only the session owner can start the session.")

    _validate_transition(session, ConsultationSession.Status.IN_PROGRESS)

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=acting_user)

    has_active = (
        ConsultationSession.objects.filter(
            user=acting_user,
            status=ConsultationSession.Status.IN_PROGRESS,
        )
        .exclude(pk=session.pk)
        .exists()
    )
    if has_active:
        raise SessionError("User already has an active in_progress session.")

    required_balance = session.per_minute_cost * MINIMUM_START_MINUTES
    if wallet.balance < required_balance:
        raise InsufficientStartBalanceError(
            f"Minimum balance of {required_balance} is required to start this session."
        )

    session.status = ConsultationSession.Status.IN_PROGRESS
    session.started_at = timezone.now()
    try:
        with transaction.atomic():
            session.save(update_fields=["status", "started_at", "updated_at"])
    except IntegrityError as exc:
        raise SessionError("You already have a session in progress.") from exc
    return session


def _billable_minutes(elapsed_seconds: int) -> int:
    """Compute billable minutes using ceiling rounding (any partial minute counts as 1)."""
    return (elapsed_seconds + 59) // 60


def _charge_unbilled_minutes(
    session: ConsultationSession,
    wallet: Wallet,
    target_minutes: int,
) -> tuple[int, bool]:
    """Charge unbilled minutes up to target_minutes on already-locked rows.

    Returns (newly_billed, balance_ran_out).
    """
    newly_billed = 0
    balance_ran_out = False

    for minute_number in range(session.billed_minutes + 1, target_minutes + 1):
        existing_record = BillingRecord.objects.filter(
            session=session, minute_number=minute_number
        ).first()
        if existing_record is not None:
            session.billed_minutes += 1
            session.total_billed += existing_record.amount
            continue

        updated = Wallet.objects.filter(
            pk=wallet.pk,
            balance__gte=session.per_minute_cost,
        ).update(
            balance=F("balance") - session.per_minute_cost,
            updated_at=timezone.now(),
        )
        if updated == 0:
            balance_ran_out = True
            break

        wallet.refresh_from_db(fields=["balance", "updated_at"])
        WalletTransaction.objects.create(
            wallet=wallet,
            tx_type=WalletTransaction.TxType.DEBIT,
            amount=session.per_minute_cost,
            balance_after=wallet.balance,
            reference=f"session:{session.id}:min:{minute_number}",
        )
        BillingRecord.objects.create(
            session=session,
            minute_number=minute_number,
            amount=session.per_minute_cost,
        )
        session.billed_minutes += 1
        session.total_billed += session.per_minute_cost
        newly_billed += 1

    return newly_billed, balance_ran_out


@transaction.atomic
def end_session(
    session_id: int,
    actor: User | None,
    ended_by: str,
    reason: str | None = None,
) -> ConsultationSession:
    """End an in-progress session by user, provider, or system, billing unbilled time."""
    session = ConsultationSession.objects.select_for_update().get(pk=session_id)

    if ended_by == ConsultationSession.EndedBy.USER:
        if actor is None or session.user_id != actor.id:
            raise PermissionDeniedError("Only the session owner can end this session.")
        reason = reason or "Ended by user"
    elif ended_by == ConsultationSession.EndedBy.PROVIDER:
        if actor is None or session.provider_id != actor.id:
            raise PermissionDeniedError("Only the assigned provider can end this session.")
        reason = reason or "Ended by provider"
    elif ended_by == ConsultationSession.EndedBy.SYSTEM:
        reason = reason or "Ended by system"
    else:
        raise SessionError("Invalid ended_by actor.")

    _validate_transition(session, ConsultationSession.Status.COMPLETED)
    if session.started_at is None:
        raise SessionError("Active session is missing started_at timestamp.")

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=session.user)
    effective_now = timezone.now()
    elapsed_seconds = max(0, int((effective_now - session.started_at).total_seconds()))
    target_minutes = _billable_minutes(elapsed_seconds)

    newly_billed, balance_ran_out = _charge_unbilled_minutes(session, wallet, target_minutes)
    if newly_billed > 0:
        wallet.refresh_from_db(fields=["balance", "updated_at"])

    session.status = ConsultationSession.Status.COMPLETED
    if balance_ran_out:
        session.ended_by = ConsultationSession.EndedBy.SYSTEM
        session.end_reason = INSUFFICIENT_BALANCE_REASON
        session.talk_seconds = session.billed_minutes * 60
        session.ended_at = session.started_at + timedelta(seconds=session.talk_seconds)
    else:
        session.ended_by = ended_by
        session.end_reason = reason
        session.talk_seconds = elapsed_seconds
        session.ended_at = effective_now

    session.save(
        update_fields=[
            "status",
            "ended_at",
            "talk_seconds",
            "ended_by",
            "end_reason",
            "billed_minutes",
            "total_billed",
            "updated_at",
        ]
    )
    return session


@transaction.atomic
def cancel_session(session_id: int, acting_user: User) -> ConsultationSession:
    """Cancel a session before it starts."""
    session = ConsultationSession.objects.select_for_update().get(pk=session_id)
    if acting_user.id not in {session.user_id, session.provider_id}:
        raise PermissionDeniedError("You are not a participant in this session.")

    _validate_transition(session, ConsultationSession.Status.CANCELLED)
    session.status = ConsultationSession.Status.CANCELLED
    session.ended_at = timezone.now()
    session.ended_by = (
        ConsultationSession.EndedBy.USER
        if acting_user.id == session.user_id
        else ConsultationSession.EndedBy.PROVIDER
    )
    session.end_reason = "Cancelled"
    session.save(update_fields=["status", "ended_at", "ended_by", "end_reason", "updated_at"])
    return session


@transaction.atomic
def bill_active_session(session_id: int, as_of=None) -> tuple[ConsultationSession, int]:
    """Bill any unbilled minutes (ceiling-rounded) for an active session.

    If the wallet cannot cover the next billable minute, stop charging
    without letting the wallet go negative and automatically complete the
    session with ended_by='system' and end_reason='Insufficient Balance'.
    """
    session = ConsultationSession.objects.select_for_update().get(pk=session_id)

    if session.status == ConsultationSession.Status.COMPLETED:
        return session, 0

    if session.status != ConsultationSession.Status.IN_PROGRESS:
        raise InvalidTransitionError(
            f"Cannot bill session in '{session.status}' state; session must be in_progress."
        )

    if session.started_at is None:
        raise SessionError("Active session is missing started_at timestamp.")

    effective_now = as_of or timezone.now()
    elapsed_seconds = max(0, int((effective_now - session.started_at).total_seconds()))
    elapsed_minutes = _billable_minutes(elapsed_seconds)

    if elapsed_minutes <= session.billed_minutes:
        return session, 0

    wallet, _ = Wallet.objects.select_for_update().get_or_create(user=session.user)
    newly_billed, balance_ran_out = _charge_unbilled_minutes(session, wallet, elapsed_minutes)

    if balance_ran_out:
        session.status = ConsultationSession.Status.COMPLETED
        session.ended_by = ConsultationSession.EndedBy.SYSTEM
        session.end_reason = INSUFFICIENT_BALANCE_REASON
        session.talk_seconds = session.billed_minutes * 60
        session.ended_at = session.started_at + timedelta(seconds=session.talk_seconds)

    if newly_billed > 0:
        wallet.refresh_from_db(fields=["balance", "updated_at"])

    session.save(
        update_fields=[
            "status",
            "ended_at",
            "talk_seconds",
            "ended_by",
            "end_reason",
            "billed_minutes",
            "total_billed",
            "updated_at",
        ]
    )
    return session, newly_billed
