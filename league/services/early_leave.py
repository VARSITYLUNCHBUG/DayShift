"""Reporting an abandonment in a game's first minutes.

A captain reports it while the game is on. The other captain can agree or disagree, but staff make
the final decision: cancel the match with no rating change and give the leaver a leaver penalty, or
keep it running. A ban, when one is needed, is applied separately with `/ban`.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.db import transaction

from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import EarlyLeave, Match, MatchParticipant, Player
from league.models.alerts import AlertKind
from league.models.matches import OPEN_EARLY_LEAVES, EarlyLeaveStatus, Source
from league.models.moderation import PenaltyKind
from league.models.permissions import Area
from league.services import alerts, penalties
from league.services.common import add_effect, now, render_board


def game_started_at(match: Match) -> datetime | None:
    return match.api_started_at or match.started_at


def outstanding(match: Match) -> EarlyLeave | None:
    """The report still waiting for the other captain or for staff's final decision."""
    return (
        EarlyLeave.objects.filter(match=match, status__in=OPEN_EARLY_LEAVES)
        .select_related("leaver", "requested_by", "answered_by")
        .order_by("-id")
        .first()
    )


def pending(match: Match) -> EarlyLeave | None:
    """The report still waiting for the other captain's answer."""
    return (
        EarlyLeave.objects.filter(match=match, status=EarlyLeaveStatus.PENDING)
        .select_related("leaver", "requested_by")
        .first()
    )


def _captain(match: Match, player: Player) -> MatchParticipant:
    seat = match.participants.filter(player=player, is_active=True, removed_reason="").first()
    if seat is None or not seat.team or not match.is_team_leader(seat.team, player.pk):
        raise NotAllowed("Only a team's captain or hero drafter can do that.")
    return seat


def can_report(match: Match) -> bool:
    started = game_started_at(match)
    if match.status != Status.IN_PROGRESS or started is None:
        return False
    window = timedelta(minutes=match.mode.results.early_leave_report_minutes)
    return now() <= started + window and outstanding(match) is None


def _state_text(claim: EarlyLeave) -> str:
    if claim.status == EarlyLeaveStatus.PENDING:
        return "The other captain has been asked to agree or disagree."
    if claim.status == EarlyLeaveStatus.AGREED:
        return "The other captain agrees. Staff make the final decision."
    if claim.status == EarlyLeaveStatus.REJECTED:
        return "The other captain disagrees. Staff make the final decision."
    return "The other captain didn't answer. Staff make the final decision."


def _alert_text(claim: EarlyLeave) -> str:
    return (
        f"**{claim.requested_by.display_name}** reports that **{claim.leaver.display_name}** "
        f"abandoned match #{claim.match_id}. {_state_text(claim)} "
        "Cancel the match if upheld; use `/ban add` if a ban is needed."
    )


def _raise_or_update_alert(claim: EarlyLeave) -> None:
    alerts.raise_or_update(
        claim.match.community,
        AlertKind.EARLY_LEAVE,
        Area.DISPUTES,
        _alert_text(claim),
        match=claim.match,
        dedupe_key=f"early_leave:{claim.match_id}",
    )


@transaction.atomic
def report(match_id: int, captain: Player, leaver_id: int) -> EarlyLeave:
    match = Match.objects.lock(match_id)
    if match.status != Status.IN_PROGRESS:
        raise StaleAction("The game isn't on.")
    seat = _captain(match, captain)
    if not can_report(match):
        raise InvalidAction("It's too late to report an abandonment. Ask staff if it matters.")
    if outstanding(match) is not None:
        raise InvalidAction("An abandonment report is already waiting for staff.")
    leaver = (
        match.participants.roster().filter(player_id=leaver_id).select_related("player").first()
    )
    if leaver is None:
        raise InvalidAction("That player isn't in this match.")
    results = match.mode.results
    claim = EarlyLeave.objects.create(
        match=match,
        leaver=leaver.player,
        requested_by=captain,
        deadline_at=now() + timedelta(seconds=results.early_leave_answer_seconds),
        created_at=now(),
    )
    other_team = "B" if seat.team == "A" else "A"
    other = match.leaders_of(other_team)
    if other:
        add_effect(
            match.community,
            "ping",
            {
                "user_ids": [row.player.discord_user_id for row in other],
                "text": f"{captain.display_name} says **{leaver.player.display_name}** abandoned "
                "the match. Agree or disagree on the board; staff make the final decision.",
            },
            match=match,
        )
    _raise_or_update_alert(claim)
    match.bump()
    render_board(match)
    return claim


