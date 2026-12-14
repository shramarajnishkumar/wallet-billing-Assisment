from decimal import Decimal

from rest_framework import serializers

from wallet.models import RechargeTransaction, Wallet


class WalletSerializer(serializers.ModelSerializer):
    """Read-only representation of a user's wallet."""

    class Meta:
        model = Wallet
        fields = ("id", "balance", "updated_at")
        read_only_fields = fields


class RechargeInitiateSerializer(serializers.Serializer):
    """Validate incoming mock recharge initiation payload."""

    amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )


class RechargeTransactionSerializer(serializers.ModelSerializer):
    """Expose recharge transaction tracking details."""

    class Meta:
        model = RechargeTransaction
        fields = ("id", "amount", "reference", "status", "created_at", "updated_at")
        read_only_fields = fields


class RechargeCallbackSerializer(serializers.Serializer):
    """Validate mock recharge webhook payload."""

    reference = serializers.CharField(max_length=64)
    status = serializers.ChoiceField(
        choices=[
            RechargeTransaction.Status.SUCCESS,
            RechargeTransaction.Status.FAILED,
        ]
    )
