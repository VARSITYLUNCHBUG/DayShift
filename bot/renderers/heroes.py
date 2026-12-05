"""The private hero draft cards: the captain's Hero draft answer, and each player's Heroes card
(their three preferences and their team's). Pure: no I/O. Only ever sent ephemerally."""

from __future__ import annotations

from math import ceil
from typing import Any

from discord import ButtonStyle, SelectOption
from discord.ui import ActionRow, Container, LayoutView, TextDisplay

from bot.renderers import style
from bot.renderers.grid import SELECT_LIMIT
from bot.routing import RouteButton, RouteSelect
from league.models.web import WISHES_PER_PLAYER
from league.services.hero_draft import Decision, HeroChoice, TeamHeroes

RANKS = ("1st", "2nd", "3rd")


def _card(*items: Any) -> LayoutView:
    view = LayoutView(timeout=None)
    view.add_item(Container(*items, accent_colour=style.LOBBY_COLOUR))
    return view


def note(text: str) -> LayoutView:
    return _card(TextDisplay(text))


def render_decision(match_id: int, decision: Decision) -> LayoutView:
    """The captain's answer: approve one teammate who asked, or keep the hero draft."""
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


def _hero_list(heroes: tuple[HeroChoice, ...]) -> str:
    return " ".join(
        f"{rank}. {'~~' + hero.name + '~~' if hero.taken else hero.name}"
        for rank, hero in enumerate(heroes, 1)
    )


def _halves(pool: tuple[HeroChoice, ...]) -> list[list[HeroChoice]]:
    """The roster in as few even, alphabetical groups as Discord's 25-option selects allow."""
    if not pool:
        return []
    count = ceil(len(pool) / SELECT_LIMIT)
    size = ceil(len(pool) / count)
    return [list(pool[start : start + size]) for start in range(0, len(pool), size)]


def _span(group: list[HeroChoice]) -> str:
    first, last = group[0].name[:1].upper(), group[-1].name[:1].upper()
    return first if first == last else f"{first}-{last}"


def render_heroes(view: TeamHeroes, viewer_id: int) -> LayoutView:
    """A player's Heroes card: set your three, and see your team's. Every choice is re-checked by
    the league, so an old card's clicks are safe."""
    mine = _hero_list(view.mine) if view.mine else "none yet"
    drafter = (
        "You draft heroes for your team and see"
        if view.drafter_id == viewer_id
        else f"**{view.drafter_name}** drafts heroes for your team and sees"
    )
    lines = [
        f"### Heroes for {view.team_name}",
        f"Your three: {mine}",
        f"-# {drafter} everyone's. Only your team can see these.",
        "",
        "**Your team**",
    ]
    lines += [f"{row.name}: {_hero_list(row.heroes)}" for row in view.set_by]
    if view.not_set:
        lines.append(f"Not set yet: {', '.join(view.not_set)}.")
    if view.as_of is not None:
        lines.append(f"-# As of {style.relative(view.as_of)}. Refresh to update.")
    items: list[Any] = [TextDisplay("\n".join(lines))]
    if view.can_change:
        current = {rank: hero.champion_id for rank, hero in enumerate(view.mine, 1)}
        groups = _halves(view.pool)
        for rank in range(1, WISHES_PER_PLAYER + 1):
            for half, group in enumerate(groups):
                options = [
                    SelectOption(
                        label=hero.name[:100],
                        value=str(hero.champion_id),
                        default=current.get(rank) == hero.champion_id,
                    )
                    for hero in group
                ]
                placeholder = f"{RANKS[rank - 1]} choice ({_span(group)})"
                items.append(
                    ActionRow(
                        RouteSelect(
                            "wish_pick",
                            view.match_id,
                            f"{rank}.{half}",
                            options=options,
                            placeholder=placeholder,
                        )
                    )
                )
    items.append(
        ActionRow(
            RouteButton("heroes_refresh", view.match_id, label="Refresh"),
            RouteButton("wish_clear", view.match_id, label="Clear mine", style=ButtonStyle.danger),
        )
    )
    return _card(*items)
