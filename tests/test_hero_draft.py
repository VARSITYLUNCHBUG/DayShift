"""Hero draft captains and hero preferences (league/services/hero_draft.py)."""

from __future__ import annotations

import pytest

from bot.renderers.board import render_board
from bot.renderers.heroes import render_decision, render_heroes
from league.domain.draft_plan import build_plan, team_for_role
from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import Champion, Community, HeroCaptainRequest, Match, OutboxEffect, Player
from league.models.hero_draft import HeroRequestStatus as RS
from league.services import boards, draft, hero_draft, lobby, runtime, swaps
from league.services.effects import lane_of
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
from tests.test_bot import MAX_COMPONENTS, count_components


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
    assert "hero_request" not in text_of(match) and "heroes_open" not in text_of(match)


# --- Asking, and the captain's answer ---------------------------------------------------------


def test_the_captain_chooses_and_then_only_that_player_drafts_heroes(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    decision = hero_draft.decision(flip.pk, captain(flip, "A"))
    assert decision.drafter_is_captain and [a.name for a in decision.asking] == [alex.display_name]
    assert hero_draft.decide(flip.pk, captain(flip, "A"), alex.pk) == alex.display_name
    match = to_team_a_turn(flip)
    assert acting_captain(match) == alex
    champion = draft.available_champions(match)[0]
    with pytest.raises(NotAllowed, match="drafts heroes for your team"):
        draft.choose_champion(match.pk, captain(match, "A"), match.step_index, champion)
    draft.choose_champion(match.pk, alex, match.step_index, champion)
    assert fresh(match).draft_actions.get(target_champion_id=champion).actor == alex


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


def test_only_the_captain_decides_and_the_captain_does_not_ask(flip: Match) -> None:
    alex, bo = teammates(flip, "A")[:2]
    hero_draft.request(flip.pk, alex)
    with pytest.raises(NotAllowed):
        hero_draft.decide(flip.pk, bo, alex.pk)
    with pytest.raises(InvalidAction):
        hero_draft.decide(flip.pk, captain(flip, "B"), alex.pk)  # Not their team's.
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


def test_a_swapped_hero_captain_hands_it_back(flip: Match) -> None:
    match = settle_coinflip_for(flip, hk_team="A")
    assert match.status == Status.TEAM_CONFIRM
    alex = teammates(match, "A")[0]
    hero_draft.request(match.pk, alex)
    hero_draft.decide(match.pk, captain(match, "A"), alex.pk)
    bo = teammates(match, "B")[0]
    swap = swaps.propose(match.pk, captain(match, "A"), alex.pk, bo.pk)
    swaps.answer(match.pk, captain(match, "B"), swap.pk, True)
    match = fresh(match)
    assert match.hero_captain_a_id is None
    assert match.hero_drafter_of("A") == captain(match, "A")
    assert match.hero_drafter_of("B") == captain(match, "B")  # Alex doesn't draft for B.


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


def _heroes(match: Match, count: int) -> list[int]:
    return list(fresh(match).champion_pool[:count])


def _mine(match: Match, player: Player) -> list[int]:
    return [h.champion_id for h in hero_draft.team_view(match.pk, player).mine]


def test_preferences_are_ranked_and_move_rather_than_repeat(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    a, b, c, d = _heroes(flip, 4)
    hero_draft.set_preference(flip.pk, alex, 1, a)
    hero_draft.set_preference(flip.pk, alex, 2, b)
    hero_draft.set_preference(flip.pk, alex, 3, c)
    assert _mine(flip, alex) == [a, b, c]
    hero_draft.set_preference(flip.pk, alex, 1, c)  # Already 3rd: it moves up.
    assert _mine(flip, alex) == [c, a, b]
    hero_draft.set_preference(flip.pk, alex, 2, d)  # A fourth: the last falls off.
    assert _mine(flip, alex) == [c, d, a]
    hero_draft.clear_preferences(flip.pk, alex)
    assert _mine(flip, alex) == []


def test_only_your_own_team_sees_your_preferences(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.set_preference(flip.pk, alex, 1, _heroes(flip, 1)[0])
    view = hero_draft.team_view(flip.pk, teammates(flip, "A")[1])
    assert [row.name for row in view.set_by] == [alex.display_name]
    other = hero_draft.team_view(flip.pk, teammates(flip, "B")[0])
    assert other.set_by == []  # Team B's view is team B's.
    with pytest.raises(InvalidAction):
        hero_draft.team_view(flip.pk, make_player(99))  # Not in the match.


def test_the_board_never_shows_preferences(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero = Champion.objects.get(pk=_heroes(flip, 1)[0])
    hero_draft.set_preference(flip.pk, alex, 1, hero.pk)
    text = text_of(flip)
    assert "Hero draft" in text and "heroes_open" in text and "hero_request" in text
    assert hero.name not in text.split("Hero draft", 1)[1]  # Nothing past the coinflip names it.


# --- The digest --------------------------------------------------------------------------------


def test_the_digest_goes_to_whoever_drafts_and_names_no_heroes_in_the_outbox(
    flip: Match,
) -> None:
    alex, bo = teammates(flip, "A")[:2]
    assert hero_draft.digest(flip.pk, "A") is None  # Nobody has set any yet.
    hero = Champion.objects.get(pk=_heroes(flip, 1)[0])
    hero_draft.set_preference(flip.pk, bo, 1, hero.pk)
    note = hero_draft.digest(flip.pk, "A")
    assert note is not None and note.discord_user_id == captain(flip, "A").discord_user_id
    assert f"**{bo.display_name}**: 1. {hero.name}" in note.text
    assert alex.display_name in note.text  # Not set yet.
    effects = OutboxEffect.objects.filter(match=flip, kind="hero_digest")
    assert effects.exists()
    for effect in effects:
        assert effect.payload == {"team": "A"}
        assert lane_of(effect) == f"heroes:{flip.pk}"
    hero_draft.request(flip.pk, alex)
    hero_draft.decide(flip.pk, captain(flip, "A"), alex.pk)
    note = hero_draft.digest(flip.pk, "A")
    assert note is not None and note.discord_user_id == alex.discord_user_id


def test_banned_heroes_are_struck_through_in_the_digest(flip: Match) -> None:
    bo = teammates(flip, "A")[1]
    match = to_team_a_turn(flip)
    hero = Champion.objects.get(pk=draft.available_champions(match)[0])
    hero_draft.set_preference(match.pk, bo, 1, hero.pk)
    draft.choose_champion(match.pk, acting_captain(match), match.step_index, hero.pk)
    note = hero_draft.digest(match.pk, "A")
    assert note is not None and f"~~{hero.name}~~" in note.text


def test_after_the_hero_draft_there_is_no_digest_and_no_card(flip: Match) -> None:
    bo = teammates(flip, "A")[1]
    hero_draft.set_preference(flip.pk, bo, 1, _heroes(flip, 1)[0])
    Match.objects.filter(pk=flip.pk).update(status=Status.LOBBY_CODE)
    assert hero_draft.digest(flip.pk, "A") is None
    with pytest.raises(StaleAction):
        hero_draft.team_view(flip.pk, bo)


# --- Cards and the board -----------------------------------------------------------------------


def test_the_cards_fit_and_route(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    decision = hero_draft.decision(flip.pk, captain(flip, "A"))
    card = render_decision(flip.pk, decision).to_components()
    assert f"hero_approve:{flip.pk}:{alex.pk}" in str(card) and "hero_keep" in str(card)
    view = render_heroes(hero_draft.team_view(flip.pk, alex), alex.pk).to_components()
    assert count_components(view) <= MAX_COMPONENTS
    assert str(view).count("wish_pick") == 3 * 2  # Three ranks, the roster in two selects.


def test_the_board_names_the_hero_captain_through_the_draft(flip: Match) -> None:
    alex = teammates(flip, "A")[0]
    hero_draft.request(flip.pk, alex)
    hero_draft.decide(flip.pk, captain(flip, "A"), alex.pk)
    match = to_team_a_turn(flip)
    state = boards.board_state(match.pk)
    assert state.acting_captain_name == alex.display_name
    text = str(render_board(state).to_components())
    assert f"<@{alex.discord_user_id}>" in text and "heroes_open" in text
    assert count_components(render_board(state).to_components()) <= MAX_COMPONENTS
