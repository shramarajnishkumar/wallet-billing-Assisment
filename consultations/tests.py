import threading
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from consultations.models import BillingRecord, ConsultationSession
from consultations.services import (
    INSUFFICIENT_BALANCE_REASON,
    PermissionDeniedError,
    SessionError,
    accept_session,
    assign_session,
    bill_active_session,
    cancel_session,
    end_session,
    start_session,
)
from wallet.models import Wallet
from wallet.tests import post_signed_callback


@pytest.mark.django_db
class TestSessionStateMachine:
    def setup_method(self):
        self.user_client = APIClient()
        self.provider_client = APIClient()

        self.user = User.objects.create_user(
            email="user@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.USER,
            is_email_verified=True,
        )
        self.provider = User.objects.create_user(
            email="provider@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.PROVIDER,
            is_email_verified=True,
        )
        self.user_client.force_authenticate(user=self.user)
        self.provider_client.force_authenticate(user=self.provider)

    def _set_balance(self, amount: Decimal) -> None:
        wallet = Wallet.objects.get(user=self.user)
        wallet.balance = amount
        wallet.save(update_fields=["balance"])

    def _create_and_accept(self, cost: str = "50.00") -> int:
        create_resp = self.user_client.post(
            reverse("consultations:list-create"),
            {"per_minute_cost": cost},
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED
        session_id = create_resp.data["id"]

        assign_resp = self.user_client.post(
            reverse("consultations:assign", kwargs={"pk": session_id}),
            {"provider_id": self.provider.id},
            format="json",
        )
        assert assign_resp.status_code == status.HTTP_200_OK
        assert assign_resp.data["status"] == ConsultationSession.Status.ASSIGNED

        accept_resp = self.provider_client.post(
            reverse("consultations:accept", kwargs={"pk": session_id}),
        )
        assert accept_resp.status_code == status.HTTP_200_OK
        assert accept_resp.data["status"] == ConsultationSession.Status.ACCEPTED_BY_PROVIDER
        return session_id

    def test_insufficient_balance_cannot_start_session(self):
        # 5 * 50 = 250 required; 200 is insufficient
        self._set_balance(Decimal("200.00"))
        session_id = self._create_and_accept("50.00")

        start_resp = self.user_client.post(
            reverse("consultations:start", kwargs={"pk": session_id}),
        )
        assert start_resp.status_code == status.HTTP_400_BAD_REQUEST
        session = ConsultationSession.objects.get(pk=session_id)
        assert session.status == ConsultationSession.Status.ACCEPTED_BY_PROVIDER

    def test_invalid_state_transition_returns_400(self):
        create_resp = self.user_client.post(
            reverse("consultations:list-create"),
            {"per_minute_cost": "50.00"},
            format="json",
        )
        session_id = create_resp.data["id"]

        # Ending an unassigned session is invalid
        end_resp = self.user_client.post(
            reverse("consultations:end", kwargs={"pk": session_id}),
        )
        assert end_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "detail" in end_resp.data

    def test_full_lifecycle_and_single_active_session_rule(self):
        self._set_balance(Decimal("500.00"))
        first_id = self._create_and_accept("50.00")

        start_first = self.user_client.post(
            reverse("consultations:start", kwargs={"pk": first_id}),
        )
        assert start_first.status_code == status.HTTP_200_OK
        assert start_first.data["status"] == ConsultationSession.Status.IN_PROGRESS

        # Second session cannot start while first is in_progress
        second_id = self._create_and_accept("50.00")
        start_second = self.user_client.post(
            reverse("consultations:start", kwargs={"pk": second_id}),
        )
        assert start_second.status_code == status.HTTP_400_BAD_REQUEST

        # Provider ends first session
        end_first = self.provider_client.post(
            reverse("consultations:end", kwargs={"pk": first_id}),
        )
        assert end_first.status_code == status.HTTP_200_OK
        assert end_first.data["status"] == ConsultationSession.Status.COMPLETED
        assert end_first.data["ended_by"] == ConsultationSession.EndedBy.PROVIDER


@pytest.mark.django_db
class TestPerMinuteBilling:
    def setup_method(self):
        self.user_client = APIClient()
        self.provider_client = APIClient()

        self.user = User.objects.create_user(
            email="billing_user@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.USER,
            is_email_verified=True,
        )
        self.provider = User.objects.create_user(
            email="billing_provider@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.PROVIDER,
            is_email_verified=True,
        )
        self.user_client.force_authenticate(user=self.user)
        self.provider_client.force_authenticate(user=self.provider)

    def _recharge_wallet(self, amount: str) -> None:
        init_resp = self.user_client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": amount},
            format="json",
        )
        assert init_resp.status_code == status.HTTP_201_CREATED
        cb_resp = post_signed_callback(
            self.user_client,
            {"reference": init_resp.data["reference"], "status": "success"},
        )
        assert cb_resp.status_code == status.HTTP_200_OK

    def _start_session(self, cost: str = "50.00") -> ConsultationSession:
        create_resp = self.user_client.post(
            reverse("consultations:list-create"),
            {"per_minute_cost": cost},
            format="json",
        )
        session_id = create_resp.data["id"]
        self.user_client.post(
            reverse("consultations:assign", kwargs={"pk": session_id}),
            {"provider_id": self.provider.id},
            format="json",
        )
        self.provider_client.post(
            reverse("consultations:accept", kwargs={"pk": session_id}),
        )
        start_resp = self.user_client.post(
            reverse("consultations:start", kwargs={"pk": session_id}),
        )
        assert start_resp.status_code == status.HTTP_200_OK
        return ConsultationSession.objects.get(pk=session_id)

    def test_happy_path_recharge_to_2_minute_billing_and_end(self):
        self._recharge_wallet("300.00")
        session = self._start_session("50.00")
        bill_url = reverse("consultations:bill", kwargs={"pk": session.id})

        two_minutes_later = session.started_at + timedelta(seconds=120)
        with patch("consultations.services.timezone.now", return_value=two_minutes_later):
            bill_resp = self.user_client.post(bill_url)
            end_resp = self.user_client.post(
                reverse("consultations:end", kwargs={"pk": session.id}),
            )

        assert bill_resp.status_code == status.HTTP_200_OK
        assert bill_resp.data["newly_billed_minutes"] == 2
        assert Decimal(bill_resp.data["session"]["total_billed"]) == Decimal("100.00")
        assert end_resp.status_code == status.HTTP_200_OK
        assert end_resp.data["status"] == ConsultationSession.Status.COMPLETED
        assert end_resp.data["billed_minutes"] == 2

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("200.00")

    def test_balance_runs_out_auto_ends_session_without_negative_wallet(self):
        # Start with 290.00 (enough for 5x50=250 start, and 5 full minutes leaves 40.00)
        self._recharge_wallet("290.00")
        session = self._start_session("50.00")
        bill_url = reverse("consultations:bill", kwargs={"pk": session.id})

        # At 6 minutes elapsed: 5 minutes billed (250.00), 6th minute needs 50.00 > 40.00 remaining
        six_minutes_later = session.started_at + timedelta(minutes=6)
        with patch("consultations.services.timezone.now", return_value=six_minutes_later):
            bill_resp = self.user_client.post(bill_url)

        assert bill_resp.status_code == status.HTTP_200_OK
        session.refresh_from_db()
        wallet = Wallet.objects.get(user=self.user)

        assert session.status == ConsultationSession.Status.COMPLETED
        assert session.ended_by == ConsultationSession.EndedBy.SYSTEM
        assert session.end_reason == INSUFFICIENT_BALANCE_REASON
        assert session.billed_minutes == 5
        assert session.total_billed == Decimal("250.00")
        assert session.talk_seconds == 300
        assert session.ended_at == session.started_at + timedelta(seconds=300)
        assert wallet.balance == Decimal("40.00")

        # Provider calling bill or end after auto-end must not double-charge or 500
        provider_bill = self.provider_client.post(bill_url)
        assert provider_bill.status_code == status.HTTP_200_OK
        assert provider_bill.data["newly_billed_minutes"] == 0
        provider_end = self.provider_client.post(
            reverse("consultations:end", kwargs={"pk": session.id}),
        )
        assert provider_end.status_code == status.HTTP_400_BAD_REQUEST
        wallet.refresh_from_db()
        assert wallet.balance == Decimal("40.00")

    def test_duplicate_billing_does_not_charge_same_minute_twice(self):
        self._recharge_wallet("300.00")
        session = self._start_session("50.00")
        bill_url = reverse("consultations:bill", kwargs={"pk": session.id})

        one_minute_later = session.started_at + timedelta(minutes=1, seconds=10)
        with patch("consultations.services.timezone.now", return_value=one_minute_later):
            first_bill = self.user_client.post(bill_url)
            second_bill = self.user_client.post(bill_url)

        assert first_bill.status_code == status.HTTP_200_OK
        assert first_bill.data["newly_billed_minutes"] == 2
        assert second_bill.status_code == status.HTTP_200_OK
        assert second_bill.data["newly_billed_minutes"] == 0

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("200.00")
        assert BillingRecord.objects.filter(session=session).count() == 2
        assert timezone.now() is not None


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="Concurrent row-locking test requires PostgreSQL.",
)
def test_concurrent_start_session_allows_only_one_in_progress():
    user = User.objects.create_user(
        email="concurrent_user@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.USER,
        is_email_verified=True,
    )
    provider = User.objects.create_user(
        email="concurrent_provider@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.PROVIDER,
        is_email_verified=True,
    )
    wallet = Wallet.objects.get(user=user)
    wallet.balance = Decimal("1000.00")
    wallet.save(update_fields=["balance"])

    session_a = ConsultationSession.objects.create(
        user=user,
        provider=provider,
        per_minute_cost=Decimal("50.00"),
        status=ConsultationSession.Status.ACCEPTED_BY_PROVIDER,
    )
    session_b = ConsultationSession.objects.create(
        user=user,
        provider=provider,
        per_minute_cost=Decimal("50.00"),
        status=ConsultationSession.Status.ACCEPTED_BY_PROVIDER,
    )

    barrier = threading.Barrier(2)
    results: list[ConsultationSession] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(session_id: int) -> None:
        try:
            barrier.wait()
            started = start_session(session_id=session_id, acting_user=user)
            with lock:
                results.append(started)
        except Exception as exc:
            with lock:
                errors.append(exc)
        finally:
            connection.close()

    t1 = threading.Thread(target=worker, args=(session_a.id,))
    t2 = threading.Thread(target=worker, args=(session_b.id,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(results) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], SessionError)
    assert (
        ConsultationSession.objects.filter(
            user=user, status=ConsultationSession.Status.IN_PROGRESS
        ).count()
        == 1
    )


