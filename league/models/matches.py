from __future__ import annotations

from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Q

from league.domain.engine import TIMED, can_transition
from league.domain.engine import Status as S
from league.domain.errors import InvalidAction, StaleAction
from league.domain.mode_schema import DraftMode, parse_mode

if TYPE_CHECKING:
    from league.models.players import Player


class Team(models.TextChoices):
    A = "A", "Team A"
    B = "B", "Team B"


class MatchStatus(models.TextChoices):
    READY_CHECK = S.READY_CHECK, "Ready check"
    CAPTAIN_PHASE = S.CAPTAIN_PHASE, "Captain vote"
    CAPTAIN_CHECKIN = S.CAPTAIN_CHECKIN, "Captain check-in"
    PLAYER_DRAFT = S.PLAYER_DRAFT, "Player draft"
    COINFLIP = S.COINFLIP, "Captain coinflip"
    TEAM_CONFIRM = S.TEAM_CONFIRM, "Captains confirm teams"
    CHAMPION_DRAFT = S.CHAMPION_DRAFT, "Champion draft"
    LOBBY_CODE = S.LOBBY_CODE, "Lobby code"
    IN_PROGRESS = S.IN_PROGRESS, "In progress"
    AWAITING_CONFIRMATION = S.AWAITING_CONFIRMATION, "Awaiting confirmation"
    DISPUTED = S.DISPUTED, "Disputed"
    COMPLETED = S.COMPLETED, "Completed"
    VOIDED = S.VOIDED, "Voided"
    CAPTAIN_CLAIM = S.CAPTAIN_CLAIM, "Scrim: claiming sides"
    READY_TO_DRAFT = S.READY_TO_DRAFT, "Scrim: ready to draft"
    DRAFTED = S.DRAFTED, "Scrim: drafted"


class MatchKind(models.TextChoices):
    RANKED = "ranked", "Ranked"
    # /startdraft and /captains_coinflip: the champion draft only, in a public channel, unrated.
    SCRIM = "scrim", "Scrim"


class Source(models.TextChoices):
    USER = "user", "User"
    TIMEOUT = "timeout", "Timeout"
    STAFF = "staff", "Staff"
    SYSTEM = "system", "System"


class MatchQuerySet(models.QuerySet["Match"]):
    def timed(self) -> MatchQuerySet:
        """Matches in a phase with a clock: the ones the deadline loop has to keep moving."""
        return self.filter(status__in=TIMED)

    def overdue(self, before: datetime) -> MatchQuerySet:
        """Timed matches whose deadline passed before `before` without firing."""
        return self.timed().filter(deadline_at__lt=before)

    def lock(self, match_id: int) -> Match:
        """Take the row lock every state change goes through. Call inside transaction.atomic()."""
        match = (
            self.select_for_update(of=("self",))
            .select_related("mode_version", "season", "community")
            .filter(pk=match_id)
            .first()
        )
        if match is None:
            raise StaleAction("That match no longer exists.")
        return match


