"""A player asking an elected captain to hand over the captaincy at check-in."""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from league.models.matches import Team


class CaptainRequestStatus(models.TextChoices):
    PENDING = "pending", "Waiting for the captain"
    APPROVED = "approved", "Approved"
    DECLINED = "declined", "Declined"
    # The player draft started before the captain answered.
    LAPSED = "lapsed", "Lapsed"


class CaptainRequest(models.Model):
    """One player asking one elected captain for the captaincy. A player can have one open request
    per match. Accepting replaces the captain with the player who asked."""

    match = models.ForeignKey(
        "league.Match", on_delete=models.CASCADE, related_name="captain_requests"
    )
    requester = models.ForeignKey("league.Player", on_delete=models.CASCADE, related_name="+")
    target = models.ForeignKey("league.Player", on_delete=models.CASCADE, related_name="+")
    team = models.CharField(max_length=1, choices=Team.choices)
    status = models.CharField(
        max_length=8,
        choices=CaptainRequestStatus.choices,
        default=CaptainRequestStatus.PENDING,
    )
    created_at = models.DateTimeField()
    decided_at = models.DateTimeField(null=True, blank=True)
    # The captain's DM carrying Accept and Decline, so an answer can edit it.
    dm_message_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        db_table = "captain_requests"
        ordering = ("match", "created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("match", "requester"),
                condition=Q(status="pending"),
                name="uniq_pending_captain_request",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.requester_id} asks {self.target_id} to captain in "
            f"{self.match_id} ({self.status})"
        )
