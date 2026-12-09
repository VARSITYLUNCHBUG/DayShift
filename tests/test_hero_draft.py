"""Hero draft captains and free-form hero preferences (league/services/hero_draft.py)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from django.db import connections

from bot.db import db
from bot.renderers.board import render_board
from bot.renderers.heroes import render_decision, render_hero_request, render_preference_request
from league.domain.draft_plan import build_plan, team_for_role
from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import (
    Community,
    HeroCaptainRequest,
    HeroPreference,
    Match,
    OutboxEffect,
    Player,
)
from league.models.hero_draft import HeroRequestStatus as RS
from league.models.outbox import EffectStatus
from league.services import boards, draft, hero_draft, lobby, runtime, swaps
from league.services import community as community_service
from tests.conftest import make_player
from tests.helpers import (
    acting_captain,
    confirm_teams,
    fresh,
    ready_all,
    run_player_draft,
    settle_coinflip_for,
    vote_captains,
)
from tests.test_bot import (
    ARCHIVE_CHANNEL,
    MAX_COMPONENTS,
    QUEUE_CHANNEL,
    RESULTS_CHANNEL,
    WAITING_ROOM,
    count_components,
)


@pytest.fixture
def wired(transactional_db: None) -> Iterator[Community]:
    """A server wired as test_bot's is, for the effect worker."""
    row = community_service.ensure(guild_id=999, name="Test")
    community_service.save_wiring(
        row.pk,
        waiting_room_channel_id=WAITING_ROOM,
        queue_channel_id=QUEUE_CHANNEL,
        results_channel_id=RESULTS_CHANNEL,
        archive_channel_id=ARCHIVE_CHANNEL,
    )
    row.refresh_from_db()
    yield row
    asyncio.run(db(connections.close_all))  # The worker's connection would block the drop.


@pytest.fixture
def heroes(league: Community) -> Community:
    runtime.update(league, hero_captains=True)
    return league


@pytest.fixture
def flip(heroes: Community, popped: Match) -> Match:
    """Teams drafted, at the coinflip, with hero draft captains on."""
    match = run_player_draft(vote_captains(ready_all(popped)))
    assert match.status == Status.COINFLIP
    return match


def captain(match: Match, team: str) -> Player:
    return fresh(match).captain_of(team).player


def teammates(match: Match, team: str) -> list[Player]:
    seats = fresh(match).participants.filter(team=team, is_active=True, is_captain=False)
    return [seat.player for seat in seats.order_by("id")]


def to_team_a_turn(match: Match) -> Match:
    """On to the hero draft with team A (the Hidden King) banning first."""
    match = confirm_teams(settle_coinflip_for(match, hk_team="A"))
    assert match.status == Status.CHAMPION_DRAFT
    step = build_plan(match.mode)[match.step_index]
    assert team_for_role(step.role, match.champion_first_pick) == "A"
    return match


def text_of(match: Match) -> str:
    return str(render_board(boards.board_state(match.pk)).to_components())


# --- The setting ------------------------------------------------------------------------------


def test_the_setting_is_read_when_the_player_draft_ends(flip: Match, league: Community) -> None:
    assert flip.hero_draft_captains
    runtime.update(league, hero_captains=False)  # Too late for this match.
    hero_draft.request(flip.pk, teammates(flip, "A")[0])
    assert fresh(flip).hero_requests.count() == 1


def test_with_the_setting_off_there_is_nothing_to_ask(popped: Match) -> None:
    match = run_player_draft(vote_captains(ready_all(popped)))
    assert not match.hero_draft_captains
    with pytest.raises(StaleAction):
        hero_draft.request(match.pk, teammates(match, "A")[0])
    assert "hero_request" not in text_of(match)


# --- Asking, and the leader's answer -----------------------------------------------------------


