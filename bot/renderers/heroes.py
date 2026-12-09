"""Private hero draft and captaincy-request cards. Pure: no I/O. Only ever sent as DMs or
ephemeral messages."""

from __future__ import annotations

from typing import Any

from discord import ButtonStyle
from discord.ui import ActionRow, Container, LayoutView, TextDisplay

from bot.renderers import style
from bot.routing import RouteButton
from league.services.captain_requests import RequestDm as CaptainRequestDm
from league.services.hero_draft import Decision, PreferenceRequest
from league.services.hero_draft import RequestDm as HeroRequestDm


def _card(*items: Any) -> LayoutView:
    view = LayoutView(timeout=None)
    view.add_item(Container(*items, accent_colour=style.LOBBY_COLOUR))
    return view


def note(text: str) -> LayoutView:
    return _card(TextDisplay(text))


def render_decision(match_id: int, decision: Decision) -> LayoutView:
    """The leader's answer: approve one teammate who asked, or keep the hero draft."""
    now = (
        "You draft heroes for your team."
        if decision.drafter_is_captain
        else f"**{decision.drafter_name}** drafts heroes for your team."
    )
    lines = [f"### Who drafts your team's heroes?\n{now}"]
    if decision.asking:
        names = ", ".join(asker.name for asker in decision.asking)
        lines.append(f"Asked to: {names}. Choose one, or keep it yourself.")
    else:
        lines.append("Nobody has asked yet.")
    lines.append("-# You can change it until the hero draft starts. Then it's locked.")
    items: list[Any] = [TextDisplay("\n".join(lines))]
    buttons = [
        RouteButton(
            "hero_approve",
            match_id,
            asker.player_id,
            label=f"{asker.name}"[:80],
            style=ButtonStyle.primary,
        )
        for asker in decision.asking
    ]
    keep = "Keep it myself" if decision.drafter_is_captain else "Take it back"
    buttons.append(RouteButton("hero_keep", match_id, label=keep))
    for start in range(0, len(buttons), 5):
        items.append(ActionRow(*buttons[start : start + 5]))
    return _card(*items)


def render_hero_request(request: HeroRequestDm) -> LayoutView:
    """The team leader's DM: accept or decline a teammate's Ask to draft heroes."""
    if not request.pending:
        return note("That hero draft request has already been answered.")
    lines = [
        "### Hero draft request",
        f"**{request.requester_name}** asked to draft heroes for **{request.team_name}**.",
        "Accept and they make every ban and pick. They also get the captain's other duties. "
        "Decline and you keep the hero draft.",
        "-# You can change it until the hero draft starts.",
    ]
    return _card(
        TextDisplay("\n".join(lines)),
        ActionRow(
            RouteButton(
                "hero_accept",
                request.match_id,
                request.request_id,
                label="Accept",
                style=ButtonStyle.success,
            ),
            RouteButton("hero_decline", request.match_id, request.request_id, label="Decline"),
        ),
    )


def render_captain_request(request: CaptainRequestDm) -> LayoutView:
    """The elected captain's DM: accept or decline a captaincy request."""
    if not request.pending:
        return note("That captaincy request has already been answered.")
    return _card(
        TextDisplay(
            "### Captaincy request\n"
            f"**{request.requester_name}** wants to captain **{request.team_name}**.\n"
            "Accept and they take your team slot for the player draft; you become an ordinary "
            "player. Decline and you stay captain."
        ),
        ActionRow(
            RouteButton(
                "captain_accept",
                request.match_id,
                request.request_id,
                label="Accept",
                style=ButtonStyle.success,
            ),
            RouteButton("captain_decline", request.match_id, request.request_id, label="Decline"),
        ),
    )


def render_preference_request(request: PreferenceRequest) -> LayoutView:
    """The DM asking one player for a free-form hero preference."""
    if not request.pending:
        return note("The hero draft is over, so there's no preference to set.")
    return _card(
        TextDisplay(
            "### Hero preference\n"
            f"The hero draft has started for **{request.team_name}**. "
            f"**{request.drafter_name}** is drafting and sees what you send.\n"
            "Which heroes would you like to play, or have banned? Write anything useful: "
            "names, roles, or the order you'd pick them."
        ),
        ActionRow(
            RouteButton(
                "hero_preference_open",
                request.match_id,
                label="Set hero preference",
                style=ButtonStyle.primary,
            )
        ),
    )


def render_preference_saved(match_id: int, text: str) -> LayoutView:
    """The preference DM after its answer: show what was sent, and let them change it."""
    return _card(
        TextDisplay(
            f"### Hero preference sent\n{text}\n-# You can change this until the draft ends."
        ),
        ActionRow(
            RouteButton("hero_preference_open", match_id, label="Change preference"),
        ),
    )