@pytest.mark.django_db
class TestEndSessionBillingAndTalkSeconds:
    def setup_method(self):
        self.user_client = APIClient()
        self.provider_client = APIClient()
        self.user = User.objects.create_user(
            email="end_user@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.USER,
            is_email_verified=True,
        )
        self.provider = User.objects.create_user(
            email="end_provider@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.PROVIDER,
            is_email_verified=True,
        )
        self.user_client.force_authenticate(user=self.user)
        self.provider_client.force_authenticate(user=self.provider)

    def _setup_in_progress(self, balance: str, cost: str = "50.00") -> ConsultationSession:
        wallet = Wallet.objects.get(user=self.user)
        wallet.balance = Decimal(balance)
        wallet.save(update_fields=["balance"])

        create_resp = self.user_client.post(
            reverse("consultations:list-create"),
            {"per_minute_cost": cost},
            format="json",
        )
        session_id = create_resp.data["id"]
        self.user_client.post(
            reverse("consultations:assign", kwargs={"pk": session_id}),
            {"provider_id": self.provider.id},
            format="json",
        )
        self.provider_client.post(reverse("consultations:accept", kwargs={"pk": session_id}))
        start_resp = self.user_client.post(
            reverse("consultations:start", kwargs={"pk": session_id})
        )
        assert start_resp.status_code == status.HTTP_200_OK
        return ConsultationSession.objects.get(pk=session_id)

    def test_user_ends_at_120s_without_prior_billing(self):
        session = self._setup_in_progress(balance="500.00", cost="50.00")
        end_time = session.started_at + timedelta(seconds=120)

        with patch("consultations.services.timezone.now", return_value=end_time):
            resp = self.user_client.post(
                reverse("consultations:end", kwargs={"pk": session.id}),
            )

        assert resp.status_code == status.HTTP_200_OK
        session.refresh_from_db()
        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("400.00")
        assert session.billed_minutes == 2
        assert session.total_billed == Decimal("100.00")
        assert session.talk_seconds == 120
        assert session.ended_by == ConsultationSession.EndedBy.USER
        assert session.status == ConsultationSession.Status.COMPLETED
        assert resp.data["talk_seconds"] == 120

        # Calling bill or end again changes nothing
        bill_again = self.user_client.post(
            reverse("consultations:bill", kwargs={"pk": session.id}),
        )
        assert bill_again.status_code == status.HTTP_200_OK
        assert bill_again.data["newly_billed_minutes"] == 0
        end_again = self.user_client.post(
            reverse("consultations:end", kwargs={"pk": session.id}),
        )
        assert end_again.status_code == status.HTTP_400_BAD_REQUEST
        wallet.refresh_from_db()
        session.refresh_from_db()
        assert wallet.balance == Decimal("400.00")
        assert session.billed_minutes == 2
        assert session.ended_by == ConsultationSession.EndedBy.USER

    def test_provider_ends_at_90s_without_prior_billing(self):
        session = self._setup_in_progress(balance="500.00", cost="50.00")
        end_time = session.started_at + timedelta(seconds=90)

        with patch("consultations.services.timezone.now", return_value=end_time):
            resp = self.provider_client.post(
                reverse("consultations:end", kwargs={"pk": session.id}),
            )

        assert resp.status_code == status.HTTP_200_OK
        session.refresh_from_db()
        wallet = Wallet.objects.get(user=self.user)
        assert session.billed_minutes == 2
        assert wallet.balance == Decimal("400.00")
        assert session.ended_by == ConsultationSession.EndedBy.PROVIDER
        assert session.talk_seconds == 90

        # Calling bill or end again changes nothing
        bill_again = self.provider_client.post(
            reverse("consultations:bill", kwargs={"pk": session.id}),
        )
        assert bill_again.status_code == status.HTTP_200_OK
        assert bill_again.data["newly_billed_minutes"] == 0
        end_again = self.provider_client.post(
            reverse("consultations:end", kwargs={"pk": session.id}),
        )
        assert end_again.status_code == status.HTTP_400_BAD_REQUEST
        wallet.refresh_from_db()
        session.refresh_from_db()
        assert wallet.balance == Decimal("400.00")
        assert session.billed_minutes == 2
        assert session.ended_by == ConsultationSession.EndedBy.PROVIDER

    def test_user_ends_at_181s_with_insufficient_balance(self):
        session = self._setup_in_progress(balance="250.00", cost="50.00")
        # Reduce balance to 100.00 after start (since start requires 5x = 250.00)
        wallet = Wallet.objects.get(user=self.user)
        wallet.balance = Decimal("100.00")
        wallet.save(update_fields=["balance"])

        end_time = session.started_at + timedelta(seconds=181)
        with patch("consultations.services.timezone.now", return_value=end_time):
            resp = self.user_client.post(
                reverse("consultations:end", kwargs={"pk": session.id}),
            )

        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["ended_by"] == "system"
        assert resp.data["end_reason"] == "Insufficient Balance"
        session.refresh_from_db()
        wallet.refresh_from_db()
        assert session.billed_minutes == 2
        assert wallet.balance == Decimal("0.00")
        assert session.ended_by == ConsultationSession.EndedBy.SYSTEM
        assert session.end_reason == INSUFFICIENT_BALANCE_REASON
        assert session.talk_seconds == 120
        assert session.ended_at == session.started_at + timedelta(seconds=120)

        # Calling bill or end again changes nothing
        bill_again = self.user_client.post(
            reverse("consultations:bill", kwargs={"pk": session.id}),
        )
        assert bill_again.status_code == status.HTTP_200_OK
        assert bill_again.data["newly_billed_minutes"] == 0
        end_again = self.user_client.post(
            reverse("consultations:end", kwargs={"pk": session.id}),
        )
        assert end_again.status_code == status.HTTP_400_BAD_REQUEST
        wallet.refresh_from_db()
        session.refresh_from_db()
        assert wallet.balance == Decimal("0.00")
        assert session.billed_minutes == 2
        assert session.ended_by == ConsultationSession.EndedBy.SYSTEM
        assert session.end_reason == INSUFFICIENT_BALANCE_REASON

    def test_user_ends_at_90s_bills_partial_minute_by_ceil(self):
        session = self._setup_in_progress(balance="500.00", cost="50.00")
        end_time = session.started_at + timedelta(seconds=90)

        with patch("consultations.services.timezone.now", return_value=end_time):
            resp = self.user_client.post(
                reverse("consultations:end", kwargs={"pk": session.id}),
            )

        assert resp.status_code == status.HTTP_200_OK
        session.refresh_from_db()
        wallet = Wallet.objects.get(user=self.user)
        assert session.billed_minutes == 2
        assert session.total_billed == Decimal("100.00")
        assert session.talk_seconds == 90
        assert wallet.balance == Decimal("400.00")

    def test_end_at_0s_charges_nothing(self):
        session = self._setup_in_progress(balance="500.00", cost="50.00")
        end_time = session.started_at

        with patch("consultations.services.timezone.now", return_value=end_time):
            resp = self.user_client.post(
                reverse("consultations:end", kwargs={"pk": session.id}),
            )

        assert resp.status_code == status.HTTP_200_OK
        session.refresh_from_db()
        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("500.00")
        assert session.billed_minutes == 0
        assert session.total_billed == Decimal("0.00")
        assert session.talk_seconds == 0
        assert session.ended_by == ConsultationSession.EndedBy.USER
        assert session.status == ConsultationSession.Status.COMPLETED


