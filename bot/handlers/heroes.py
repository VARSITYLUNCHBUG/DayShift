"""Hero draft captains and hero preferences. Every card here is private to whoever pressed, and
every click is checked again by the league under the match lock, so an old card is safe."""

from __future__ import annotations

from bot.db import db
from bot.handlers.common import actor
from bot.renderers.heroes import note, render_decision, render_heroes
from bot.routing import Context, handles, reply
from league.domain.errors import InvalidAction
from league.services import hero_draft


@handles("hero_request")
async def hero_request(ctx: Context) -> None:
    """A teammate's Ask to draft heroes."""
    await ctx.interaction.response.defer(ephemeral=True, thinking=True)
    await db(hero_draft.request, ctx.match_id, await actor(ctx.interaction))
    await reply(
        ctx.interaction,
        "Asked. Your captain chooses who drafts heroes before the hero draft starts.",
    )


@handles("hero_decide")
async def hero_decide(ctx: Context) -> None:
    """The captain's private card: who has asked, and who drafts now."""
    await ctx.interaction.response.defer(ephemeral=True, thinking=True)
    decision = await db(hero_draft.decision, ctx.match_id, await actor(ctx.interaction))
    await ctx.interaction.followup.send(
        view=render_decision(ctx.match_id, decision), ephemeral=True
    )


async def _decide(ctx: Context, player_id: int | None) -> None:
    await ctx.interaction.response.defer()
    name = await db(hero_draft.decide, ctx.match_id, await actor(ctx.interaction), player_id)
    text = (
        "You draft heroes for your team."
        if player_id is None
        else f"**{name}** drafts heroes for your team."
    )
    await ctx.interaction.edit_original_response(
        view=note(f"{text} You can change it until the hero draft starts.")
    )


@handles("hero_approve")
async def hero_approve(ctx: Context) -> None:
    """The captain approves one teammate who asked. The arg is their player ID."""
    if not ctx.arg.isdigit():
        raise InvalidAction("That button is no longer available.")
    await _decide(ctx, int(ctx.arg))


@handles("hero_keep")
async def hero_keep(ctx: Context) -> None:
    """The captain keeps the hero draft, or takes it back."""
    await _decide(ctx, None)


@handles("heroes_open")
async def heroes_open(ctx: Context) -> None:
    """The board's Heroes button: your three, and your team's."""
    await ctx.interaction.response.defer(ephemeral=True, thinking=True)
    player = await actor(ctx.interaction)
    view = await db(hero_draft.team_view, ctx.match_id, player)
    await ctx.interaction.followup.send(view=render_heroes(view, player.pk), ephemeral=True)


async def _redraw(ctx: Context) -> None:
    player = await actor(ctx.interaction)
    view = await db(hero_draft.team_view, ctx.match_id, player)
    await ctx.interaction.edit_original_response(view=render_heroes(view, player.pk))


@handles("heroes_refresh")
async def heroes_refresh(ctx: Context) -> None:
    await ctx.interaction.response.defer()
    await _redraw(ctx)


@handles("wish_pick")
async def wish_pick(ctx: Context) -> None:
    """One of the card's selects. The arg is "<rank>.<half>"; the value is the hero."""
    await ctx.interaction.response.defer()
    rank = int(ctx.arg.split(".", 1)[0])
    if not ctx.values or not ctx.values[0].isdigit():
        raise InvalidAction("Choose a hero.")
    player = await actor(ctx.interaction)
    await db(hero_draft.set_preference, ctx.match_id, player, rank, int(ctx.values[0]))
    await _redraw(ctx)


@handles("wish_clear")
async def wish_clear(ctx: Context) -> None:
    await ctx.interaction.response.defer()
    await db(hero_draft.clear_preferences, ctx.match_id, await actor(ctx.interaction))
    await _redraw(ctx)
