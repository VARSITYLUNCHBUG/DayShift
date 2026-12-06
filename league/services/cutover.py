"""The rating cutover: from NeatQueue elo to the OpenSkill rating alone.

1. The owner sets a Steam link deadline (Runtime settings). Players link with /link.
2. At the deadline (`tick`), a cutover starts: everyone in the league gets an entry, with the
   first Steam account they linked, as it was then. Later links and unlinks don't change it.
3. The bot fetches each account's public match stats from deadlock-api (`cutover_fetch`
   effect), and the formula (league/domain/cutover_formula.py) turns them into a starting rating.
   Nobody's rank or badge is used.
4. The owner looks over the preview in the admin, changes the weights and recomputes if they
   like, then confirms. `confirm` opens a new season with everyone seeded: from stats, or at the
   default (no link, no stats, too few matches, or the account hides its stats). The NeatQueue
   interim is switched off, and the leaderboard shows OpenSkill from then on.

Seeded players still play their placement matches, so a seed that's off corrects itself.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from django.db import transaction

from league.domain.cutover_formula import FormulaParams, PlayerStats, aggregate, seeds
from league.domain.engine import LIVE
from league.domain.errors import InvalidAction, StaleAction
from league.domain.openskill_v1 import merged_params
from league.models import (
    Community,
    CutoverEntry,
    Match,
    Player,
    RatingCutover,
    RuntimeSettings,
    Season,
    SteamAccount,
)
from league.models.cutover import OPEN_STATES, CutoverState, EntryStatus
from league.models.matches import MatchKind
from league.services import leaderboards
from league.services.common import add_effect, now

logger = logging.getLogger(__name__)

# Fetch failures before an account is given up on (and starts at the default).
MAX_FETCH_ATTEMPTS = 5
# Settled statuses that start at the default rating.
DEFAULTED = (
    EntryStatus.TOO_FEW,
    EntryStatus.NO_DATA,
    EntryStatus.NO_LINK,
    EntryStatus.PROTECTED,
    EntryStatus.FAILED,
)


def tick(moment: datetime) -> int:
    """Start each server's cutover once its link deadline has passed. Runs every poller pass."""
    started = 0
    due = RuntimeSettings.objects.filter(rating_link_deadline__lte=moment).values_list(
        "community_id", "rating_link_deadline"
    )
    for community_id, deadline in due:
        if deadline is None:
            continue
        if RatingCutover.objects.filter(community_id=community_id, deadline=deadline).exists():
            continue
        if begin(community_id, deadline) is not None:
            started += 1
    return started


def _first_links(player_ids: Iterable[int]) -> dict[int, int]:
    """Each player's first linked Steam account: their main."""
    first: dict[int, int] = {}
    links = SteamAccount.objects.filter(player_id__in=list(player_ids)).order_by("linked_at", "pk")
    for player_id, account_id in links.values_list("player_id", "account_id"):
        first.setdefault(player_id, account_id)
    return first


@transaction.atomic
def begin(community_id: int, deadline: datetime) -> RatingCutover | None:
    """A cutover for everyone in the league as it is now. None if one is already open."""
    community = Community.objects.select_for_update().get(pk=community_id)
    if RatingCutover.objects.filter(community=community, state__in=OPEN_STATES).exists():
        return None
    season = Season.objects.open_for(community)
    cutover = RatingCutover.objects.create(community=community, deadline=deadline, created_at=now())
    members = sorted(leaderboards.members(season))
    links = _first_links(members)
    CutoverEntry.objects.bulk_create(
        CutoverEntry(
            cutover=cutover,
            player_id=player_id,
            account_id=links.get(player_id),
            status=EntryStatus.PENDING if player_id in links else EntryStatus.NO_LINK,
        )
        for player_id in members
    )
    queue_fetch(cutover)
    logger.info("Rating cutover started", extra={"cutover": cutover.pk, "players": len(members)})
    return cutover


