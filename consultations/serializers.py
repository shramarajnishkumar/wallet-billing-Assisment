from decimal import Decimal

from rest_framework import serializers

from consultations.models import ConsultationSession


class SessionCreateSerializer(serializers.Serializer):
    """Validate payload to create a consultation session."""

    per_minute_cost = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )


class SessionAssignSerializer(serializers.Serializer):
    """Validate provider assignment payload."""

    provider_id = serializers.IntegerField(min_value=1)


class ConsultationSessionSerializer(serializers.ModelSerializer):
    """Read-only representation of a consultation session."""

    class Meta:
        model = ConsultationSession
        fields = (
            "id",
            "user",
            "provider",
            "status",
            "per_minute_cost",
            "started_at",
            "ended_at",
            "talk_seconds",
            "billed_minutes",
            "total_billed",
            "ended_by",
            "end_reason",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields
