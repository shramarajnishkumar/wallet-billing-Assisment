from decimal import Decimal

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from wallet.models import RechargeTransaction, Wallet
from wallet.services import InsufficientBalanceError, WalletError, debit_wallet


@pytest.mark.django_db
class TestWalletAndMockRecharge:
    def setup_method(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="customer@example.com",
            password="StrongPassword123!",  # pragma: allowlist secret
            role=User.Role.USER,
            is_email_verified=True,
        )
        self.client.force_authenticate(user=self.user)

    def test_wallet_auto_created_with_zero_balance(self):
        resp = self.client.get(reverse("wallet:detail"))
        assert resp.status_code == status.HTTP_200_OK
        assert Decimal(resp.data["balance"]) == Decimal("0.00")

    def test_duplicate_recharge_callback_credits_wallet_only_once(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "500.00"},
            format="json",
        )
        assert init_resp.status_code == status.HTTP_201_CREATED
        reference = init_resp.data["reference"]
        assert init_resp.data["status"] == RechargeTransaction.Status.PENDING

        callback_url = reverse("wallet:recharge-callback")

        first_cb = self.client.post(
            callback_url,
            {"reference": reference, "status": "success"},
            format="json",
        )
        assert first_cb.status_code == status.HTTP_200_OK
        assert first_cb.data["credited"] is True

        # Second identical callback must be idempotent
        second_cb = self.client.post(
            callback_url,
            {"reference": reference, "status": "success"},
            format="json",
        )
        assert second_cb.status_code == status.HTTP_200_OK
        assert second_cb.data["credited"] is False

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("500.00")

    def test_failed_recharge_cannot_later_succeed(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "100.00"},
            format="json",
        )
        reference = init_resp.data["reference"]
        callback_url = reverse("wallet:recharge-callback")

        fail_resp = self.client.post(
            callback_url,
            {"reference": reference, "status": "failed"},
            format="json",
        )
        assert fail_resp.status_code == status.HTTP_200_OK
        assert fail_resp.data["credited"] is False

        retry_success = self.client.post(
            callback_url,
            {"reference": reference, "status": "success"},
            format="json",
        )
        assert retry_success.status_code == status.HTTP_400_BAD_REQUEST

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")

    def test_rejects_non_positive_recharge_amount(self):
        resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "-50.00"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_debit_wallet_never_goes_negative(self):
        with pytest.raises(InsufficientBalanceError):
            debit_wallet(self.user, Decimal("50.00"))

        with pytest.raises(WalletError):
            debit_wallet(self.user, Decimal("0.00"))

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")
