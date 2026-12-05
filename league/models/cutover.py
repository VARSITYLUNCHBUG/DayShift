"""The rating cutover: from NeatQueue elo to OpenSkill alone, with starting ratings computed from
each player's public match stats (league/services/cutover.py)."""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from league.domain.cutover_formula import DEFAULT_WEIGHTS


class CutoverState(models.TextChoices):
    # Fetching every linked player's stats from deadlock-api.
    COLLECTING = "collecting", "Fetching stats"
    # Every player is fetched or settled: the preview is complete, waiting for the owner.
    READY = "ready", "Ready to confirm"
    CONFIRMED = "confirmed", "Cut over"
    CANCELLED = "cancelled", "Cancelled"


OPEN_STATES = (CutoverState.COLLECTING, CutoverState.READY)


class RatingCutover(models.Model):
    """One server's cutover, from the link deadline until the owner confirms it. The formula's
    weights live here, so a preview can be recomputed without fetching again."""

    community = models.ForeignKey(
        "league.Community", on_delete=models.CASCADE, related_name="cutovers"
    )
    deadline = models.DateTimeField(help_text="The Steam link deadline this cutover started at.")
    state = models.CharField(
        max_length=12, choices=CutoverState.choices, default=CutoverState.COLLECTING
    )
    window_days = models.PositiveSmallIntegerField(
        default=90, help_text="Days of public matches before the deadline the stats cover."
    )
    min_matches = models.PositiveSmallIntegerField(
        default=20, help_text="Fewer matches than this, and a player starts at the default."
    )
    spread = models.FloatField(
        default=3.0,
        help_text="Skill points per standard deviation of the score: how far apart the best and "
        "the rest start. 0 starts everyone at the default.",
    )
    weight_win_rate = models.FloatField(default=DEFAULT_WEIGHTS["win_rate"])
    weight_kda = models.FloatField(default=DEFAULT_WEIGHTS["kda"])
    weight_damage = models.FloatField(default=DEFAULT_WEIGHTS["damage"])
    weight_souls = models.FloatField(default=DEFAULT_WEIGHTS["souls"])
    weight_objectives = models.FloatField(default=DEFAULT_WEIGHTS["objectives"])
    created_at = models.DateTimeField()
    computed_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    # The season the cutover opened: everyone's seeded rating lives there.
    season = models.ForeignKey(
        "league.Season", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        db_table = "rating_cutovers"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("community",),
                condition=Q(state__in=("collecting", "ready")),
                name="uniq_open_cutover",
            ),
        ]

    def __str__(self) -> str:
        return f"Cutover for {self.community} ({self.get_state_display()})"

    @property
    def weights(self) -> dict[str, float]:
        return {
            "win_rate": self.weight_win_rate,
            "kda": self.weight_kda,
            "damage": self.weight_damage,
            "souls": self.weight_souls,
            "objectives": self.weight_objectives,
        }


class EntryStatus(models.TextChoices):
    PENDING = "pending", "Waiting for stats"
    FETCHED = "fetched", "Seeded from stats"
    TOO_FEW = "too_few", "Too few matches: default"
    NO_DATA = "no_data", "No stats: default"
    NO_LINK = "no_link", "No Steam link: default"
    PROTECTED = "protected", "Stats hidden by the player: default"
    FAILED = "failed", "Couldn't fetch: default"


class CutoverEntry(models.Model):
    """One player in a cutover: the account their stats came from (the first they linked, as it
    was at the deadline), the stats, and the starting rating they give."""

    cutover = models.ForeignKey(RatingCutover, on_delete=models.CASCADE, related_name="entries")
    player = models.ForeignKey("league.Player", on_delete=models.PROTECT, related_name="+")
    account_id = models.BigIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=10, choices=EntryStatus.choices, default=EntryStatus.PENDING
    )
    stats = models.JSONField(default=dict, blank=True)
    score = models.FloatField(null=True, blank=True)
    mu = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    sigma = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)

    class Meta:
        db_table = "rating_cutover_entries"
        ordering = ("cutover", "player_id")
        constraints = [
            models.UniqueConstraint(fields=("cutover", "player"), name="uniq_cutover_player"),
        ]

    def __str__(self) -> str:
        # Blank on purpose: the preview table names the player in its own column, and the admin
        # prints this above every row of it.
        return ""