@pytest.mark.django_db
def test_bill_active_session_at_61s_with_balance_50_completes_at_60s():
    user = User.objects.create_user(
        email="bill_61s_user@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.USER,
        is_email_verified=True,
    )
    provider = User.objects.create_user(
        email="bill_61s_provider@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.PROVIDER,
        is_email_verified=True,
    )
    wallet = Wallet.objects.get(user=user)
    wallet.balance = Decimal("50.00")
    wallet.save(update_fields=["balance"])

    started_at = timezone.now()
    session = ConsultationSession.objects.create(
        user=user,
        provider=provider,
        per_minute_cost=Decimal("50.00"),
        status=ConsultationSession.Status.IN_PROGRESS,
        started_at=started_at,
    )

    billed_session, newly_billed = bill_active_session(
        session.id,
        as_of=started_at + timedelta(seconds=61),
    )

    wallet.refresh_from_db()
    assert newly_billed == 1
    assert billed_session.billed_minutes == 1
    assert wallet.balance == Decimal("0.00")
    assert billed_session.status == ConsultationSession.Status.COMPLETED
    assert billed_session.ended_by == ConsultationSession.EndedBy.SYSTEM
    assert billed_session.end_reason == INSUFFICIENT_BALANCE_REASON
    assert billed_session.talk_seconds == 60
    assert billed_session.ended_at == started_at + timedelta(seconds=60)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("elapsed_seconds", "expected_minutes"),
    [
        (0, 0),
        (1, 1),
        (59, 1),
        (60, 1),
        (61, 2),
        (119, 2),
        (120, 2),
        (181, 4),
    ],
)
def test_bill_then_end_matches_end_only_across_elapsed_seconds(
    elapsed_seconds: int, expected_minutes: int
):
    from consultations.services import end_session

    user_a = User.objects.create_user(
        email=f"user_a_{elapsed_seconds}@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.USER,
        is_email_verified=True,
    )
    user_b = User.objects.create_user(
        email=f"user_b_{elapsed_seconds}@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.USER,
        is_email_verified=True,
    )
    provider = User.objects.create_user(
        email=f"provider_{elapsed_seconds}@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.PROVIDER,
        is_email_verified=True,
    )

    wallet_a = Wallet.objects.get(user=user_a)
    wallet_a.balance = Decimal("500.00")
    wallet_a.save(update_fields=["balance"])

    wallet_b = Wallet.objects.get(user=user_b)
    wallet_b.balance = Decimal("500.00")
    wallet_b.save(update_fields=["balance"])

    started_at = timezone.now()
    session_a = ConsultationSession.objects.create(
        user=user_a,
        provider=provider,
        per_minute_cost=Decimal("50.00"),
        status=ConsultationSession.Status.IN_PROGRESS,
        started_at=started_at,
    )
    session_b = ConsultationSession.objects.create(
        user=user_b,
        provider=provider,
        per_minute_cost=Decimal("50.00"),
        status=ConsultationSession.Status.IN_PROGRESS,
        started_at=started_at,
    )

    target_time = started_at + timedelta(seconds=elapsed_seconds)
    with patch("consultations.services.timezone.now", return_value=target_time):
        bill_active_session(session_a.id, as_of=target_time)
        ended_a = end_session(session_a.id, actor=user_a, ended_by=ConsultationSession.EndedBy.USER)
        ended_b = end_session(session_b.id, actor=user_b, ended_by=ConsultationSession.EndedBy.USER)

    wallet_a.refresh_from_db()
    wallet_b.refresh_from_db()

    assert ended_a.billed_minutes == expected_minutes
    assert ended_b.billed_minutes == expected_minutes
    assert wallet_a.balance == wallet_b.balance
    assert wallet_a.balance == Decimal("500.00") - Decimal(expected_minutes) * Decimal("50.00")
    assert ended_a.talk_seconds == elapsed_seconds
    assert ended_b.talk_seconds == elapsed_seconds