class Match(models.Model):
    community = models.ForeignKey("league.Community", on_delete=models.PROTECT, related_name="+")
    season = models.ForeignKey("league.Season", on_delete=models.PROTECT, related_name="matches")
    mode_version = models.ForeignKey(
        "league.DraftModeVersion", on_delete=models.PROTECT, related_name="+"
    )
    status = models.CharField(max_length=24, choices=MatchStatus.choices)
    kind = models.CharField(max_length=8, choices=MatchKind.choices, default=MatchKind.RANKED)
    # A scrim runs in the public channel it was started in. Never one of the match's own
    # resources, so nothing ever deletes it.
    host_channel_id = models.BigIntegerField(null=True, blank=True)
    # Whether the bot can use custom hero emojis there (Use External Emojis).
    custom_emojis = models.BooleanField(default=True)
    started_by = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    # A restart: the match this one took over from, keeping its channels and players.
    restarted_from = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="restarted_as"
    )
    version = models.PositiveIntegerField(default=0)
    step_index = models.PositiveSmallIntegerField(default=0)
    deadline_at = models.DateTimeField(null=True, blank=True)
    rng_seed = models.BigIntegerField()
    champion_pool = ArrayField(models.PositiveIntegerField(), default=list)
    player_first_pick = models.CharField(max_length=1, choices=Team.choices, blank=True)
    champion_first_pick = models.CharField(max_length=1, choices=Team.choices, blank=True)
    hidden_king_team = models.CharField(max_length=1, choices=Team.choices, blank=True)
    # The captain coinflip after the player draft: its winner's team, then each captain's choice.
    coinflip_winner = models.CharField(max_length=1, choices=Team.choices, blank=True)
    coinflip_winner_choice = models.CharField(max_length=12, blank=True)
    coinflip_loser_choice = models.CharField(max_length=12, blank=True)
    # Hero draft captains (the Hero draft captains runtime setting), read once when the player
    # draft ends. A teammate the captain approved bans and picks heroes for their team instead of
    # the captain. Empty: the captain does. Only ever read through `hero_drafter_of`.
    hero_draft_captains = models.BooleanField(default=False)
    hero_captain_a = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    hero_captain_b = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    lobby_code = models.CharField(max_length=32, blank=True)
    lobby_code_host = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    lobby_code_attempts = models.PositiveSmallIntegerField(default=0)
    # A lobby deadlock-api created for us. Its bot hosts it, and leaves 15 minutes after creating.
    api_party_id = models.CharField(max_length=32, blank=True)
    api_lobby_created_at = models.DateTimeField(null=True, blank=True)
    api_started_at = models.DateTimeField(null=True, blank=True)
    # deadlock-api couldn't make the lobby (or didn't in time), so the host enters a code.
    api_lobby_failed = models.BooleanField(default=False)
    # Deadlock's own match ID, from the API lobby, a report or the scoreboard.
    deadlock_match_id = models.BigIntegerField(null=True, blank=True)
    winner = models.CharField(max_length=1, choices=Team.choices, blank=True)
    # While a sub slot is open the timer stops: this holds what was left, and deadline_at is null.
    held_seconds = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField()
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    objects = MatchQuerySet.as_manager()

    class Meta:
        db_table = "matches"
        verbose_name_plural = "matches"
        ordering = ("-id",)
        indexes = [
            models.Index(
                fields=("deadline_at",),
                condition=Q(deadline_at__isnull=False),
                name="match_deadline_idx",
            ),
            models.Index(fields=("community", "status"), name="match_community_status_idx"),
            models.Index(fields=("season", "ended_at", "id"), name="match_season_timeline_idx"),
        ]
        constraints = [
            # One live scrim per channel. Also the index chat lookups use.
            models.UniqueConstraint(
                fields=("host_channel_id",),
                condition=Q(
                    kind="scrim",
                    status__in=("captain_claim", "coinflip", "ready_to_draft", "champion_draft"),
                ),
                name="uniq_live_scrim_per_channel",
            ),
        ]

    def __str__(self) -> str:
        return f"Match #{self.pk} ({self.status})"

    @cached_property
    def mode(self) -> DraftMode:
        """The draft mode this match runs: the version it was created with, which never changes."""
        return parse_mode(self.mode_version.body)

    @property
    def on_hold(self) -> bool:
        """A sub slot is open, so the match's timer is parked and its actions wait."""
        return self.held_seconds is not None

    def require_not_on_hold(self) -> None:
        if self.on_hold:
            raise InvalidAction("The match is paused until the sub arrives.")

    def record_transition(
        self,
        target: str,
        *,
        source: str,
        at: datetime,
        actor: Player | None = None,
        deadline_at: datetime | None = None,
    ) -> None:
        """Move this (locked) match to `target`, if its kind allows that move, and log it.

        Saving is the caller's, with `save_transition`, alongside whatever else changed.
        """
        if not can_transition(self.status, target, self.kind):
            raise StaleAction("This match has already moved on.")
        MatchTransition.objects.create(
            match=self, from_status=self.status, to_status=target, source=source, actor=actor,
            created_at=at,
        )  # fmt: skip
        self.status = target
        self.deadline_at = deadline_at
        self.version += 1

    def save_transition(self, *extra_fields: str) -> None:
        """Persist a transition and any fields changed alongside it."""
        self.save(update_fields=["status", "deadline_at", "version", *extra_fields])

    def bump(self, *fields: str) -> None:
        """Save changes to a locked match that stay within its current status."""
        self.version += 1
        self.save(update_fields=[*fields, "version"])

    def captain_of(self, team: str) -> MatchParticipant:
        return self.participants.select_related("player").get(
            team=team, is_captain=True, removed_reason=""
        )

    def hero_captain_id(self, team: str) -> int | None:
        """The approved hero captain for `team`, as stored. Use `hero_drafter_of` to act on it."""
        return self.hero_captain_a_id if team == "A" else self.hero_captain_b_id

    def set_hero_captain(self, team: str, player_id: int | None) -> str:
        """Point `team`'s hero draft at a teammate, or back at the captain (None). Returns the
        field changed, for `bump`."""
        field = "hero_captain_a" if team == "A" else "hero_captain_b"
        setattr(self, f"{field}_id", player_id)
        return field

    def hero_drafter_of(self, team: str) -> Player:
        """Who bans and picks heroes for `team`: the approved hero captain while they're still
        active on that team, otherwise the captain. Swaps, subs and removals need no clean-up to
        stay right, as a hero captain who has left the team simply stops counting."""
        hero_id = self.hero_captain_id(team) if self.hero_draft_captains else None
        if hero_id is not None:
            seat = (
                self.participants.select_related("player")
                .filter(player_id=hero_id, team=team, is_active=True, removed_reason="")
                .first()
            )
            if seat is not None:
                return seat.player
        return self.captain_of(team).player

    def is_team_leader(self, team: str, player_id: int, *, include_finished: bool = False) -> bool:
        """Whether this player is one of `team`'s leaders: its captain, or the teammate the
        captain handed the hero draft to. An accepted hero drafter is a pseudo captain for every
        other captain duty too. `include_finished` keeps a drafter able to confirm a result after
        the game has taken everyone off active duty."""
        if not team:
            return False
        rows = self.participants.filter(team=team, removed_reason="")
        # A scrim's captains are never active: they can queue for a ranked match meanwhile.
        if not include_finished and self.kind != MatchKind.SCRIM:
            rows = rows.filter(is_active=True)
        if rows.filter(player_id=player_id, is_captain=True).exists():
            return True
        hero_id = self.hero_captain_id(team) if self.hero_draft_captains else None
        return hero_id == player_id and rows.filter(player_id=player_id).exists()

    def leaders_of(self, team: str, *, include_finished: bool = False) -> list[MatchParticipant]:
        """The team's captain and any accepted hero drafter, in that order and without repeats."""
        rows = self.participants.filter(team=team, removed_reason="").select_related("player")
        if not include_finished and self.kind != MatchKind.SCRIM:
            rows = rows.filter(is_active=True)
        leaders = list(rows.filter(is_captain=True))
        hero_id = self.hero_captain_id(team) if self.hero_draft_captains else None
        if hero_id is not None and all(row.player_id != hero_id for row in leaders):
            hero = rows.filter(player_id=hero_id).first()
            if hero is not None:
                leaders.append(hero)
        return leaders

    def require_participant(self, player: Player) -> MatchParticipant:
        participant = self.participants.filter(player=player, is_active=True).first()
        if participant is None:
            raise InvalidAction("You are not in this match.")
        return participant