@transaction.atomic
def answer(match_id: int, captain: Player, agree: bool) -> None:
    match = Match.objects.lock(match_id)
    claim = outstanding(match)
    if claim is None or claim.status != EarlyLeaveStatus.PENDING:
        raise StaleAction("There's no abandonment report waiting for an answer.")
    if match.status != Status.IN_PROGRESS:
        raise StaleAction("The game isn't on.")
    seat = _captain(match, captain)
    reporter = match.participants.filter(player_id=claim.requested_by_id).first()
    if reporter is None or seat.team == reporter.team:
        raise NotAllowed("The other team has to answer this.")
    moment = now()
    claim.status = EarlyLeaveStatus.AGREED if agree else EarlyLeaveStatus.REJECTED
    claim.answered_by = captain
    claim.answered_at = moment
    claim.save(update_fields=["status", "answered_by", "answered_at"])
    _raise_or_update_alert(claim)
    match.bump()
    render_board(match)


@transaction.atomic
def staff_void(match_id: int, leaver: Player, actor: Player | None) -> None:
    """Staff deciding it was an abandonment, with or without an answered report."""
    match = Match.objects.lock(match_id)
    if match.status not in {Status.IN_PROGRESS, Status.AWAITING_CONFIRMATION, Status.DISPUTED}:
        raise InvalidAction(
            "Only a match that's being played or waiting for its result can be cancelled for an "
            "abandonment."
        )
    if not match.participants.roster().filter(player=leaver).exists():
        raise InvalidAction(f"{leaver.display_name} isn't in this match.")
    claim = outstanding(match) or EarlyLeave.objects.create(
        match=match,
        leaver=leaver,
        requested_by=actor or leaver,
        deadline_at=now(),
        created_at=now(),
    )
    claim.leaver = leaver
    _void(match, claim, actor, Source.STAFF)


@transaction.atomic
def dismiss(match_id: int, actor: Player) -> None:
    """Staff decide the match should keep running."""
    match = Match.objects.lock(match_id)
    claim = outstanding(match)
    if claim is None:
        return
    claim.status = EarlyLeaveStatus.DISMISSED
    claim.resolved_by = actor
    claim.resolved_at = now()
    claim.save(update_fields=["status", "resolved_by", "resolved_at"])
    match.bump()
    render_board(match)


def latest_claim(match_id: int) -> EarlyLeave | None:
    """The most recent report for the match, answered or not: whose leave staff are asked about."""
    return (
        EarlyLeave.objects.filter(match_id=match_id)
        .select_related("leaver")
        .order_by("-created_at", "-pk")
        .first()
    )


def void_from_alert(match_id: int, actor: Player) -> str:
    """Staff press Void on the abandonment card: the reported player is the leaver. Returns their
    name. Works whether or not the leaver is still in the server."""
    claim = latest_claim(match_id)
    if claim is None:
        raise InvalidAction("There's no abandonment report for this match. Use /match early_leave.")
    staff_void(match_id, claim.leaver, actor)
    return claim.leaver.display_name


def _void(match: Match, claim: EarlyLeave, actor: Player | None, source: str) -> None:
    from league.services.lobby import void_live

    claim.status = EarlyLeaveStatus.APPROVED
    claim.resolved_by = actor
    claim.resolved_at = now()
    claim.save(update_fields=["status", "leaver", "resolved_by", "resolved_at"])
    match.participants.filter(player=claim.leaver).update(left_early=True)
    penalties.issue(
        match.community,
        claim.leaver,
        PenaltyKind.LEAVER,
        match=match,
        reason=f"Abandoned match #{match.pk} in its first minutes",
    )
    void_live(
        match,
        source=source,
        actor=actor,
        reason=f"{claim.leaver.display_name} abandoned the match",
        requeue=True,
        skip_requeue={claim.leaver_id},
    )


def tick(moment: datetime) -> int:
    """Unanswered reports go to staff for the final decision."""
    fired = 0
    due = EarlyLeave.objects.filter(
        status=EarlyLeaveStatus.PENDING, deadline_at__lte=moment
    ).select_related("match", "match__community")
    for claim_id in due.values_list("pk", flat=True):
        with transaction.atomic():
            claim = EarlyLeave.objects.select_related("match", "match__community").get(pk=claim_id)
            match = Match.objects.lock(claim.match_id)
            claim.refresh_from_db()
            if claim.status != EarlyLeaveStatus.PENDING:
                continue
            claim.status = EarlyLeaveStatus.EXPIRED
            claim.save(update_fields=["status"])
            _raise_or_update_alert(claim)
            match.bump()
            render_board(match)
            fired += 1
    return fired