@pytest.mark.django_db
class TestSessionAuthorizationStatusCodes:
    def setup_method(self):
        self.owner = User.objects.create_user(
            email="auth_owner@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.USER,
            is_email_verified=True,
        )
        self.other_user = User.objects.create_user(
            email="auth_other_user@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.USER,
            is_email_verified=True,
        )
        self.provider = User.objects.create_user(
            email="auth_provider@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.PROVIDER,
            is_email_verified=True,
        )
        self.other_provider = User.objects.create_user(
            email="auth_other_provider@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.PROVIDER,
            is_email_verified=True,
        )
        self.owner_client = APIClient()
        self.other_user_client = APIClient()
        self.provider_client = APIClient()
        self.other_provider_client = APIClient()
        self.owner_client.force_authenticate(user=self.owner)
        self.other_user_client.force_authenticate(user=self.other_user)
        self.provider_client.force_authenticate(user=self.provider)
        self.other_provider_client.force_authenticate(user=self.other_provider)

        wallet = Wallet.objects.get(user=self.owner)
        wallet.balance = Decimal("500.00")
        wallet.save(update_fields=["balance"])

    def _create_session(
        self, session_status: str, with_provider: bool = True
    ) -> ConsultationSession:
        return ConsultationSession.objects.create(
            user=self.owner,
            provider=self.provider if with_provider else None,
            per_minute_cost=Decimal("50.00"),
            status=session_status,
            started_at=(
                timezone.now() if session_status == ConsultationSession.Status.IN_PROGRESS else None
            ),
        )

    def test_non_participant_user_gets_404_on_all_session_actions(self):
        unassigned = self._create_session(
            ConsultationSession.Status.UNASSIGNED, with_provider=False
        )
        accepted = self._create_session(ConsultationSession.Status.ACCEPTED_BY_PROVIDER)
        in_progress = self._create_session(ConsultationSession.Status.IN_PROGRESS)

        assign_resp = self.other_user_client.post(
            reverse("consultations:assign", kwargs={"pk": unassigned.pk}),
            {"provider_id": self.provider.id},
            format="json",
        )
        assert assign_resp.status_code == status.HTTP_404_NOT_FOUND
        unassigned.refresh_from_db()
        assert unassigned.status == ConsultationSession.Status.UNASSIGNED
        assert unassigned.provider_id is None

        start_resp = self.other_user_client.post(
            reverse("consultations:start", kwargs={"pk": accepted.pk}),
        )
        assert start_resp.status_code == status.HTTP_404_NOT_FOUND
        accepted.refresh_from_db()
        assert accepted.status == ConsultationSession.Status.ACCEPTED_BY_PROVIDER
        assert accepted.started_at is None

        cancel_resp = self.other_user_client.post(
            reverse("consultations:cancel", kwargs={"pk": accepted.pk}),
        )
        assert cancel_resp.status_code == status.HTTP_404_NOT_FOUND
        accepted.refresh_from_db()
        assert accepted.status == ConsultationSession.Status.ACCEPTED_BY_PROVIDER

        end_resp = self.other_user_client.post(
            reverse("consultations:end", kwargs={"pk": in_progress.pk}),
        )
        assert end_resp.status_code == status.HTTP_404_NOT_FOUND
        in_progress.refresh_from_db()
        assert in_progress.status == ConsultationSession.Status.IN_PROGRESS
        assert in_progress.ended_at is None

        bill_resp = self.other_user_client.post(
            reverse("consultations:bill", kwargs={"pk": in_progress.pk}),
        )
        assert bill_resp.status_code == status.HTTP_404_NOT_FOUND
        in_progress.refresh_from_db()
        assert in_progress.billed_minutes == 0
        assert Wallet.objects.get(user=self.owner).balance == Decimal("500.00")

    def test_other_provider_gets_404_on_accept_and_end(self):
        assigned = self._create_session(ConsultationSession.Status.ASSIGNED)
        in_progress = self._create_session(ConsultationSession.Status.IN_PROGRESS)

        accept_resp = self.other_provider_client.post(
            reverse("consultations:accept", kwargs={"pk": assigned.pk}),
        )
        assert accept_resp.status_code == status.HTTP_404_NOT_FOUND
        assigned.refresh_from_db()
        assert assigned.status == ConsultationSession.Status.ASSIGNED

        end_resp = self.other_provider_client.post(
            reverse("consultations:end", kwargs={"pk": in_progress.pk}),
        )
        assert end_resp.status_code == status.HTTP_404_NOT_FOUND
        in_progress.refresh_from_db()
        assert in_progress.status == ConsultationSession.Status.IN_PROGRESS
        assert in_progress.ended_at is None

    def test_participant_wrong_action_returns_403_and_leaves_data_unchanged(self):
        unassigned = self._create_session(
            ConsultationSession.Status.UNASSIGNED, with_provider=False
        )
        assigned = self._create_session(ConsultationSession.Status.ASSIGNED)
        accepted = self._create_session(ConsultationSession.Status.ACCEPTED_BY_PROVIDER)

        assign_by_provider = self.provider_client.post(
            reverse("consultations:assign", kwargs={"pk": unassigned.pk}),
            {"provider_id": self.provider.id},
            format="json",
        )
        assert assign_by_provider.status_code == status.HTTP_403_FORBIDDEN
        unassigned.refresh_from_db()
        assert unassigned.status == ConsultationSession.Status.UNASSIGNED
        assert unassigned.provider_id is None

        start_by_provider = self.provider_client.post(
            reverse("consultations:start", kwargs={"pk": accepted.pk}),
        )
        assert start_by_provider.status_code == status.HTTP_403_FORBIDDEN
        accepted.refresh_from_db()
        assert accepted.status == ConsultationSession.Status.ACCEPTED_BY_PROVIDER
        assert accepted.started_at is None

        accept_by_owner = self.owner_client.post(
            reverse("consultations:accept", kwargs={"pk": assigned.pk}),
        )
        assert accept_by_owner.status_code == status.HTTP_403_FORBIDDEN
        assigned.refresh_from_db()
        assert assigned.status == ConsultationSession.Status.ASSIGNED

    def test_owner_calling_end_before_start_returns_400_and_leaves_data_unchanged(self):
        accepted = self._create_session(ConsultationSession.Status.ACCEPTED_BY_PROVIDER)

        resp = self.owner_client.post(
            reverse("consultations:end", kwargs={"pk": accepted.pk}),
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        accepted.refresh_from_db()
        assert accepted.status == ConsultationSession.Status.ACCEPTED_BY_PROVIDER
        assert accepted.ended_at is None
        assert Wallet.objects.get(user=self.owner).balance == Decimal("500.00")

    def test_service_permission_error_precedes_invalid_transition_error(self):
        completed = self._create_session(ConsultationSession.Status.COMPLETED)

        with pytest.raises(PermissionDeniedError):
            assign_session(completed.pk, acting_user=self.other_user, provider=self.provider)
        with pytest.raises(PermissionDeniedError):
            accept_session(completed.pk, provider=self.other_provider)
        with pytest.raises(PermissionDeniedError):
            start_session(completed.pk, acting_user=self.other_user)
        with pytest.raises(PermissionDeniedError):
            end_session(
                completed.pk,
                actor=self.other_user,
                ended_by=ConsultationSession.EndedBy.USER,
            )
        with pytest.raises(PermissionDeniedError):
            cancel_session(completed.pk, acting_user=self.other_user)


@pytest.mark.django_db
def test_charge_unbilled_minutes_reconciles_existing_billing_record():
    user = User.objects.create_user(
        email="ledger_sync_user@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.USER,
        is_email_verified=True,
    )
    provider = User.objects.create_user(
        email="ledger_sync_provider@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.PROVIDER,
        is_email_verified=True,
    )
    wallet = Wallet.objects.get(user=user)
    wallet.balance = Decimal("200.00")
    wallet.save(update_fields=["balance"])

    started_at = timezone.now()
    session = ConsultationSession.objects.create(
        user=user,
        provider=provider,
        per_minute_cost=Decimal("50.00"),
        status=ConsultationSession.Status.IN_PROGRESS,
        started_at=started_at,
        billed_minutes=0,
        total_billed=Decimal("0.00"),
    )
    # Simulate an existing ledger record for minute 1 while session counters lag behind.
    BillingRecord.objects.create(
        session=session,
        minute_number=1,
        amount=Decimal("50.00"),
    )

    billed_session, newly_billed = bill_active_session(
        session.id,
        as_of=started_at + timedelta(seconds=90),
    )

    wallet.refresh_from_db()
    assert newly_billed == 1
    assert billed_session.billed_minutes == 2
    assert billed_session.total_billed == Decimal("100.00")
    # Wallet is only debited once (for minute 2); minute 1 already had a BillingRecord.
    assert wallet.balance == Decimal("150.00")
    assert BillingRecord.objects.filter(session=session).count() == 2
