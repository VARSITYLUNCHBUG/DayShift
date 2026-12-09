"""Hero draft captains and hero preferences (the Hero draft captains runtime setting).

After the player draft, a teammate can ask to draft heroes for their team. The team's leader gets a
DM to accept or decline. An accepted drafter is a pseudo captain: they draft heroes and can do the
captain's other jobs too. The captain can take it back, or give it to someone else who asked, until
the hero draft starts; then it's locked.

At the champion draft, every player except their team's drafter gets a DM asking for a free-form
hero preference. The answers are private and are relayed to whoever drafts the team's heroes.

The drafter is stored on the match (`Match.hero_captain_a`/`_b`) and only ever read through
`Match.hero_drafter_of`, which falls back to the captain once the hero drafter has left the team, so
swaps and subs stay right without clean-up.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from django.db import transaction

from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import (
    HeroCaptainRequest,
    HeroPreference,
    Match,
    MatchParticipant,
    Player,
)
from league.models.hero_draft import HeroRequestStatus as RS
from league.models.matches import MatchKind
from league.services.common import add_effect, now, render_board, request_render

# A teammate can ask, and the team's leader decide, from the coinflip until the hero draft starts.
DECIDING = frozenset({Status.COINFLIP, Status.TEAM_CONFIRM})
# Hero draft captains are shown from the coinflip to the end of the hero draft.
SHOWN = frozenset({Status.COINFLIP, Status.TEAM_CONFIRM, Status.CHAMPION_DRAFT})
# Preferences can be sent while the heroes are being chosen.
PREFERENCE_STATUS = Status.CHAMPION_DRAFT
# Changes inside this many seconds go out as one DM.
DIGEST_DELAY_SECONDS = 5.0
# Requests a player can't follow with another for the same team in the same match.
_ASKED = (RS.PENDING, RS.DECLINED, RS.REVOKED)
MAX_PREFERENCE_LENGTH = 1000


def enabled(match: Match) -> bool:
    """Whether this match has hero draft captains: ranked, with the setting on when its player
    draft ended. Scrims never do."""
    return match.kind == MatchKind.RANKED and match.hero_draft_captains


def _require_enabled(match: Match) -> None:
    if not enabled(match):
        raise StaleAction("This match has no hero draft captains.")


def _seat(match: Match, player: Player) -> MatchParticipant:
    seat = match.require_participant(player)
    if not seat.team:
        raise NotAllowed("Only the players on a team can do that.")
    return seat


def _require_deciding(match: Match, team: str) -> None:
    if match.status == Status.CHAMPION_DRAFT:
        drafter = match.hero_drafter_of(team).display_name
        raise StaleAction(f"The hero draft has started. **{drafter}** drafts heroes for your team.")
    if match.status not in DECIDING:
        raise StaleAction("Who drafts heroes is settled.")


def _require_leader(match: Match, player: Player, team: str) -> MatchParticipant:
    seat = _seat(match, player)
    if seat.team != team or not match.is_team_leader(team, player.pk):
        raise NotAllowed("Only your team's captain or hero drafter can decide that.")
    return seat


def _team_name(match: Match, team: str) -> str:
    return f"{match.captain_of(team).player.display_name}'s Team"


# --- Asking, and the leader's answer ------------------------------------------------------------


@transaction.atomic
def request(match_id: int, player: Player) -> None:
    """A teammate's Ask to draft heroes. The team's leader gets a DM with Accept and Decline."""
    match = Match.objects.lock(match_id)
    _require_enabled(match)
    seat = _seat(match, player)
    _require_deciding(match, seat.team)
    match.require_not_on_hold()
    if match.is_team_leader(seat.team, player.pk):
        raise InvalidAction(
            "You already draft heroes for your team. The captain can hand it to someone who asks."
        )
    earlier = (
        match.hero_requests.filter(player=player, team=seat.team, status__in=_ASKED)
        .values_list("status", flat=True)
        .first()
    )
    if earlier == RS.PENDING:
        raise InvalidAction("You've asked. Your team's leader decides.")
    if earlier is not None:
        raise InvalidAction("Your team's leader kept the hero draft. You can ask once a match.")
    row = HeroCaptainRequest.objects.create(
        match=match, team=seat.team, player=player, created_at=now()
    )
    add_effect(
        match.community,
        "hero_request_dm",
        {"request_id": row.pk},
        match=match,
        dedupe_key=f"hero_request_dm:{row.pk}",
    )
    match.bump()
    render_board(match)


@dataclass(frozen=True, slots=True)
class RequestDm:
    """The DM asking the team's leader to accept or decline a hero draft request."""

    request_id: int
    match_id: int
    team_name: str
    requester_name: str
    recipient_user_id: int
    recipient_name: str
    pending: bool


def request_dm(request_id: int) -> RequestDm:
    row = HeroCaptainRequest.objects.select_related("match", "player").get(pk=request_id)
    match = row.match
    drafter = match.hero_drafter_of(row.team)
    return RequestDm(
        request_id=row.pk,
        match_id=match.pk,
        team_name=_team_name(match, row.team),
        requester_name=row.player.display_name,
        recipient_user_id=drafter.discord_user_id,
        recipient_name=drafter.display_name,
        pending=row.status == RS.PENDING and match.status in DECIDING,
    )


