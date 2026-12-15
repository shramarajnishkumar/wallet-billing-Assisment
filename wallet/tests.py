import hashlib
import hmac
import json
import threading
from decimal import Decimal

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import OperationalError, connection
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import User
from wallet.models import RechargeTransaction, Wallet, WalletTransaction
from wallet.services import (
    InsufficientBalanceError,
    WalletError,
    debit_wallet,
    process_recharge_callback,
)


def sign_webhook_payload(payload: dict) -> tuple[bytes, str]:
    """Serialize payload to JSON bytes and compute its HMAC-SHA256 hex signature."""
    raw_body = json.dumps(payload).encode("utf-8")
    signature = hmac.new(
        settings.WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return raw_body, signature


def post_signed_callback(client: APIClient, payload: dict, signature: str | None = None):
    """POST a JSON payload to the recharge callback endpoint with an X-Signature header."""
    raw_body, valid_sig = sign_webhook_payload(payload)
    sig = valid_sig if signature is None else signature
    return client.post(
        reverse("wallet:recharge-callback"),
        data=raw_body,
        content_type="application/json",
        headers={"X-Signature": sig},
    )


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

        payload = {"reference": reference, "status": "success"}
        gateway_client = APIClient()

        first_cb = post_signed_callback(gateway_client, payload)
        assert first_cb.status_code == status.HTTP_200_OK
        assert first_cb.data["credited"] is True

        # Second identical callback must be idempotent
        second_cb = post_signed_callback(gateway_client, payload)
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
        gateway_client = APIClient()

        fail_resp = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "failed"},
        )
        assert fail_resp.status_code == status.HTTP_200_OK
        assert fail_resp.data["credited"] is False

        retry_success = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "success"},
        )
        assert retry_success.status_code == status.HTTP_400_BAD_REQUEST

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")

    def test_callback_without_signature_returns_403_and_leaves_wallet_unchanged(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "200.00"},
            format="json",
        )
        reference = init_resp.data["reference"]

        gateway_client = APIClient()
        resp = gateway_client.post(
            reverse("wallet:recharge-callback"),
            {"reference": reference, "status": "success"},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert resp.data == {"detail": "Invalid signature."}

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")

        assert RechargeTransaction.objects.get(reference=reference).status == (
            RechargeTransaction.Status.PENDING
        )

    def test_callback_with_wrong_signature_returns_403_and_leaves_wallet_unchanged(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "200.00"},
            format="json",
        )
        reference = init_resp.data["reference"]

        gateway_client = APIClient()
        resp = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "success"},
            signature="wrong-signature",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert resp.data == {"detail": "Invalid signature."}

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")

        assert RechargeTransaction.objects.get(reference=reference).status == (
            RechargeTransaction.Status.PENDING
        )

    def test_callback_with_valid_signature_credits_wallet_once(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "250.00"},
            format="json",
        )
        reference = init_resp.data["reference"]

        gateway_client = APIClient()
        resp = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "success"},
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["credited"] is True

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("250.00")

    def test_authenticated_user_cannot_self_credit_without_signature(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "300.00"},
            format="json",
        )
        reference = init_resp.data["reference"]

        resp = self.client.post(
            reverse("wallet:recharge-callback"),
            {"reference": reference, "status": "success"},
            format="json",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert resp.data == {"detail": "Invalid signature."}

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")

    def test_callback_failed_status_with_valid_signature_does_not_credit(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "150.00"},
            format="json",
        )
        reference = init_resp.data["reference"]

        gateway_client = APIClient()
        resp = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "failed"},
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["credited"] is False

        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")

        assert RechargeTransaction.objects.get(reference=reference).status == (
            RechargeTransaction.Status.FAILED
        )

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

    def test_wallet_transaction_ledger_records_credits_and_debits(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "300.00"},
            format="json",
        )
        reference = init_resp.data["reference"]
        post_signed_callback(
            self.client,
            {"reference": reference, "status": "success"},
        )
        # Duplicate callback must not create a second ledger entry.
        post_signed_callback(
            self.client,
            {"reference": reference, "status": "success"},
        )

        debit_wallet(self.user, Decimal("75.00"), reference="manual:test")

        wallet = Wallet.objects.get(user=self.user)
        txs = list(WalletTransaction.objects.filter(wallet=wallet).order_by("id"))
        assert len(txs) == 2

        assert txs[0].tx_type == WalletTransaction.TxType.CREDIT
        assert txs[0].amount == Decimal("300.00")
        assert txs[0].balance_after == Decimal("300.00")
        assert txs[0].reference == f"recharge:{reference}"

        assert txs[1].tx_type == WalletTransaction.TxType.DEBIT
        assert txs[1].amount == Decimal("75.00")
        assert txs[1].balance_after == Decimal("225.00")
        assert txs[1].reference == "manual:test"

    def test_failed_callback_after_success_is_rejected(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "100.00"},
            format="json",
        )
        reference = init_resp.data["reference"]
        gateway_client = APIClient()

        ok_resp = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "success"},
        )
        assert ok_resp.status_code == status.HTTP_200_OK

        conflict_resp = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "failed"},
        )
        assert conflict_resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_callback_amount_mismatch_is_rejected(self):
        init_resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "300.00"},
            format="json",
        )
        reference = init_resp.data["reference"]
        gateway_client = APIClient()

        resp = post_signed_callback(
            gateway_client,
            {"reference": reference, "status": "success", "amount": "10.00"},
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        wallet = Wallet.objects.get(user=self.user)
        assert wallet.balance == Decimal("0.00")

    def test_rejects_huge_recharge_amount(self):
        resp = self.client.post(
            reverse("wallet:recharge-initiate"),
            {"amount": "9999999999.99"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_recharge_initiate_is_rate_limited(self):
        cache.clear()
        try:
            url = reverse("wallet:recharge-initiate")
            statuses = [
                self.client.post(url, {"amount": "10.00"}, format="json").status_code
                for _ in range(21)
            ]
            assert status.HTTP_429_TOO_MANY_REQUESTS in statuses
        finally:
            cache.clear()


@pytest.mark.django_db(transaction=True)
def test_concurrent_recharge_callbacks_credit_wallet_only_once():
    user = User.objects.create_user(
        email="concurrent_cb_user@example.com",
        password="StrongPassword123!",  # pragma: allowlist secret
        role=User.Role.USER,
        is_email_verified=True,
    )
    tx = RechargeTransaction.objects.create(user=user, amount=Decimal("250.00"))

    barrier = threading.Barrier(2)
    credited_flags: list[bool] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            barrier.wait()
            _, credited_now = process_recharge_callback(
                reference=str(tx.reference),
                callback_status=RechargeTransaction.Status.SUCCESS,
            )
            with lock:
                credited_flags.append(credited_now)
        except Exception as exc:
            with lock:
                errors.append(exc)
        finally:
            connection.close()

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    if connection.vendor == "postgresql":
        assert errors == []
        assert sorted(credited_flags) == [False, True]
    else:
        assert all(isinstance(err, OperationalError) for err in errors)
        assert credited_flags.count(True) in (0, 1)
        if credited_flags.count(True) == 0:
            # Both threads hit SQLite's database-level lock; a clean retry credits once.
            _, retry_credited = process_recharge_callback(
                reference=str(tx.reference),
                callback_status=RechargeTransaction.Status.SUCCESS,
            )
            assert retry_credited is True
        # Any subsequent retry is a safe no-op.
        _, noop_credited = process_recharge_callback(
            reference=str(tx.reference),
            callback_status=RechargeTransaction.Status.SUCCESS,
        )
        assert noop_credited is False

    wallet = Wallet.objects.get(user=user)
    assert wallet.balance == Decimal("250.00")
    assert WalletTransaction.objects.filter(wallet=wallet).count() == 1
    tx.refresh_from_db()
    assert tx.status == RechargeTransaction.Status.SUCCESS