def queue_fetch(cutover: RatingCutover) -> None:
    add_effect(
        cutover.community,
        "cutover_fetch",
        {"cutover_id": cutover.pk},
        lane=f"cutover:{cutover.community_id}",
        dedupe_key=f"cutover_fetch:{cutover.pk}:{now().timestamp()}",
    )


def pending_accounts(cutover_id: int, limit: int) -> tuple[list[int], datetime] | None:
    """The next batch of accounts to fetch, and the start of the stats window. None once the
    cutover isn't collecting any more."""
    cutover = RatingCutover.objects.filter(pk=cutover_id).first()
    if cutover is None or cutover.state != CutoverState.COLLECTING:
        return None
    accounts = [
        account
        for account in cutover.entries.filter(status=EntryStatus.PENDING, account_id__isnull=False)
        .order_by("pk")
        .values_list("account_id", flat=True)[:limit]
        if account is not None
    ]
    return accounts, cutover.deadline - timedelta(days=cutover.window_days)


@transaction.atomic
def record_stats(
    cutover_id: int, asked: list[int], found: Mapping[int, list[dict[str, Any]]]
) -> None:
    """Stats for a batch: an account with rows is fetched, one without has no stats (or hides
    them; the API can't say which apart from a batch of only hidden accounts)."""
    cutover = RatingCutover.objects.select_for_update().get(pk=cutover_id)
    if cutover.state != CutoverState.COLLECTING:
        return
    for entry in cutover.entries.filter(account_id__in=asked, status=EntryStatus.PENDING):
        rows = found.get(int(entry.account_id or 0))
        if rows:
            entry.stats = aggregate(rows).as_dict()
            entry.status = EntryStatus.FETCHED
        else:
            entry.status = EntryStatus.NO_DATA
        entry.save(update_fields=["stats", "status"])
    _finish_if_done(cutover)


@transaction.atomic
def record_hidden(cutover_id: int, asked: list[int]) -> None:
    """A batch deadlock-api refused (403): every account in it hides its stats."""
    cutover = RatingCutover.objects.select_for_update().get(pk=cutover_id)
    if cutover.state != CutoverState.COLLECTING:
        return
    cutover.entries.filter(account_id__in=asked, status=EntryStatus.PENDING).update(
        status=EntryStatus.PROTECTED
    )
    _finish_if_done(cutover)


@transaction.atomic
def record_failure(cutover_id: int, asked: list[int], attempts: int) -> None:
    """The batch failed for good: those accounts start at the default."""
    cutover = RatingCutover.objects.select_for_update().get(pk=cutover_id)
    if cutover.state != CutoverState.COLLECTING or attempts < MAX_FETCH_ATTEMPTS:
        return
    cutover.entries.filter(account_id__in=asked, status=EntryStatus.PENDING).update(
        status=EntryStatus.FAILED
    )
    _finish_if_done(cutover)


def _finish_if_done(cutover: RatingCutover) -> None:
    if cutover.entries.filter(status=EntryStatus.PENDING).exists():
        return
    recompute(cutover)
    cutover.state = CutoverState.READY
    cutover.save(update_fields=["state"])
    from league.models.alerts import AlertKind
    from league.models.permissions import Area
    from league.services import alerts

    alerts.raise_alert(
        cutover.community,
        AlertKind.CUTOVER_READY,
        Area.RATINGS,
        "The rating cutover's preview is ready. Look it over under Rating cutovers in the "
        "admin, and confirm it there to switch to the new ratings.",
        dedupe_key=f"cutover_ready:{cutover.pk}:{cutover.computed_at}",
    )


def params_of(cutover: RatingCutover) -> FormulaParams:
    return FormulaParams(
        weights=cutover.weights, spread=cutover.spread, min_matches=cutover.min_matches
    )


