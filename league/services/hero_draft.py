"""Hero draft captains and hero preferences (the Hero draft captains runtime setting).

After the player draft, a teammate can ask to draft heroes for their team. Nobody gets it by
being first: the captain sees everyone who asked and approves one, or keeps it. From then on that
player alone bans and picks the team's heroes. The captain can take it back, or give it to
someone else who asked, until the hero draft starts; then it's locked.

Everyone on a team can also set up to three heroes they'd like to play, ranked (`wishes`). They're
private to the team: whoever drafts heroes gets them in a DM digest, and anyone on the team can
open them from the board's Heroes button. The board itself never shows them.

The hero captain is stored on the match (`Match.hero_captain_a`/`_b`) and only ever read through
`Match.hero_drafter_of`, which falls back to the captain once the hero captain has left the
team, so swaps and subs stay right without clean-up. They also tidy up here, so an approval
can't come back if a swapped player is swapped back.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from django.db import transaction

from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import (
    Champion,
    HeroCaptainRequest,
    HeroWish,
    Match,
    MatchParticipant,
    Player,
)
from league.models.hero_draft import HeroRequestStatus as RS
from league.models.matches import MatchKind
from league.models.web import WISHES_PER_PLAYER
from league.services import wishes
from league.services.common import now, render_board, request_render

# A teammate can ask, and the captain decide, from the coinflip until the hero draft starts.
DECIDING = frozenset({Status.COINFLIP, Status.TEAM_CONFIRM})
# Preferences can be set, seen and relayed until the heroes are all chosen.
SHOWN = frozenset({Status.COINFLIP, Status.TEAM_CONFIRM, Status.CHAMPION_DRAFT})
# Changes inside this many seconds go out as one DM.
DIGEST_DELAY_SECONDS = 5.0
# Requests a player can't follow with another for the same team in the same match.
_ASKED = (RS.PENDING, RS.DECLINED, RS.REVOKED)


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


# --- Asking, and the captain's answer -----------------------------------------------------------


@transaction.atomic
def request(match_id: int, player: Player) -> None:
    """A teammate's Ask to draft heroes. The captain decides on the board."""
    match = Match.objects.lock(match_id)
    _require_enabled(match)
    seat = _seat(match, player)
    _require_deciding(match, seat.team)
    match.require_not_on_hold()
    if seat.is_captain:
        raise InvalidAction(
            "You're the captain, so you draft heroes unless you hand it to someone who asks."
        )
    if match.hero_captain_id(seat.team) == player.pk:
        raise InvalidAction("You already draft heroes for your team.")
    earlier = (
        match.hero_requests.filter(player=player, team=seat.team, status__in=_ASKED)
        .values_list("status", flat=True)
        .first()
    )
    if earlier == RS.PENDING:
        raise InvalidAction("You've asked. Your captain decides.")
    if earlier is not None:
        raise InvalidAction("Your captain kept the hero draft. You can ask once a match.")
    HeroCaptainRequest.objects.create(match=match, team=seat.team, player=player, created_at=now())
    match.bump()
    render_board(match)


@dataclass(frozen=True, slots=True)
class Asker:
    player_id: int
    name: str


@dataclass(frozen=True, slots=True)
class Decision:
    """What the captain's private Hero draft card shows."""

    drafter_name: str
    drafter_is_captain: bool
    asking: tuple[Asker, ...]


def decision(match_id: int, captain: Player) -> Decision:
    """The captain's card: who drafts heroes now, and who has asked."""
    match = Match.objects.select_related("community").get(pk=match_id)
    _require_enabled(match)
    seat = _seat(match, captain)
    if not seat.is_captain:
        raise NotAllowed("Only your captain decides who drafts heroes.")
    _require_deciding(match, seat.team)
    drafter = match.hero_drafter_of(seat.team)
    asking = match.hero_requests.filter(team=seat.team, status=RS.PENDING).select_related("player")
    return Decision(
        drafter_name=drafter.display_name,
        drafter_is_captain=drafter.pk == captain.pk,
        asking=tuple(Asker(row.player_id, row.player.display_name) for row in asking),
    )


@transaction.atomic
def decide(match_id: int, captain: Player, player_id: int | None) -> str:
    """The captain approves one teammate who asked, or keeps the hero draft (None): that also
    takes it back from a teammate approved earlier. Everyone else who asked is declined.
    Returns the name of whoever drafts heroes now."""
    match = Match.objects.lock(match_id)
    _require_enabled(match)
    seat = _seat(match, captain)
    if not seat.is_captain:
        raise NotAllowed("Only your captain decides who drafts heroes.")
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
    if previous != player_id:
        queue_digest(match, team)
    return match.hero_drafter_of(team).display_name


def lapse_pending(match: Match) -> None:
    """The hero draft is starting: anyone still waiting for an answer stays a player."""
    match.hero_requests.filter(status=RS.PENDING).update(status=RS.LAPSED, decided_at=now())


def players_moved(match: Match, player_ids: Iterable[int]) -> None:
    """Players left a team (a swap, a sub, a removal): their requests lapse, and a team whose
    hero captain left goes back to its captain. Caller holds the match lock."""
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
    for team in ("A", "B"):
        queue_digest(match, team)


# --- Preferences -------------------------------------------------------------------------------


def _wished(match_id: int, player: Player) -> list[int]:
    return list(
        HeroWish.objects.filter(match_id=match_id, player=player)
        .order_by("rank")
        .values_list("champion_id", flat=True)
    )


