"""Asking an elected captain to hand over the captaincy during check-in."""

from __future__ import annotations

import pytest

from bot.renderers.board import render_board
from bot.renderers.heroes import render_captain_request
from league.domain.engine import Status
from league.domain.errors import InvalidAction, NotAllowed, StaleAction
from league.models import CaptainRequest, Match, OutboxEffect, Player
from league.models.captain_requests import CaptainRequestStatus as RS
from league.services import boards, captain_requests
from tests.helpers import fresh, ready_all, vote_only


@pytest.fixture
def checkin(popped: Match) -> Match:
    match = vote_only(ready_all(popped))
    assert match.status == Status.CAPTAIN_CHECKIN
    return match


def challenger(match: Match) -> Player:
    return (
        fresh(match)
        .participants.filter(team="", is_captain=False, is_active=True)
        .select_related("player")
        .first()
        .player
    )


def test_a_player_can_ask_a_captain_and_the_captain_gets_a_dm(checkin: Match) -> None:
    player = challenger(checkin)
    target = checkin.captain_of("A")
    choices = captain_requests.choices(checkin.pk, player)
    assert {choice.player_id for choice in choices} == {
        checkin.captain_of("A").player_id,
        checkin.captain_of("B").player_id,
    }
    row = captain_requests.request(checkin.pk, player, target.player_id)
    assert CaptainRequest.objects.get(pk=row.pk).status == RS.PENDING
    info = captain_requests.request_dm(row.pk)
    assert info.pending and info.recipient_user_id == target.player.discord_user_id
    view = str(render_captain_request(info).to_components())
    assert f"captain_accept:{checkin.pk}:{row.pk}" in view and "captain_decline" in view
    assert OutboxEffect.objects.filter(kind="captain_request_dm").exists()


def test_accepting_replaces_the_captain(checkin: Match) -> None:
    player = challenger(checkin)
    target = checkin.captain_of("A")
    row = captain_requests.request(checkin.pk, player, target.player_id)
    captain_requests.answer(row.pk, target.player, True)
    match = fresh(checkin)
    new = match.participants.get(player=player)
    old = match.participants.get(player=target.player)
    assert new.is_captain and new.team == "A" and new.checked_in_at is None
    assert not old.is_captain and old.team == "" and old.checked_in_at is None
    assert match.captain_of("A").player == player


def test_declining_keeps_the_captain(checkin: Match) -> None:
    player = challenger(checkin)
    target = checkin.captain_of("A")
    row = captain_requests.request(checkin.pk, player, target.player_id)
    captain_requests.answer(row.pk, target.player, False)
    match = fresh(checkin)
    assert match.captain_of("A").player == target.player
    assert CaptainRequest.objects.get(pk=row.pk).status == RS.DECLINED


def test_only_the_target_can_answer_and_only_a_player_can_ask(checkin: Match) -> None:
    player = challenger(checkin)
    target = checkin.captain_of("A")
    other = checkin.captain_of("B")
    row = captain_requests.request(checkin.pk, player, target.player_id)
    with pytest.raises(NotAllowed):
        captain_requests.answer(row.pk, other.player, True)
    with pytest.raises(InvalidAction):
        captain_requests.request(checkin.pk, target.player, other.player_id)


def test_one_pending_request_per_player_and_it_lapses_at_the_draft(checkin: Match) -> None:
    player = challenger(checkin)
    target = checkin.captain_of("A")
    captain_requests.request(checkin.pk, player, target.player_id)
    with pytest.raises(InvalidAction, match="already asked"):
        captain_requests.request(checkin.pk, player, checkin.captain_of("B").player_id)
    from league.services import lobby

    lobby.begin_player_draft(fresh(checkin), source="user")
    assert CaptainRequest.objects.get(requester=player).status == RS.LAPSED
    with pytest.raises(StaleAction):
        captain_requests.request(checkin.pk, player, target.player_id)


def test_the_board_offers_the_asking_button(checkin: Match) -> None:
    text = str(render_board(boards.board_state(checkin.pk)).to_components())
    assert "I want to captain" in text and "want_captain" in text
