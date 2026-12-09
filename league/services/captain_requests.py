"""A player asking an elected captain to hand over the captaincy during check-in.

The captain gets a DM with Accept and Decline. Accepting replaces them with the player who asked:
the requester takes the team slot and the former captain becomes an ordinary player. Requests lapse
when the player draft starts.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q

from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import CaptainRequest, Match, MatchParticipant, Player
from league.models.captain_requests import CaptainRequestStatus as RS
from league.models.matches import MatchKind
from league.services.common import add_effect, now, render_board


def _require_checkin(match: Match) -> None:
    if match.kind != MatchKind.RANKED or match.status != Status.CAPTAIN_CHECKIN:
        raise StaleAction("Captain requests are only open during the captain check-in.")


def _seat(match: Match, player: Player) -> MatchParticipant:
    return match.require_participant(player)


@dataclass(frozen=True, slots=True)
class CaptainChoice:
    player_id: int
    name: str
    team_name: str


def choices(match_id: int, requester: Player) -> list[CaptainChoice]:
    """The elected captains this player could ask. A captain has nobody to ask."""
    match = Match.objects.select_related("community").get(pk=match_id)
    _require_checkin(match)
    seat = _seat(match, requester)
    if seat.is_captain:
        raise InvalidAction("You're already a captain.")
    rows = (
        match.participants.active()
        .filter(is_captain=True)
        .exclude(team="")
        .select_related("player")
        .order_by("team")
    )
    return [
        CaptainChoice(
            row.player_id,
            row.player.display_name,
            f"{row.player.display_name}'s Team",
        )
        for row in rows
    ]


@transaction.atomic
def request(match_id: int, requester: Player, target_id: int) -> CaptainRequest:
    """Ask one elected captain to hand over the captaincy."""
    match = Match.objects.lock(match_id)
    _require_checkin(match)
    match.require_not_on_hold()
    seat = _seat(match, requester)
    if seat.is_captain:
        raise InvalidAction("You're already a captain.")
    target = (
        match.participants.active()
        .filter(player_id=target_id, is_captain=True)
        .exclude(team="")
        .select_related("player")
        .first()
    )
    if target is None:
        raise InvalidAction("That player isn't a captain in this match.")
    if match.captain_requests.filter(requester=requester, status=RS.PENDING).exists():
        raise InvalidAction("You've already asked to captain.")
    row = CaptainRequest.objects.create(
        match=match,
        requester=requester,
        target=target.player,
        team=target.team,
        created_at=now(),
    )
    add_effect(
        match.community,
        "captain_request_dm",
        {"request_id": row.pk},
        match=match,
        dedupe_key=f"captain_request_dm:{row.pk}",
    )
    match.bump()
    render_board(match)
    return row


@dataclass(frozen=True, slots=True)
class RequestDm:
    request_id: int
    match_id: int
    requester_name: str
    target_name: str
    team_name: str
    recipient_user_id: int
    pending: bool


def request_dm(request_id: int) -> RequestDm:
    row = CaptainRequest.objects.select_related("match", "requester", "target").get(pk=request_id)
    match = row.match
    return RequestDm(
        request_id=row.pk,
        match_id=match.pk,
        requester_name=row.requester.display_name,
        target_name=row.target.display_name,
        team_name=f"{row.target.display_name}'s Team",
        recipient_user_id=row.target.discord_user_id,
        pending=row.status == RS.PENDING and match.status == Status.CAPTAIN_CHECKIN,
    )


def record_request_dm(request_id: int, message_id: int) -> None:
    CaptainRequest.objects.filter(pk=request_id, status=RS.PENDING).update(dm_message_id=message_id)


def fail_dm(request_id: int) -> None:
    """The captain can't be reached, so the request can't be answered."""
    CaptainRequest.objects.filter(pk=request_id, status=RS.PENDING).update(
        status=RS.LAPSED, decided_at=now()
    )


@transaction.atomic
def answer(request_id: int, captain: Player, accept: bool) -> str:
    """The captain's Accept or Decline. Accepting makes the requester the captain and returns
    their name."""
    row = (
        CaptainRequest.objects.select_related("match", "requester", "target")
        .filter(pk=request_id)
        .first()
    )
    if row is None:
        raise StaleAction("That request no longer exists.")
    match = Match.objects.lock(row.match_id)
    row.refresh_from_db()
    _require_checkin(match)
    match.require_not_on_hold()
    if row.target_id != captain.pk:
        raise NotAllowed("That captain request isn't for you.")
    if row.status != RS.PENDING:
        raise StaleAction("That request has already been answered.")
    moment = now()
    if not accept:
        row.status, row.decided_at = RS.DECLINED, moment
        row.save(update_fields=["status", "decided_at"])
        match.bump()
        render_board(match)
        return row.requester.display_name
    requester = (
        match.participants.active()
        .filter(player_id=row.requester_id)
        .select_related("player")
        .first()
    )
    target = (
        match.participants.active()
        .filter(player_id=row.target_id, is_captain=True)
        .select_related("player")
        .first()
    )
    if requester is None or target is None:
        row.status, row.decided_at = RS.LAPSED, moment
        row.save(update_fields=["status", "decided_at"])
        match.bump()
        render_board(match)
        raise StaleAction("One of those players has left the check-in.")
    target.is_captain = False
    target.team = ""
    target.checked_in_at = None
    target.save(update_fields=["is_captain", "team", "checked_in_at"])
    requester.is_captain = True
    requester.team = row.team
    requester.checked_in_at = None
    requester.save(update_fields=["is_captain", "team", "checked_in_at"])
    row.status, row.decided_at = RS.APPROVED, moment
    row.save(update_fields=["status", "decided_at"])
    # Anyone else who asked this captain gets an answer too.
    match.captain_requests.filter(team=row.team, status=RS.PENDING).exclude(pk=row.pk).update(
        status=RS.DECLINED, decided_at=moment
    )
    add_effect(
        match.community,
        "ping",
        {
            "user_ids": [requester.player.discord_user_id],
            "text": "you're captain now. Press **I'm here** on the board to start the player "
            "draft.",
        },
        match=match,
    )
    match.bump()
    render_board(match)
    return requester.player.display_name


def lapse_pending(match: Match) -> None:
    """The player draft is starting: nobody can hand over the captaincy now."""
    match.captain_requests.filter(status=RS.PENDING).update(status=RS.LAPSED, decided_at=now())


def players_moved(match: Match, player_ids: list[int]) -> None:
    """A requester or target left the lobby: their pending request lapses."""
    moved = set(player_ids)
    if not moved:
        return
    match.captain_requests.filter(status=RS.PENDING).filter(
        Q(requester_id__in=moved) | Q(target_id__in=moved)
    ).update(status=RS.LAPSED, decided_at=now())
