"""Hero wishes: the heroes each player would like to play in their match, ranked.

On Discord they're relayed to whoever drafts heroes for the team (league/services/hero_draft.py).
"""

from __future__ import annotations

from django.db import models

WISHES_PER_PLAYER = 3


class HeroWish(models.Model):
    """A hero a player wants to play in this match, ranked 1 (best) to 3. Only the player's
    captain and teammates see them."""

    match = models.ForeignKey("league.Match", on_delete=models.CASCADE, related_name="wishes")
    player = models.ForeignKey("league.Player", on_delete=models.CASCADE, related_name="wishes")
    champion = models.ForeignKey("league.Champion", on_delete=models.CASCADE, related_name="+")
    rank = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "hero_wishes"
        ordering = ("match", "player", "rank")
        constraints = [
            models.UniqueConstraint(fields=("match", "player", "rank"), name="uniq_wish_rank"),
            models.UniqueConstraint(
                fields=("match", "player", "champion"), name="uniq_wish_champion"
            ),
            models.CheckConstraint(
                condition=models.Q(rank__gte=1, rank__lte=WISHES_PER_PLAYER),
                name="wish_rank_range",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.player_id} wants {self.champion_id} ({self.rank})"