def record_request_dm(request_id: int, message_id: int) -> None:
    HeroCaptainRequest.objects.filter(pk=request_id, status=RS.PENDING).update(
        dm_message_id=message_id
    )


@dataclass(frozen=True, slots=True)
class Asker:
    player_id: int
    name: str


@dataclass(frozen=True, slots=True)
class Decision:
    """What the leader's private Hero draft card shows."""

    drafter_name: str
    drafter_is_captain: bool
    asking: tuple[Asker, ...]


def decision(match_id: int, leader: Player) -> Decision:
    """The leader's card: who drafts heroes now, and who has asked."""
    match = Match.objects.select_related("community").get(pk=match_id)
    _require_enabled(match)
    seat = _require_leader(match, leader, _seat(match, leader).team)
    _require_deciding(match, seat.team)
    drafter = match.hero_drafter_of(seat.team)
    asking = match.hero_requests.filter(team=seat.team, status=RS.PENDING).select_related("player")
    return Decision(
        drafter_name=drafter.display_name,
        drafter_is_captain=drafter.pk == match.captain_of(seat.team).player_id,
        asking=tuple(Asker(row.player_id, row.player.display_name) for row in asking),
    )


def _decide(match: Match, leader: Player, player_id: int | None) -> str:
    seat = _require_leader(match, leader, _seat(match, leader).team)
    team = seat.team
    _require_deciding(match, team)
    match.require_not_on_hold()
    moment = now()
    pending = match.hero_requests.filter(team=team, status=RS.PENDING)
    chosen = None
    if player_id is not None:
        chosen = pending.filter(player_id=player_id).first()
        on_team = match.participants.filter(
            player_id=player_id, team=team, is_active=True, removed_reason=""
        ).exists()
        if chosen is None or not on_team:
            raise InvalidAction("They haven't asked, or they're no longer on your team.")
    previous = match.hero_captain_id(team)
    if previous is not None and previous != player_id:
        match.hero_requests.filter(team=team, player_id=previous, status=RS.APPROVED).update(
            status=RS.REVOKED, decided_at=moment
        )
    if chosen is not None:
        chosen.status, chosen.decided_at = RS.APPROVED, moment
        chosen.save(update_fields=["status", "decided_at"])
    # Everyone still waiting (the approved one no longer is) gets their answer.
    match.hero_requests.filter(team=team, status=RS.PENDING).update(
        status=RS.DECLINED, decided_at=moment
    )
    match.bump(match.set_hero_captain(team, player_id))
    render_board(match)
    return match.hero_drafter_of(team).display_name


@transaction.atomic
def decide(match_id: int, leader: Player, player_id: int | None) -> str:
    """The team's leader approves one teammate who asked, or keeps the hero draft (None): that also
    takes it back from a teammate approved earlier. Returns the name of whoever drafts now."""
    match = Match.objects.lock(match_id)
    _require_enabled(match)
    return _decide(match, leader, player_id)


@transaction.atomic
def answer_request(request_id: int, leader: Player, accept: bool) -> str:
    """The Accept or Decline button in the leader's DM. Returns the requester's name."""
    row = HeroCaptainRequest.objects.select_related("match", "player").filter(pk=request_id).first()
    if row is None:
        raise StaleAction("That request no longer exists.")
    match = Match.objects.lock(row.match_id)
    row.refresh_from_db()
    _require_enabled(match)
    _require_leader(match, leader, row.team)
    _require_deciding(match, row.team)
    if row.status != RS.PENDING:
        raise StaleAction("That request has already been answered.")
    if accept:
        _decide(match, leader, row.player_id)
    else:
        row.status, row.decided_at = RS.DECLINED, now()
        row.save(update_fields=["status", "decided_at"])
        match.bump()
        render_board(match)
    return row.player.display_name


def lapse_pending(match: Match) -> None:
    """The hero draft is starting: anyone still waiting for an answer stays a player."""
    match.hero_requests.filter(status=RS.PENDING).update(status=RS.LAPSED, decided_at=now())


def players_moved(match: Match, player_ids: Iterable[int]) -> None:
    """Players left a team (a swap, a sub, a removal): their requests lapse, and a team whose
    hero drafter left goes back to its captain. Caller holds the match lock."""
    moved = set(player_ids)
    if not enabled(match) or not moved:
        return
    moment = now()
    match.hero_requests.filter(player_id__in=moved, status=RS.PENDING).update(
        status=RS.LAPSED, decided_at=moment
    )
    changed = []
    for team in ("A", "B"):
        hero_id = match.hero_captain_id(team)
        if hero_id is not None and hero_id in moved:
            match.hero_requests.filter(team=team, player_id=hero_id, status=RS.APPROVED).update(
                status=RS.LAPSED, decided_at=moment
            )
            changed.append(match.set_hero_captain(team, None))
    if changed:
        match.bump(*changed)


# --- Preferences -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PreferenceRequest:
    """The DM asking one player for their free-form hero preference."""

    preference_id: int
    match_id: int
    player_name: str
    team_name: str
    drafter_name: str
    pending: bool