def recompute(cutover: RatingCutover) -> None:
    """Work every fetched player's starting rating out again, from the stored stats and the
    cutover's current weights. No API calls: the same stats give the same ratings."""
    defaults = merged_params({})
    fetched = list(cutover.entries.filter(status__in=(EntryStatus.FETCHED, EntryStatus.TOO_FEW)))
    stats = {entry.player_id: PlayerStats.from_dict(entry.stats) for entry in fetched}
    result = seeds(
        stats,
        params_of(cutover),
        default_mu=float(defaults["mu"]),
        default_sigma=float(defaults["sigma"]),
    )
    for entry in fetched:
        seed = result.get(entry.player_id)
        if seed is None:
            entry.status = EntryStatus.TOO_FEW
            entry.score = entry.mu = entry.sigma = None
        else:
            entry.status = EntryStatus.FETCHED
            entry.score = round(seed.score, 4)
            entry.mu = Decimal(str(round(seed.mu, 6)))
            entry.sigma = Decimal(str(round(seed.sigma, 6)))
        entry.save(update_fields=["status", "score", "mu", "sigma"])
    cutover.computed_at = now()
    cutover.save(update_fields=["computed_at"])


@transaction.atomic
def refetch(cutover_id: int) -> int:
    """Try again for accounts that had no stats, hid them or failed: say after players opened
    their history. Returns how many."""
    cutover = RatingCutover.objects.select_for_update().get(pk=cutover_id)
    if cutover.state not in OPEN_STATES:
        raise StaleAction("This cutover is finished.")
    retry = cutover.entries.filter(
        status__in=(EntryStatus.NO_DATA, EntryStatus.PROTECTED, EntryStatus.FAILED),
        account_id__isnull=False,
    ).update(status=EntryStatus.PENDING)
    if retry:
        cutover.state = CutoverState.COLLECTING
        cutover.save(update_fields=["state"])
        queue_fetch(cutover)
    return retry


def live_matches(community_id: int) -> int:
    return Match.objects.filter(
        community_id=community_id, kind=MatchKind.RANKED, status__in=LIVE
    ).count()


@transaction.atomic
def confirm(cutover_id: int, actor: Player | None) -> Season:
    """The switch. A new season, everyone seeded (from stats, or at the default), the NeatQueue
    interim off. Refused while a ranked match is live, so no result lands in the wrong season;
    the community lock keeps the queue from popping meanwhile. Safe to repeat: each seed is
    written under its own key."""
    from league.services import community as community_service
    from league.services import ratings

    cutover = RatingCutover.objects.select_for_update().get(pk=cutover_id)
    community = Community.objects.select_for_update().get(pk=cutover.community_id)
    if cutover.state == CutoverState.CONFIRMED and cutover.season is not None:
        return cutover.season
    if cutover.state != CutoverState.READY:
        raise InvalidAction("The preview isn't ready yet: stats are still being fetched.")
    if live := live_matches(community.pk):
        raise InvalidAction(
            f"{live} ranked match{'es are' if live != 1 else ' is'} still live. Confirm once "
            "they've finished, so no result lands in the old season."
        )
    season = community_service.start_season(community)
    reason = f"Rating cutover {cutover.pk}: from public match stats"
    for entry in cutover.entries.filter(status=EntryStatus.FETCHED).select_related("player"):
        assert entry.mu is not None and entry.sigma is not None
        ratings.seed_player_exact(
            season,
            entry.player,
            entry.mu,
            entry.sigma,
            key=f"cutover:{cutover.pk}:{entry.player_id}",
            actor=actor,
            reason=reason,
        )
    from league.services import interim

    interim.set_enabled(community, False)  # NeatQueue points off: OpenSkill only from here.
    cutover.state = CutoverState.CONFIRMED
    cutover.confirmed_at = now()
    cutover.confirmed_by = actor
    cutover.season = season
    cutover.save(update_fields=["state", "confirmed_at", "confirmed_by", "season"])
    leaderboards.request(community)
    logger.info("Rating cutover confirmed", extra={"cutover": cutover.pk, "season": season.pk})
    return season


@transaction.atomic
def cancel(cutover_id: int) -> None:
    cutover = RatingCutover.objects.select_for_update().get(pk=cutover_id)
    if cutover.state not in OPEN_STATES:
        raise StaleAction("This cutover is finished.")
    cutover.state = CutoverState.CANCELLED
    cutover.save(update_fields=["state"])