class RemovedReason(models.TextChoices):
    MISSED_READY = "missed_ready", "Missed ready check"
    LEFT = "left", "Left"
    SUBBED_OUT = "subbed_out", "Subbed out"


class ParticipantQuerySet(models.QuerySet["MatchParticipant"]):
    def active(self) -> ParticipantQuerySet:
        """Still in the match: from joining until it ends or they are removed."""
        return self.filter(is_active=True).select_related("player")

    def roster(self) -> ParticipantQuerySet:
        """Everyone who counts for the result, including after the match has ended."""
        return self.filter(removed_reason="").exclude(team="").select_related("player")


class MatchParticipant(models.Model):
    match = models.ForeignKey(Match, on_delete=models.PROTECT, related_name="participants")
    player = models.ForeignKey("league.Player", on_delete=models.PROTECT, related_name="matches")
    queue_joined_at = models.DateTimeField()
    ready_at = models.DateTimeField(null=True, blank=True)
    # Their Ready Up DM, edited once they're ready so its button can't be pressed again.
    ready_dm_message_id = models.BigIntegerField(null=True, blank=True)
    team = models.CharField(max_length=1, choices=Team.choices, blank=True)
    is_captain = models.BooleanField(default=False)
    # A captain pressed I'm here before the player draft.
    checked_in_at = models.DateTimeField(null=True, blank=True)
    # Chosen as captain but didn't check in, so someone else took it. Never asked again.
    missed_checkin = models.BooleanField(default=False)
    # A captain pressed Teams ready after the coinflip. Cleared when a swap changes the teams.
    teams_confirmed_at = models.DateTimeField(null=True, blank=True)
    draft_pick_number = models.PositiveSmallIntegerField(null=True, blank=True)
    # True from joining until the match ends or the player is removed. Backs the hard guarantee
    # below that nobody can be in two live matches.
    is_active = models.BooleanField(default=True)
    # Blank means the player is on the roster. Rated rosters are `team` set and this blank.
    removed_reason = models.CharField(max_length=16, choices=RemovedReason.choices, blank=True)
    removed_at = models.DateTimeField(null=True, blank=True)
    # When they were first in one of the match's voice channels. Until then, joining the Waiting
    # Room sends them in; after that, where they go in voice is up to them.
    voice_joined_at = models.DateTimeField(null=True, blank=True)
    # Left the game while it was on: subbed out, voided for abandoning, or abandoned per
    # deadlock-api.
    left_early = models.BooleanField(default=False)

    objects = ParticipantQuerySet.as_manager()

    class Meta:
        db_table = "match_participants"
        ordering = ("id",)
        constraints = [
            models.UniqueConstraint(fields=("match", "player"), name="uniq_match_player"),
            models.UniqueConstraint(
                fields=("player",),
                condition=Q(is_active=True),
                name="uniq_player_one_live_match",
            ),
        ]
        indexes = [models.Index(fields=("player", "-match"), name="participant_history_idx")]

    def __str__(self) -> str:
        return f"{self.player_id} in {self.match_id}"


