"""The rating cutover: from NeatQueue elo to OpenSkill, seeded from public match stats
(league/services/cutover.py, league/domain/cutover_formula.py)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.db import connections
from django.test import Client
from django.utils import timezone

from bot.db import db
from league.domain.cutover_formula import FormulaParams, PlayerStats, aggregate, seeds
from league.domain.errors import InvalidAction
from league.integrations import deadlock_api
from league.models import (
    Community,
    CutoverEntry,
    Match,
    OutboxEffect,
    Player,
    PlayerRating,
    RatingCutover,
    Season,
    StaffAlert,
    SteamAccount,
)
from league.models.cutover import CutoverState, EntryStatus
from league.services import community as community_service
from league.services import cutover, integrity, ratings, runtime
from tests.conftest import make_player
from tests.test_bot import FakeGateway, drain


@pytest.fixture
def wired(transactional_db: None) -> Iterator[Community]:
    """A server for the effect worker, which runs its database calls in a thread of its own."""
    yield community_service.ensure(guild_id=999, name="Test")
    asyncio.run(db(connections.close_all))  # The worker's connection would block the drop.


# --- The formula --------------------------------------------------------------------------------


def _row(matches: int, wins: int, damage: float = 1000, souls: float = 1200, **extra: Any) -> dict:
    return {
        "matches_played": matches,
        "wins": wins,
        "kills": matches * 4,
        "deaths": matches * 5,
        "assists": matches * 8,
        "damage_per_min": damage,
        "networth_per_min": souls,
        "obj_damage_per_min": 200,
        **extra,
    }


def test_heroes_are_added_up_weighted_by_matches() -> None:
    stats = aggregate([_row(30, 15, damage=1000), _row(10, 8, damage=2000)])
    assert (stats.matches, stats.wins) == (40, 23)
    assert stats.damage == pytest.approx((30 * 1000 + 10 * 2000) / 40)
    assert stats.kda == pytest.approx((160 + 320) / 200)
    assert aggregate([]).matches == 0


def _stats(strength: float, matches: int = 100) -> PlayerStats:
    return PlayerStats(
        matches=matches,
        wins=int(matches * (0.4 + 0.2 * strength)),
        kda=1.5 + 2 * strength,
        damage=900 + 900 * strength,
        souls=1100 + 600 * strength,
        objectives=150 + 250 * strength,
    )


def test_better_stats_start_higher_and_the_same_stats_give_the_same_seeds() -> None:
    stats = {pk: _stats(pk / 10) for pk in range(1, 11)}
    first = seeds(stats, FormulaParams.default(), default_mu=25, default_sigma=25 / 3)
    again = seeds(stats, FormulaParams.default(), default_mu=25, default_sigma=25 / 3)
    assert first == again
    mus = [first[pk].mu for pk in range(1, 11)]
    assert mus == sorted(mus) and mus[0] < 25 < mus[-1]
    assert all(19 <= mu <= 31 for mu in mus)  # Clamped to 2 spreads either way.


def test_too_few_matches_start_at_the_default_and_more_matches_mean_less_doubt() -> None:
    stats = {1: _stats(0.5, matches=10), 2: _stats(0.5, matches=30), 3: _stats(0.5, matches=400)}
    result = seeds(stats, FormulaParams.default(), default_mu=25, default_sigma=25 / 3)
    assert 1 not in result
    assert result[2].sigma > result[3].sigma >= 25 / 3 * 0.6


# --- Starting at the deadline -------------------------------------------------------------------


@pytest.fixture
def league_players(league: Community) -> list[Player]:
    """Ten players in the league (each has a rating this season), eight of them linked."""
    season = Season.objects.open_for(league)
    people = [make_player(n) for n in range(1, 11)]
    for index, person in enumerate(people):
        ratings.seed_player(season, person, "mid", actor=None)
        if index < 8:
            SteamAccount.objects.create(
                player=person, account_id=1000 + index, linked_at=timezone.now()
            )
    return people


def _start(league: Community) -> RatingCutover:
    runtime.update(league, rating_link_deadline=timezone.now() - timedelta(minutes=1))
    assert cutover.tick(timezone.now()) == 1
    return RatingCutover.objects.get(community=league)


def test_the_deadline_starts_one_cutover_with_each_players_first_link(
    league: Community, league_players: list[Player]
) -> None:
    assert cutover.tick(timezone.now()) == 0  # No deadline set.
    # A second, later link doesn't change which account counts.
    SteamAccount.objects.create(
        player=league_players[0], account_id=9999, linked_at=timezone.now() + timedelta(hours=1)
    )
    started = _start(league)
    assert cutover.tick(timezone.now()) == 0  # Once per deadline.
    entries = {entry.player_id: entry for entry in started.entries.all()}
    assert len(entries) == 10
    assert entries[league_players[0].pk].account_id == 1000
    assert entries[league_players[9].pk].status == EntryStatus.NO_LINK
    assert OutboxEffect.objects.filter(kind="cutover_fetch").count() == 1
    SteamAccount.objects.filter(account_id=1000).delete()  # Unlinking later changes nothing.
    assert CutoverEntry.objects.get(cutover=started, player=league_players[0]).account_id == 1000


def _fake_rows(accounts: list[int]) -> dict[int, list[dict[str, Any]]]:
    return {
        account: [_row(50 + (account % 10) * 10, 25 + (account % 10) * 3, damage=900 + account)]
        for account in accounts
        if account != 1007  # deadlock-api hasn't seen this one.
    }


def _collect(started: RatingCutover) -> RatingCutover:
    batch = cutover.pending_accounts(started.pk, 200)
    assert batch is not None
    accounts, _since = batch
    cutover.record_stats(started.pk, accounts, _fake_rows(accounts))
    return RatingCutover.objects.get(pk=started.pk)


def test_stats_settle_every_player_and_the_preview_is_ready(
    league: Community, league_players: list[Player]
) -> None:
    started = _collect(_start(league))
    assert started.state == CutoverState.READY
    statuses = dict(started.entries.values_list("player_id", "status"))
    assert statuses[league_players[7].pk] == EntryStatus.NO_DATA
    assert statuses[league_players[9].pk] == EntryStatus.NO_LINK
    fetched = started.entries.filter(status=EntryStatus.FETCHED)
    assert fetched.count() == 7 and all(e.mu is not None for e in fetched)
    assert StaffAlert.objects.filter(kind="cutover_ready").exists()
    assert not any("rank" in key or "badge" in key for e in fetched for key in e.stats)


def test_changing_the_weights_recomputes_without_fetching(
    league: Community, league_players: list[Player]
) -> None:
    started = _collect(_start(league))
    before = dict(started.entries.filter(status="fetched").values_list("player_id", "mu"))
    started.spread = 0
    started.save(update_fields=["spread"])
    cutover.recompute(started)
    after = dict(started.entries.filter(status="fetched").values_list("player_id", "mu"))
    assert all(mu == 25 for mu in after.values()) and before != after


def test_hidden_and_failing_accounts_start_at_the_default(
    league: Community, league_players: list[Player]
) -> None:
    started = _start(league)
    accounts, _ = cutover.pending_accounts(started.pk, 4) or ([], None)
    cutover.record_hidden(started.pk, accounts)
    rest, _ = cutover.pending_accounts(started.pk, 200) or ([], None)
    cutover.record_failure(started.pk, rest, attempts=1)  # Not given up yet.
    assert started.entries.filter(status=EntryStatus.PENDING).count() == len(rest)
    cutover.record_failure(started.pk, rest, attempts=cutover.MAX_FETCH_ATTEMPTS)
    started.refresh_from_db()
    assert started.state == CutoverState.READY
    assert started.entries.filter(status=EntryStatus.PROTECTED).count() == 4
    assert cutover.refetch(started.pk) == 8  # Hidden and failed accounts are tried again.


# --- Confirming ---------------------------------------------------------------------------------


def test_confirm_opens_a_seeded_season_and_turns_neatqueue_off(
    league: Community, league_players: list[Player]
) -> None:
    runtime.update(league, interim_points=True)
    old = Season.objects.open_for(league)
    started = _start(league)
    with pytest.raises(InvalidAction, match="isn't ready"):
        cutover.confirm(started.pk, None)
    started = _collect(started)
    season = cutover.confirm(started.pk, None)
    assert season.pk != old.pk and season.number == old.number + 1
    assert not runtime.of(league).interim_points
    seeded = {row.player_id: row for row in PlayerRating.objects.filter(season=season)}
    for entry in started.entries.filter(status=EntryStatus.FETCHED):
        assert seeded[entry.player_id].mu == entry.mu
        assert seeded[entry.player_id].sigma == entry.sigma
        assert seeded[entry.player_id].games == 0  # Placement still applies.
    assert league_players[9].pk not in seeded  # No link: starts at the default when they play.
    assert integrity.check_all() == []
    # Confirming again changes nothing.
    assert cutover.confirm(started.pk, None).pk == season.pk
    assert PlayerRating.objects.filter(season=season).count() == len(seeded)


def test_confirm_waits_for_live_matches(
    league: Community, league_players: list[Player], popped: Match
) -> None:
    started = _collect(_start(league))
    with pytest.raises(InvalidAction, match="still live"):
        cutover.confirm(started.pk, None)


# --- deadlock-api -------------------------------------------------------------------------------


def test_the_client_asks_for_stats_not_rank(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[{"account_id": 5, **_row(30, 15)}, {"oops": 1}])

    def client() -> httpx.Client:
        return httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handler))

    monkeypatch.setattr(deadlock_api, "_client", client)
    since = timezone.now() - timedelta(days=90)
    found = deadlock_api.player_hero_stats([5, 6], since)
    assert list(found) == [5] and found[5][0]["matches_played"] == 30
    (request,) = seen
    assert request.url.path == "/v1/players/hero-stats"
    assert request.url.params["account_ids"] == "5,6"
    assert request.url.params["min_unix_timestamp"] == str(int(since.timestamp()))
    assert "rank" not in str(request.url) and "badge" not in str(request.url)


def _linked_league(community: Community) -> list[Player]:
    season = Season.objects.open_for(community)
    people = [make_player(n) for n in range(1, 6)]
    for index, person in enumerate(people):
        ratings.seed_player(season, person, "mid", actor=None)
        SteamAccount.objects.create(
            player=person, account_id=2000 + index, linked_at=timezone.now()
        )
    return people


@pytest.mark.django_db(transaction=True)
def test_the_bot_fetches_stats_in_batches_and_waits_out_rate_limits(
    wired: Community, monkeypatch: pytest.MonkeyPatch
) -> None:
    _linked_league(wired)
    calls: list[list[int]] = []
    answer: dict[str, Any] = {"error": deadlock_api.ApiError("deadlock-api 429", 429, 120)}

    def fetch(accounts: list[int], since: Any) -> dict[int, list[dict[str, Any]]]:
        calls.append(accounts)
        if answer.get("error"):
            raise answer["error"]
        return _fake_rows(accounts)

    monkeypatch.setattr(deadlock_api, "player_hero_stats", fetch)
    monkeypatch.setattr(deadlock_api, "HERO_STATS_BATCH", 2)
    started = _start(wired)
    gateway = FakeGateway()
    drain(gateway)
    effect = OutboxEffect.objects.get(kind="cutover_fetch")
    assert effect.status == "pending" and effect.attempts == 0  # A rate limit isn't a failure.
    assert effect.run_after is not None and effect.run_after > timezone.now()
    answer.clear()
    OutboxEffect.objects.filter(pk=effect.pk).update(run_after=timezone.now())
    drain(gateway)
    started.refresh_from_db()
    assert started.state == CutoverState.READY
    assert [len(batch) for batch in calls[1:]] == [2, 2, 1]


@pytest.mark.django_db(transaction=True)
def test_a_refused_batch_is_hidden_stats(wired: Community, monkeypatch: pytest.MonkeyPatch) -> None:
    _linked_league(wired)

    def fetch(accounts: list[int], since: Any) -> dict[int, list[dict[str, Any]]]:
        raise deadlock_api.ApiError("deadlock-api 403: protected", 403)

    monkeypatch.setattr(deadlock_api, "player_hero_stats", fetch)
    started = _start(wired)
    drain(FakeGateway())
    statuses = set(started.entries.values_list("status", flat=True))
    assert statuses == {EntryStatus.PROTECTED}


# --- The admin ----------------------------------------------------------------------------------


@pytest.fixture
def host(league: Community) -> Client:
    user = get_user_model().objects.create_superuser(
        "host", "host@example.test", "pw", discord_user_id=900_000_000_000_000_001
    )
    client = Client()
    client.force_login(user)
    return client


def test_the_admin_previews_recomputes_and_confirms(
    host: Client, league: Community, league_players: list[Player]
) -> None:
    started = _collect(_start(league))
    url = f"/admin/league/ratingcutover/{started.pk}/change/"
    page = host.get(url)
    body = page.content.decode()
    assert "Starts at" in body and "(default)" in body and "NeatQueue points" in body
    action = {"action": "confirm_cutover", "_selected_action": [started.pk]}
    asked = host.post("/admin/league/ratingcutover/", action)
    assert "This is the switch" in asked.content.decode()
    done = host.post("/admin/league/ratingcutover/", {**action, "confirm": "yes"})
    assert done.status_code == 302
    started.refresh_from_db()
    assert started.state == CutoverState.CONFIRMED and started.season is not None
    export = host.post(
        "/admin/league/ratingcutover/", {"action": "export_csv", "_selected_action": [started.pk]}
    )
    assert export["Content-Type"] == "text/csv"
    assert "rating_after" in export.content.decode()
