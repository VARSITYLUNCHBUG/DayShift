from __future__ import annotations

import contextlib
from typing import Any

import discord
from discord import ButtonStyle
from discord.ui import ActionRow, Container, LayoutView, TextDisplay

from bot.db import db
from bot.handlers.common import actor
from bot.renderers.board import render_voice_dm
from bot.renderers.heroes import note
from bot.routing import Context, RouteButton, handles, reply
from league.domain.errors import InvalidAction
from league.models import Match
from league.models.matches import ResourceKind
from league.services import captain_requests, effects, lobby


def _match_channel_url(match_id: int) -> str | None:
    guild_id = Match.objects.filter(pk=match_id).values_list(
        "community__discord_guild_id", flat=True
    )[0]
    channel_id = effects.resource_id(match_id, ResourceKind.TEXT)
    return f"https://discord.com/channels/{guild_id}/{channel_id}" if channel_id else None


@handles("ready")
async def ready(ctx: Context) -> None:
    await ctx.interaction.response.defer()
    from_dm = ctx.interaction.guild_id is None
    await db(lobby.mark_ready, ctx.match_id, await actor(ctx.interaction), from_dm=from_dm)
    if from_dm:
        # From the DM: the DM itself turns into the answer, so its Ready can't be pressed again.
        view = render_voice_dm(
            ctx.match_id,
            None,
            heading="✅ You're ready",
            body="Wait in the Waiting Room and keep an eye on the board.",
            channel_url=await db(_match_channel_url, ctx.match_id),
        )
        with contextlib.suppress(discord.HTTPException):
            await ctx.interaction.edit_original_response(view=view)


@handles("captain_vote")
async def captain_vote(ctx: Context) -> None:
    await ctx.interaction.response.defer(ephemeral=True, thinking=True)
    chosen = await db(
        lobby.cast_captain_votes,
        ctx.match_id,
        await actor(ctx.interaction),
        [int(value) for value in ctx.values],
    )
    names = " and ".join(f"**{player.display_name}**" for player in chosen)
    await reply(ctx.interaction, f"You voted for {names}. Vote again to change it.")


@handles("checkin")
async def checkin(ctx: Context) -> None:
    """A captain's I'm here, before the player draft."""
    await ctx.interaction.response.defer()
    await db(lobby.check_in, ctx.match_id, await actor(ctx.interaction))


@handles("want_captain")
async def want_captain(ctx: Context) -> None:
    """Show the elected captains a player can ask to hand over the captaincy."""
    await ctx.interaction.response.defer(ephemeral=True, thinking=True)
    choices = await db(captain_requests.choices, ctx.match_id, await actor(ctx.interaction))
    if not choices:
        await reply(ctx.interaction, "There's no captain to ask.")
        return
    buttons = [
        RouteButton(
            "captain_ask",
            ctx.match_id,
            choice.player_id,
            label=choice.team_name[:80],
            style=ButtonStyle.primary,
        )
        for choice in choices
    ]
    box: Container[Any] = Container(
        TextDisplay(
            "Who should hand over the captaincy? They get a DM to accept or deny. Accepting "
            "makes you the captain for that team; they become an ordinary player."
        ),
        ActionRow(*buttons),
    )
    view = LayoutView(timeout=None)
    view.add_item(box)
    await ctx.interaction.followup.send(view=view, ephemeral=True)


@handles("captain_ask")
async def captain_ask(ctx: Context) -> None:
    await ctx.interaction.response.defer(ephemeral=True, thinking=True)
    if not ctx.arg.isdigit():
        raise InvalidAction("Choose a captain.")
    request = await db(
        captain_requests.request, ctx.match_id, await actor(ctx.interaction), int(ctx.arg)
    )
    await reply(
        ctx.interaction,
        f"Asked **{request.target.display_name}**. They have a DM to accept or deny.",
    )


async def _answer_captain_request(ctx: Context, accept: bool) -> None:
    await ctx.interaction.response.defer()
    name = await db(captain_requests.answer, int(ctx.arg), await actor(ctx.interaction), accept)
    text = (
        f"You accepted **{name}**. They are the captain now; press **I'm here** on the board."
        if accept
        else f"You declined **{name}**. You stay captain."
    )
    await ctx.interaction.edit_original_response(view=note(text))


@handles("captain_accept")
async def captain_accept(ctx: Context) -> None:
    await _answer_captain_request(ctx, True)


@handles("captain_decline")
async def captain_decline(ctx: Context) -> None:
    await _answer_captain_request(ctx, False)