def test_a_request_dms_the_captain_with_accept_and_decline(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    row = HeroCaptainRequest.objects.get(player=alex)
    request = hero_draft.request_dm(row.pk)
    assert request.pending
    assert request.recipient_user_id == captain(flip, "A").discord_user_id
    assert request.requester_name == alex.display_name
    view = str(render_hero_request(request).to_components())
    assert f"hero_accept:{flip.pk}:{row.pk}" in view and "hero_decline" in view
    assert OutboxEffect.objects.filter(kind="hero_request_dm").exists()


def test_accepting_then_only_that_player_drafts_heroes(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    row = HeroCaptainRequest.objects.get(player=alex)
    hero_draft.answer_request(row.pk, captain(flip, "A"), True)
    match = to_team_a_turn(flip)
    assert acting_captain(match) == alex
    champion = draft.available_champions(match)[0]
    with pytest.raises(NotAllowed, match="drafts heroes for your team"):
        draft.choose_champion(match.pk, captain(match, "A"), match.step_index, champion)
    draft.choose_champion(match.pk, alex, match.step_index, champion)
    assert fresh(match).draft_actions.get(target_champion_id=champion).actor == alex


def test_declining_keeps_the_hero_draft(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    row = HeroCaptainRequest.objects.get(player=alex)
    hero_draft.answer_request(row.pk, captain(flip, "A"), False)
    assert fresh(flip).hero_drafter_of("A") == captain(flip, "A")
    assert HeroCaptainRequest.objects.get(pk=row.pk).status == RS.DECLINED


def test_it_is_not_first_come_first_served(flip: Match) -> None:
    first, second = teammates(flip, "A")[:2]
    hero_draft.request(flip.pk, first)
    hero_draft.request(flip.pk, second)
    hero_draft.decide(flip.pk, captain(flip, "A"), second.pk)
    assert fresh(flip).hero_drafter_of("A") == second
    assert HeroCaptainRequest.objects.get(player=first).status == RS.DECLINED
    with pytest.raises(InvalidAction, match="once a match"):
        hero_draft.request(flip.pk, first)


def test_the_captain_can_keep_it(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    hero_draft.decide(flip.pk, captain(flip, "A"), None)
    assert fresh(flip).hero_drafter_of("A") == captain(flip, "A")
    assert HeroCaptainRequest.objects.get(player=alex).status == RS.DECLINED


def test_the_captain_can_switch_or_take_it_back_until_the_hero_draft(flip: Match) -> None:
    first, second = teammates(flip, "A")[:2]
    hero_draft.request(flip.pk, first)
    hero_draft.decide(flip.pk, captain(flip, "A"), first.pk)
    hero_draft.request(flip.pk, second)
    hero_draft.decide(flip.pk, captain(flip, "A"), second.pk)
    assert fresh(flip).hero_drafter_of("A") == second
    assert HeroCaptainRequest.objects.get(player=first).status == RS.REVOKED
    hero_draft.decide(flip.pk, captain(flip, "A"), None)
    assert fresh(flip).hero_drafter_of("A") == captain(flip, "A")


def test_only_a_team_leader_decides_and_leaders_do_not_ask(flip: Match) -> None:
    alex, bo = teammates(flip, "A")[:2]
    hero_draft.request(flip.pk, alex)
    with pytest.raises(NotAllowed):
        hero_draft.decide(flip.pk, bo, alex.pk)
    with pytest.raises(InvalidAction):
        hero_draft.decide(flip.pk, captain(flip, "B"), alex.pk)  # Not their team's request.
    assert fresh(flip).hero_drafter_of("B") == captain(flip, "B")
    with pytest.raises(InvalidAction):
        hero_draft.request(flip.pk, captain(flip, "A"))
    with pytest.raises(InvalidAction, match="You've asked"):
        hero_draft.request(flip.pk, alex)
    with pytest.raises(InvalidAction):
        hero_draft.decide(flip.pk, captain(flip, "A"), bo.pk)  # Bo never asked.


def test_who_drafts_is_locked_once_the_hero_draft_starts(flip: Match) -> None:
    alex, bo = teammates(flip, "A")[:2]
    hero_draft.request(flip.pk, alex)
    match = to_team_a_turn(flip)
    assert HeroCaptainRequest.objects.get(player=alex).status == RS.LAPSED
    with pytest.raises(StaleAction, match="drafts heroes for your team"):
        hero_draft.request(match.pk, bo)
    with pytest.raises(StaleAction):
        hero_draft.decide(match.pk, captain(match, "A"), alex.pk)
    assert fresh(match).hero_drafter_of("A") == captain(match, "A")


def test_an_accepted_drafter_is_a_pseudo_captain(flip: Match) -> None:
    match = settle_coinflip_for(flip, hk_team="A")
    assert match.status == Status.TEAM_CONFIRM
    alex = teammates(match, "A")[0]
    hero_draft.request(match.pk, alex)
    request = HeroCaptainRequest.objects.get(player=alex)
    hero_draft.answer_request(request.pk, captain(match, "A"), True)
    assert fresh(match).is_team_leader("A", alex.pk)
    draft.confirm_teams(match.pk, alex)  # The captain's Teams ready, done by the drafter.
    match = fresh(match)
    assert match.status == Status.TEAM_CONFIRM
    draft.confirm_teams(match.pk, captain(match, "B"))
    assert fresh(match).status == Status.CHAMPION_DRAFT
    assert swaps.own_options(fresh(match).pk, alex)  # The drafter can offer a swap too.


def test_a_hero_drafter_stays_put_in_a_swap(flip: Match) -> None:
    match = settle_coinflip_for(flip, hk_team="A")
    assert match.status == Status.TEAM_CONFIRM
    alex = teammates(match, "A")[0]
    hero_draft.request(match.pk, alex)
    hero_draft.decide(match.pk, captain(match, "A"), alex.pk)
    bo = teammates(match, "B")[0]
    with pytest.raises(InvalidAction, match="drafters stay put"):
        swaps.propose(match.pk, captain(match, "A"), alex.pk, bo.pk)


def test_a_subbed_out_hero_captain_hands_it_back_and_the_sub_does_not_inherit(
    flip: Match,
) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    hero_draft.decide(flip.pk, captain(flip, "A"), alex.pk)
    sub = make_player(77)
    lobby.substitute_live(flip.pk, alex, sub, None)
    match = fresh(flip)
    assert match.hero_drafter_of("A") == captain(match, "A")
    assert match.hero_captain_a_id is None


# --- Preferences --------------------------------------------------------------------------------


def test_the_champion_draft_asks_everyone_but_the_drafter(flip: Match) -> None:
    match = to_team_a_turn(flip)
    rows = HeroPreference.objects.filter(match=match)
    assert rows.count() == 10  # Twelve players, less each team's captain/drafter.
    assert not rows.filter(player=captain(match, "A")).exists()
    assert not rows.filter(player=captain(match, "B")).exists()
    assert OutboxEffect.objects.filter(match=match, kind="hero_preference_request").count() == 10


def test_a_free_form_preference_reaches_the_drafter(flip: Match) -> None:
    alex, bo = teammates(flip, "A")[:2]
    hero_draft.request(flip.pk, alex)
    hero_draft.decide(flip.pk, captain(flip, "A"), alex.pk)
    match = to_team_a_turn(flip)
    hero_draft.set_preference_text(match.pk, bo, "Haze first, then Seven. Ban Wraith.")
    preference = HeroPreference.objects.get(match=match, player=bo)
    assert preference.text == "Haze first, then Seven. Ban Wraith."
    assert preference.submitted_at is not None
    note = hero_draft.digest(match.pk, "A")
    assert note is not None and note.discord_user_id == alex.discord_user_id
    assert f"**{bo.display_name}**: Haze first, then Seven. Ban Wraith." in note.text
    effects = OutboxEffect.objects.filter(match=match, kind="hero_digest")
    assert effects.exists()
    for effect in effects:
        assert effect.payload == {"team": "A"}


def test_the_drafter_does_not_send_a_preference(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    hero_draft.decide(flip.pk, captain(flip, "A"), alex.pk)
    match = to_team_a_turn(flip)
    with pytest.raises(InvalidAction, match="You draft"):
        hero_draft.set_preference_text(match.pk, alex, "Haze")


def test_preferences_close_with_the_hero_draft(flip: Match) -> None:
    match = to_team_a_turn(flip)
    bo = teammates(match, "A")[0]
    Match.objects.filter(pk=match.pk).update(status=Status.LOBBY_CODE)
    with pytest.raises(StaleAction):
        hero_draft.set_preference_text(match.pk, bo, "Haze")
    assert hero_draft.digest(match.pk, "A") is None


# --- Cards and the board ------------------------------------------------------------------------


def test_the_board_has_no_heroes_button_and_offers_the_request(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    text = text_of(flip)
    assert "Hero draft" in text and "hero_request" in text and "hero_decide" in text
    assert "heroes_open" not in text
    view = render_board(boards.board_state(flip.pk)).to_components()
    assert count_components(view) <= MAX_COMPONENTS


def test_the_decision_card_and_preference_dm_fit(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    decision = hero_draft.decision(flip.pk, captain(flip, "A"))
    card = render_decision(flip.pk, decision).to_components()
    assert f"hero_approve:{flip.pk}:{alex.pk}" in str(card) and "hero_keep" in str(card)
    match = to_team_a_turn(flip)
    bo = teammates(match, "A")[1]
    pref = HeroPreference.objects.get(match=match, player=bo)
    view = render_preference_request(hero_draft.preference_request(pref.pk)).to_components()
    assert "hero_preference_open" in str(view)
    assert count_components(view) <= MAX_COMPONENTS


def test_the_board_names_the_hero_drafter_through_the_draft(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    hero_draft.decide(flip.pk, captain(flip, "A"), alex.pk)
    match = to_team_a_turn(flip)
    state = boards.board_state(match.pk)
    assert state.acting_captain_name == alex.display_name
    text = str(render_board(state).to_components())
    assert f"<@{alex.discord_user_id}>" in text
    assert "heroes_open" not in text
    assert count_components(render_board(state).to_components()) <= MAX_COMPONENTS


# --- The DM, through the effect worker -----------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_the_preference_and_digest_dms_reach_the_right_people(
    wired: Community, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_bot import FakeGateway, drain, popped_match

    monkeypatch.setattr(hero_draft, "DIGEST_DELAY_SECONDS", 0)
    runtime.update(wired, hero_captains=True)
    gateway = FakeGateway()
    match = run_player_draft(vote_captains(ready_all(popped_match(wired, gateway))))
    drain(gateway)
    gateway.dms.clear()
    alex, bo = teammates(match, "A")[:2]
    hero_draft.request(match.pk, alex)
    hero_draft.decide(match.pk, captain(match, "A"), alex.pk)
    match = to_team_a_turn(match)
    drain(gateway)
    requested = {user_id for user_id, _view in gateway.dms}
    assert bo.discord_user_id in requested
    assert alex.discord_user_id not in requested
    gateway.dms.clear()
    hero_draft.set_preference_text(match.pk, bo, "Haze, then Seven")
    drain(gateway)
    sent = [str(view.to_components()) for user_id, view in gateway.dms]
    assert [user_id for user_id, _view in gateway.dms] == [alex.discord_user_id]
    assert "Haze, then Seven" in sent[0] and bo.display_name in sent[0]
    gateway.dms.clear()
    gateway.closed_dms.add(alex.discord_user_id)
    hero_draft.set_preference_text(match.pk, bo, "Seven first")
    drain(gateway)  # Closed DMs skip it, not retried for ever.
    assert not gateway.dms
    assert not OutboxEffect.objects.filter(kind="hero_digest", status=EffectStatus.PENDING).exists()