@transaction.atomic
def set_preference(match_id: int, player: Player, rank: int, champion_id: int) -> None:
    """Put a hero at `rank` (1 is the one you'd most like). One already on the list moves there;
    the ones below shift down, and a fourth falls off."""
    match = Match.objects.lock(match_id)
    _require_enabled(match)
    if not 1 <= rank <= WISHES_PER_PLAYER:
        raise InvalidAction(f"Rank heroes from 1 to {WISHES_PER_PLAYER}.")
    current = [pk for pk in _wished(match_id, player) if pk != champion_id]
    current.insert(min(rank - 1, len(current)), champion_id)
    wishes.set_wishes(match_id, player, current[:WISHES_PER_PLAYER])


@transaction.atomic
def clear_preferences(match_id: int, player: Player) -> None:
    match = Match.objects.lock(match_id)
    _require_enabled(match)
    wishes.set_wishes(match_id, player, [])


def wishes_changed(match: Match, player: Player) -> None:
    """A player's preferences changed: tell whoever drafts their team."""
    team = (
        match.participants.filter(player=player, is_active=True)
        .values_list("team", flat=True)
        .first()
    )
    if team:
        queue_digest(match, team)


# --- What the team sees -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HeroChoice:
    champion_id: int
    name: str
    taken: bool = False  # Banned or picked already: still shown, struck through.


@dataclass(frozen=True, slots=True)
class PlayerWishes:
    player_id: int
    name: str
    heroes: tuple[HeroChoice, ...]


@dataclass
class TeamHeroes:
    """One team's preferences, as its players and whoever drafts for it see them."""

    match_id: int
    team: str
    team_name: str
    drafter_id: int
    drafter_name: str
    players: list[PlayerWishes] = field(default_factory=list)
    # The viewer's own list, and every hero they can choose from (for the picker).
    mine: tuple[HeroChoice, ...] = ()
    pool: tuple[HeroChoice, ...] = ()
    can_change: bool = True
    as_of: datetime | None = None

    @property
    def set_by(self) -> list[PlayerWishes]:
        return [row for row in self.players if row.heroes]

    @property
    def not_set(self) -> list[str]:
        return [row.name for row in self.players if not row.heroes]


def _team_heroes(match: Match, team: str) -> TeamHeroes:
    names = dict(Champion.objects.values_list("pk", "name"))
    used = set(
        match.draft_actions.filter(target_champion__isnull=False).values_list(
            "target_champion_id", flat=True
        )
    )
    seats = list(
        match.participants.filter(team=team, is_active=True, removed_reason="")
        .select_related("player")
        .order_by("-is_captain", "id")
    )
    rows = wishes.of_players(match.pk, [seat.player_id for seat in seats])
    by_player: dict[int, list[HeroChoice]] = {}
    for row in rows:
        choice = HeroChoice(
            row.champion_id, names.get(row.champion_id, "?"), row.champion_id in used
        )
        by_player.setdefault(row.player_id, []).append(choice)
    drafter = match.hero_drafter_of(team)
    captain = match.captain_of(team).player.display_name
    pool = sorted(
        (HeroChoice(pk, names[pk], pk in used) for pk in match.champion_pool if pk in names),
        key=lambda choice: choice.name.lower(),
    )
    return TeamHeroes(
        match_id=match.pk,
        team=team,
        team_name=f"{captain}'s Team",
        drafter_id=drafter.pk,
        drafter_name=drafter.display_name,
        players=[
            PlayerWishes(
                seat.player_id, seat.player.display_name, tuple(by_player.get(seat.player_id, ()))
            )
            for seat in seats
        ],
        pool=tuple(pool),
        can_change=match.status in SHOWN,
        as_of=now(),
    )


def team_view(match_id: int, player: Player) -> TeamHeroes:
    """The viewer's team's preferences, and their own. Nobody else's team: an opponent or a
    spectator is refused."""
    match = Match.objects.get(pk=match_id)
    _require_enabled(match)
    if match.status not in SHOWN:
        raise StaleAction("The hero draft is over.")
    seat = _seat(match, player)
    view = _team_heroes(match, seat.team)
    mine = next((row.heroes for row in view.players if row.player_id == player.pk), ())
    view.mine = mine
    return view


# --- The digest DM ------------------------------------------------------------------------------


def queue_digest(match: Match, team: str) -> None:
    """Ask for `team`'s digest to go to whoever drafts its heroes, a few seconds from now so a
    burst of changes is one DM. The payload names only the team: the heroes are read when it's
    sent, and never sit in the outbox."""
    if not enabled(match) or match.status not in SHOWN:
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


def _hero_list(heroes: tuple[HeroChoice, ...]) -> str:
    return " ".join(
        f"{rank}. {'~~' + hero.name + '~~' if hero.taken else hero.name}"
        for rank, hero in enumerate(heroes, 1)
    )


def digest_text(view: TeamHeroes) -> str:
    lines = [f"You draft heroes for **{view.team_name}**. Your team's preferred heroes:"]
    lines += [f"**{row.name}**: {_hero_list(row.heroes)}" for row in view.set_by]
    if view.not_set:
        lines.append(f"Not set yet: {', '.join(view.not_set)}.")
    lines.append("-# Struck through: banned or picked. You still decide every ban and pick.")
    return "\n".join(lines)


def digest(match_id: int, team: str) -> Digest | None:
    """The DM for whoever drafts `team`'s heroes, or None when there's nothing to send: the
    feature is off, the hero draft is over, or nobody on the team has set any heroes yet."""
    match = Match.objects.get(pk=match_id)
    if not enabled(match) or match.status not in SHOWN:
        return None
    view = _team_heroes(match, team)
    if not view.set_by:
        return None
    drafter = Player.objects.get(pk=view.drafter_id)
    return Digest(drafter.discord_user_id, "Your team's hero preferences", digest_text(view))
