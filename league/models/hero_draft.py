"""Who drafts heroes for a team: a teammate asks, and the team's leader decides."""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from league.models.matches import Team


class HeroRequestStatus(models.TextChoices):
    PENDING = "pending", "Waiting for the team's leader"
    APPROVED = "approved", "Approved"
    DECLINED = "declined", "Declined"
    # The hero draft started, or the player left the team, before the captain answered.
    LAPSED = "lapsed", "Lapsed"
    # Approved, then the captain took the hero draft back or gave it to someone else.
    REVOKED = "revoked", "Taken back"


class HeroCaptainRequest(models.Model):
    """A teammate's Ask to draft heroes, and what the team's leader made of it. One open request
    per player, and a declined player can't ask again in that match."""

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
    # The captain's DM carrying Accept and Decline, so an answer can edit it.
    dm_message_id = models.BigIntegerField(null=True, blank=True)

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


class HeroPreference(models.Model):
    """One player's free-form hero preference for a match, sent privately to whoever drafts their
    team's heroes. `text` is empty until they answer the DM."""

    match = models.ForeignKey(
        "league.Match", on_delete=models.CASCADE, related_name="hero_preferences"
    )
    player = models.ForeignKey("league.Player", on_delete=models.CASCADE, related_name="+")
    text = models.TextField(blank=True)
    requested_at = models.DateTimeField()
    submitted_at = models.DateTimeField(null=True, blank=True)
    # The request DM, so its message can be edited into the player's answer.
    dm_message_id = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hero_preferences"
        ordering = ("match", "player")
        constraints = [
            models.UniqueConstraint(fields=("match", "player"), name="uniq_hero_preference"),
        ]

    def __str__(self) -> str:
        return f"{self.player_id}'s hero preference in {self.match_id}"
