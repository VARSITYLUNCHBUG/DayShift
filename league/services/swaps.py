"""Captains swapping two players between their teams, after the player draft.

One captain offers one of their players for one of the other team's. The other captain accepts
and the two change teams, voice channels included; declines; or lets it lapse. Captains stay
where they are. Swaps are open from the coinflip until the game starts, and the captains'
team check after the coinflip is the place for them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction

from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import Match, MatchParticipant, Player, PlayerSwap
from league.models.swaps import SwapStatus
from league.services.common import (
    add_effect,
    now,
    render_board,
)

# The player draft is over and the game hasn't started: teams can still change.
SWAPPABLE = frozenset(
    {Status.COINFLIP, Status.TEAM_CONFIRM, Status.CHAMPION_DRAFT, Status.LOBBY_CODE}
)
ANSWER_SECONDS = 60


def pending(match: Match) -> PlayerSwap | None:
    return (
        PlayerSwap.objects.filter(match=match, status=SwapStatus.PENDING)
        .select_related("requested_by", "give", "take")
        .first()
    )


def _require_swappable(match: Match) -> None:
    if match.status not in SWAPPABLE:
        raise StaleAction("Teams can only be swapped between the player draft and the game.")


def _leader(match: Match, player: Player) -> MatchParticipant:
    row = match.participants.active().filter(player=player).first()
    if row is None or not row.team or not match.is_team_leader(row.team, player.pk):
        raise NotAllowed("Only a team's captain or hero drafter can swap players.")
    return row


def _other(team: str) -> str:
    return "B" if team == "A" else "A"


@dataclass(frozen=True, slots=True)
class SwapChoice:
    player_id: int
    name: str


def _choices(match: Match, team: str) -> list[SwapChoice]:
    rows = match.participants.active().filter(team=team, is_captain=False).order_by("id")
    leader_ids = {row.player_id for row in match.leaders_of(team)}
    return [
        SwapChoice(row.player_id, row.player.display_name)
        for row in rows
        if row.player_id not in leader_ids
    ]


def own_options(match_id: int, captain: Player) -> list[SwapChoice]:
    """Who this captain can offer: their own players, not themself."""
    match = Match.objects.get(pk=match_id)
    _require_swappable(match)
    if pending(match) is not None:
        raise InvalidAction("A swap is already waiting for an answer.")
    return _choices(match, _leader(match, captain).team)


def their_options(match_id: int, captain: Player) -> list[SwapChoice]:
    """Who this captain can ask for: the other team's players, not their captain."""
    match = Match.objects.get(pk=match_id)
    _require_swappable(match)
    return _choices(match, _other(_leader(match, captain).team))


@transaction.atomic
def propose(match_id: int, captain: Player, give_id: int, take_id: int) -> PlayerSwap:
    match = Match.objects.lock(match_id)
    _require_swappable(match)
    match.require_not_on_hold()
    own = _leader(match, captain)
    if pending(match) is not None:
        raise InvalidAction("A swap is already waiting for an answer.")
    give = match.participants.active().filter(player_id=give_id, team=own.team).first()
    take = match.participants.active().filter(player_id=take_id, team=_other(own.team)).first()
    if (
        give is None
        or take is None
        or match.is_team_leader(give.team, give.player_id)
        or match.is_team_leader(take.team, take.player_id)
    ):
        raise InvalidAction(
            "Choose one of your players and one of theirs. Captains and drafters stay put."
        )
    moment = now()
    swap = PlayerSwap.objects.create(
        match=match,
        requested_by=captain,
        give=give.player,
        take=take.player,
        deadline_at=moment + timedelta(seconds=ANSWER_SECONDS),
        created_at=moment,
    )
    other = match.leaders_of(_other(own.team))
    if other:
        add_effect(
            match.community,
            "ping",
            {
                "user_ids": [row.player.discord_user_id for row in other],
                "text": f"{captain.display_name} offers **{give.player.display_name}** for "
                f"**{take.player.display_name}**. Accept or decline on the board.",
            },
            match=match,
        )
    match.bump()
    render_board(match)
    return swap


@transaction.atomic
def answer(match_id: int, captain: Player, swap_id: int, accept: bool) -> PlayerSwap:
    """The other captain accepts or declines. Either captain can decline, so the one who asked
    can also withdraw it."""
    match = Match.objects.lock(match_id)
    swap = pending(match)
    if swap is None or swap.pk != swap_id:
        raise StaleAction("That swap has already been answered.")
    _require_swappable(match)
    seat = _leader(match, captain)
    if not accept:
        _close(swap, SwapStatus.DECLINED, captain)
        match.bump()
        render_board(match)
        return swap
    requester = match.participants.active().filter(player=swap.requested_by).first()
    if requester is None or seat.team == requester.team:
        raise NotAllowed("The other team has to accept this.")
    match.require_not_on_hold()
    give = match.participants.active().filter(player=swap.give).first()
    take = match.participants.active().filter(player=swap.take).first()
    if give is None or take is None or give.team == take.team or not give.team:
        _close(swap, SwapStatus.EXPIRED, None)
        match.bump()
        render_board(match)
        raise StaleAction("Those players aren't on opposite teams any more.")
    give.team, take.team = take.team, give.team
    give.save(update_fields=["team"])
    take.save(update_fields=["team"])
    _close(swap, SwapStatus.ACCEPTED, captain)
    from league.services.draft import teams_changed

    teams_changed(match)  # Teams the captains had confirmed have changed: they confirm again.
    from league.services import hero_draft

    # A hero captain swapped away hands the hero draft back to their old captain, and their
    # preferences now go to their new team's drafter.
    hero_draft.players_moved(match, [give.player_id, take.player_id])
    add_effect(
        match.community,
        "swap_team_voice",
        {
            "moves": [
                {"discord_user_id": give.player.discord_user_id, "team": give.team},
                {"discord_user_id": take.player.discord_user_id, "team": take.team},
            ]
        },
        match=match,
    )
    add_effect(
        match.community,
        "ping_lobby",
        {
            "text": f"Swapped: **{give.player.display_name}** and "
            f"**{take.player.display_name}** have changed teams."
        },
        match=match,
    )
    match.bump()
    render_board(match)
    return swap


def _close(swap: PlayerSwap, status: str, actor: Player | None) -> None:
    swap.status = status
    swap.resolved_by = actor
    swap.resolved_at = now()
    swap.save(update_fields=["status", "resolved_by", "resolved_at"])


def tick(moment: datetime) -> int:
    """Unanswered swaps lapse, and so does any left over when the match moved on."""
    fired = 0
    due = PlayerSwap.objects.filter(status=SwapStatus.PENDING, deadline_at__lte=moment)
    for swap_id, match_id in due.values_list("pk", "match_id"):
        with transaction.atomic():
            match = Match.objects.lock(match_id)
            swap = PlayerSwap.objects.get(pk=swap_id)
            if swap.status != SwapStatus.PENDING:
                continue
            _close(swap, SwapStatus.EXPIRED, None)
            match.bump()
            render_board(match)
            fired += 1
    return fired
