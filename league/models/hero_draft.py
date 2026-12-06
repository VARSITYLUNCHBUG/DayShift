"""Who drafts heroes for a team: a teammate asks, and the captain decides."""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from league.models.matches import Team


class HeroRequestStatus(models.TextChoices):
    PENDING = "pending", "Waiting for the captain"
    APPROVED = "approved", "Approved"
    DECLINED = "declined", "Declined"
    # The hero draft started, or the player left the team, before the captain answered.
    LAPSED = "lapsed", "Lapsed"
    # Approved, then the captain took the hero draft back or gave it to someone else.
    REVOKED = "revoked", "Taken back"


class HeroCaptainRequest(models.Model):
    """A teammate's Ask to draft heroes, and what the captain made of it. One open request per
    player, and a declined player can't ask again in that match."""

    match = models.ForeignKey(
        "league.Match", on_delete=models.CASCADE, related_name="hero_requests"
    )
    team = models.CharField(max_length=1, choices=Team.choices)
    player = models.ForeignKey("league.Player", on_delete=models.CASCADE, related_name="+")
    status = models.CharField(
        max_length=8, choices=HeroRequestStatus.choices, default=HeroRequestStatus.PENDING
    )
    created_at = models.DateTimeField()
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "hero_captain_requests"
        ordering = ("match", "created_at", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("match", "player"),
                condition=Q(status="pending"),
                name="uniq_pending_hero_request",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.player_id} asks to draft heroes in {self.match_id} ({self.status})"