class ResourceKind(models.TextChoices):
    TEXT = "text", "Lobby text channel"
    TEAM_A_VOICE = "team_a_voice", "Team A voice channel"
    TEAM_B_VOICE = "team_b_voice", "Team B voice channel"
    BOARD_MESSAGE = "board_message", "Board message"
    PICKER_MESSAGE = "picker_message", "Champion grid message"
    PICKER_MESSAGE_2 = "picker_message_2", "Champion grid message, second half"
    RESULTS_MESSAGE = "results_message", "Results message"
    NOTICE = "notice", "Notice message"
    READY_PING = "ready_ping", "Ready check ping"


class MatchResource(models.Model):
    """Every Discord object a match owns. Cleanup works only from these IDs, never name patterns."""

    match = models.ForeignKey(Match, on_delete=models.PROTECT, related_name="resources")
    kind = models.CharField(max_length=16, choices=ResourceKind.choices)
    discord_id = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "match_resources"
        constraints = [
            # A match has one of everything except notices, which come and go as it progresses.
            models.UniqueConstraint(
                fields=("match", "kind"),
                condition=~Q(kind="notice"),
                name="uniq_match_resource_kind",
            ),
        ]
        indexes = [
            models.Index(
                fields=("discord_id",),
                condition=Q(kind="text", deleted_at__isnull=True),
                name="resource_live_text_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} {self.discord_id}"


class MatchTransition(models.Model):
    """Append-only status log: the audit trail and the source for time-in-state metrics."""

    match = models.ForeignKey(Match, on_delete=models.PROTECT, related_name="transitions")
    from_status = models.CharField(max_length=24, blank=True)
    to_status = models.CharField(max_length=24)
    source = models.CharField(max_length=8, choices=Source.choices)
    actor = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField()

    class Meta:
        db_table = "match_transitions"
        ordering = ("id",)

    def __str__(self) -> str:
        return f"{self.from_status or 'new'} -> {self.to_status}"


class DraftActionKind(models.TextChoices):
    PLAYER_PICK = "player_pick", "Player pick"
    BAN = "ban", "Champion ban"
    PICK = "pick", "Champion pick"


class DraftAction(models.Model):
    """Append-only record of each accepted draft step. A timed-out step takes a random target."""

    match = models.ForeignKey(Match, on_delete=models.PROTECT, related_name="draft_actions")
    step_index = models.PositiveSmallIntegerField()
    action = models.CharField(max_length=12, choices=DraftActionKind.choices)
    team = models.CharField(max_length=1, choices=Team.choices)
    actor = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    target_player = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    target_champion = models.ForeignKey(
        "league.Champion", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    source = models.CharField(max_length=8, choices=Source.choices)
    # The captain pressed Random rather than choosing a champion.
    random_choice = models.BooleanField(default=False)
    interaction_id = models.BigIntegerField(null=True, blank=True, unique=True)
    created_at = models.DateTimeField()

    class Meta:
        db_table = "draft_actions"
        ordering = ("match", "step_index")
        constraints = [
            models.UniqueConstraint(fields=("match", "step_index"), name="uniq_draft_step"),
            models.UniqueConstraint(
                fields=("match", "target_champion"),
                condition=Q(target_champion__isnull=False),
                name="uniq_draft_champion",
            ),
            models.UniqueConstraint(
                fields=("match", "target_player"),
                condition=Q(target_player__isnull=False),
                name="uniq_draft_player",
            ),
            models.CheckConstraint(
                condition=Q(target_player__isnull=True) | Q(target_champion__isnull=True),
                name="draft_at_most_one_target",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.match_id}#{self.step_index} {self.action}"


class CaptainVote(models.Model):
    """One player's vote for a captain. Each voter has up to two; voting again replaces them."""

    match = models.ForeignKey(Match, on_delete=models.PROTECT, related_name="captain_votes")
    voter = models.ForeignKey("league.Player", on_delete=models.PROTECT, related_name="+")
    candidate = models.ForeignKey("league.Player", on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField()

    class Meta:
        db_table = "captain_votes"
        ordering = ("id",)
        constraints = [
            models.UniqueConstraint(
                fields=("match", "voter", "candidate"), name="uniq_captain_vote"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.voter_id} -> {self.candidate_id}"


class EarlyLeaveStatus(models.TextChoices):
    PENDING = "pending", "Waiting for the other captain"
    # The other captain agrees, but staff make the final decision.
    AGREED = "agreed", "Captains agree: waiting for staff"
    REJECTED = "rejected", "The other captain disagreed"
    EXPIRED = "expired", "No answer: waiting for staff"
    APPROVED = "approved", "Match voided by staff"
    DISMISSED = "dismissed", "Staff kept the match running"


# A report still waiting for the other captain or for staff's final decision.
OPEN_EARLY_LEAVES = (
    EarlyLeaveStatus.PENDING,
    EarlyLeaveStatus.AGREED,
    EarlyLeaveStatus.REJECTED,
    EarlyLeaveStatus.EXPIRED,
)


class EarlyLeave(models.Model):
    """A captain saying someone abandoned the match in its first minutes. The other captain can
    agree or disagree, but staff have the final decision: cancel the match and penalise the leaver,
    or keep it running."""

    match = models.ForeignKey(Match, on_delete=models.PROTECT, related_name="early_leaves")
    leaver = models.ForeignKey("league.Player", on_delete=models.PROTECT, related_name="+")
    requested_by = models.ForeignKey("league.Player", on_delete=models.PROTECT, related_name="+")
    status = models.CharField(
        max_length=10, choices=EarlyLeaveStatus.choices, default=EarlyLeaveStatus.PENDING
    )
    deadline_at = models.DateTimeField()
    # The other captain's answer, which is advice to staff rather than the decision.
    answered_by = models.ForeignKey(
        "league.Player",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    answered_at = models.DateTimeField(null=True, blank=True)
    # Staff's final decision.
    resolved_by = models.ForeignKey(
        "league.Player", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()

    class Meta:
        db_table = "early_leaves"
        ordering = ("id",)
        constraints = [
            models.UniqueConstraint(
                fields=("match",),
                # A report can be rejected or expire and still wait for staff; only the two
                # states that start a report are unique here, as old rows may already repeat.
                condition=Q(status__in=("pending", "agreed")),
                name="uniq_open_early_leave",
            ),
        ]
        indexes = [
            models.Index(
                fields=("deadline_at",),
                condition=Q(status="pending"),
                name="early_leave_pending_idx",
            )
        ]

    def __str__(self) -> str:
        return f"{self.match_id}: {self.leaver_id} {self.status}"