def _require_preference_window(match: Match) -> None:
    if match.kind != MatchKind.RANKED or match.status != PREFERENCE_STATUS:
        raise StaleAction("Hero preferences can only be sent during the champion draft.")


def request_preferences(match: Match) -> None:
    """At the champion draft's start, ask every player except their team's drafter. Caller holds
    the match lock. Safe to run again: a row that already exists isn't asked twice."""
    if match.kind != MatchKind.RANKED or match.status != PREFERENCE_STATUS:
        return
    moment = now()
    for team in ("A", "B"):
        drafter_id = match.hero_drafter_of(team).pk
        seats = (
            match.participants.active()
            .filter(team=team)
            .exclude(player_id=drafter_id)
            .select_related("player")
        )
        for seat in seats:
            preference, _created = HeroPreference.objects.get_or_create(
                match=match, player=seat.player, defaults={"requested_at": moment}
            )
            add_effect(
                match.community,
                "hero_preference_request",
                {"preference_id": preference.pk},
                match=match,
                dedupe_key=f"hero_preference_request:{match.pk}:{seat.player_id}",
            )


def preference_request(preference_id: int) -> PreferenceRequest:
    row = HeroPreference.objects.select_related("match", "player").get(pk=preference_id)
    match = row.match
    seat = match.participants.filter(player=row.player, is_active=True).first()
    team = seat.team if seat else ""
    drafter = match.hero_drafter_of(team) if team else None
    return PreferenceRequest(
        preference_id=row.pk,
        match_id=match.pk,
        player_name=row.player.display_name,
        team_name=_team_name(match, team) if team else "your team",
        drafter_name=drafter.display_name if drafter else "your drafter",
        pending=(
            bool(team)
            and match.status == PREFERENCE_STATUS
            and drafter is not None
            and drafter.pk != row.player_id
        ),
    )


def record_preference_dm(preference_id: int, message_id: int) -> None:
    HeroPreference.objects.filter(pk=preference_id).update(dm_message_id=message_id)


def can_set_preference(match_id: int, player: Player) -> None:
    """A fast check before opening the preference modal."""
    match = Match.objects.filter(pk=match_id).first()
    if match is None:
        raise StaleAction("That match no longer exists.")
    _require_preference_window(match)
    seat = _seat(match, player)
    if match.hero_drafter_of(seat.team).pk == player.pk:
        raise InvalidAction("You draft your team's heroes; you don't send a preference.")


@transaction.atomic
def set_preference_text(match_id: int, player: Player, text: str) -> HeroPreference:
    """Store one player's free-form hero preference. Changes are relayed to their drafter."""
    match = Match.objects.lock(match_id)
    _require_preference_window(match)
    seat = _seat(match, player)
    if match.hero_drafter_of(seat.team).pk == player.pk:
        raise InvalidAction("You draft your team's heroes; you don't send a preference.")
    cleaned = text.strip()[:MAX_PREFERENCE_LENGTH]
    if not cleaned:
        raise InvalidAction("Write at least one hero you'd like.")
    preference, _created = HeroPreference.objects.get_or_create(
        match=match, player=player, defaults={"requested_at": now()}
    )
    preference.text = cleaned
    preference.submitted_at = now()
    preference.save(update_fields=["text", "submitted_at"])
    queue_digest(match, seat.team)
    return preference


# --- The digest DM ------------------------------------------------------------------------------


def queue_digest(match: Match, team: str) -> None:
    """Ask for `team`'s digest to go to whoever drafts its heroes, a few seconds from now so a
    burst of changes is one DM. The payload names only the team: the text is read when it's sent,
    and never sits in the outbox."""
    if match.kind != MatchKind.RANKED or match.status != PREFERENCE_STATUS:
        return
    request_render(
        match.community,
        "hero_digest",
        match,
        lane=f"hero:{team}",
        payload={"team": team},
        delay_seconds=DIGEST_DELAY_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class Digest:
    discord_user_id: int
    heading: str
    text: str


def digest(match_id: int, team: str) -> Digest | None:
    """The DM for whoever drafts `team`'s heroes, or None when nobody has sent a preference."""
    match = Match.objects.select_related("community").get(pk=match_id)
    if match.kind != MatchKind.RANKED or match.status != PREFERENCE_STATUS:
        return None
    team_players = list(
        match.participants.active()
        .filter(team=team)
        .exclude(player_id=match.hero_drafter_of(team).pk)
        .values_list("player_id", flat=True)
    )
    rows = (
        HeroPreference.objects.filter(match=match, player_id__in=team_players, text__gt="")
        .select_related("player")
        .order_by("player__display_name")
    )
    if not rows:
        return None
    drafter = match.hero_drafter_of(team)
    lines = [f"You draft heroes for **{_team_name(match, team)}**. Your team's preferences:"]
    lines += [f"**{row.player.display_name}**: {row.text}" for row in rows]
    lines.append("-# You still decide every ban and pick.")
    return Digest(
        drafter.discord_user_id,
        "Your team's hero preferences",
        "\n".join(lines),
    )
