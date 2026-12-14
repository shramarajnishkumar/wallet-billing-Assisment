from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q


class ConsultationSession(models.Model):
    """Paid 1:1 consultation session with a strict lifecycle state machine."""

    class Status(models.TextChoices):
        UNASSIGNED = "unassigned", "Unassigned"
        ASSIGNED = "assigned", "Assigned"
        ACCEPTED_BY_PROVIDER = "accepted_by_provider", "Accepted by Provider"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    class EndedBy(models.TextChoices):
        USER = "user", "User"
        PROVIDER = "provider", "Provider"
        SYSTEM = "system", "System"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="consultation_sessions",
    )
    provider = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="provider_sessions",
    )
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.UNASSIGNED,
    )
    per_minute_cost = models.DecimalField(max_digits=10, decimal_places=2)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    billed_minutes = models.PositiveIntegerField(default=0)
    total_billed = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    ended_by = models.CharField(
        max_length=16,
        choices=EndedBy.choices,
        null=True,
        blank=True,
    )
    end_reason = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(per_minute_cost__gt=Decimal("0.00")),
                name="session_per_minute_cost_positive",
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(status="in_progress"),
                name="one_active_session_per_user",
            ),
        ]

    def __str__(self) -> str:
        return f"Session({self.id}: {self.status})"
