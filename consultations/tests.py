from decimal import Decimal

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from consultations.models import ConsultationSession
from wallet.models import Wallet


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
