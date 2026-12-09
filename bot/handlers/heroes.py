"""Hero draft captains and free-form hero preferences. Every card here is private to whoever
pressed or was DM'd, and every click is checked again by the league under the match lock."""

from __future__ import annotations

from typing import Any

import discord
from discord import Interaction

from bot.db import db
from bot.handlers.common import actor, checked_actor
from bot.renderers.heroes import note, render_decision, render_preference_saved
from bot.routing import Context, guarded, handles, reply
from league.domain.errors import InvalidAction
from league.models import Player
from league.services import hero_draft


@handles("hero_request")
async def hero_request(ctx: Context) -> None:
    """A teammate's Ask to draft heroes."""
    await ctx.interaction.response.defer(ephemeral=True, thinking=True)
    await db(hero_draft.request, ctx.match_id, await actor(ctx.interaction))
    await reply(
        ctx.interaction,
        "Asked. Your team's leader has a DM to accept or deny before the hero draft starts.",
    )


@handles("hero_decide")
async def hero_decide(ctx: Context) -> None:
    """The leader's private card: who has asked, and who drafts now."""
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
    """The leader approves one teammate who asked. The arg is their player ID."""
    if not ctx.arg.isdigit():
        raise InvalidAction("That button is no longer available.")
    await _decide(ctx, int(ctx.arg))


@handles("hero_keep")
async def hero_keep(ctx: Context) -> None:
    """The leader keeps the hero draft, or takes it back."""
    await _decide(ctx, None)


async def _answer(ctx: Context, accept: bool) -> None:
    await ctx.interaction.response.defer()
    name = await db(hero_draft.answer_request, int(ctx.arg), await actor(ctx.interaction), accept)
    text = (
        f"You accepted **{name}**. They draft your team's heroes and get the captain's other "
        "duties."
        if accept
        else f"You declined **{name}**. You keep the hero draft."
    )
    await ctx.interaction.edit_original_response(view=note(text))


@handles("hero_accept")
async def hero_accept(ctx: Context) -> None:
    """The Accept button in the leader's hero draft request DM."""
    await _answer(ctx, True)


@handles("hero_decline")
async def hero_decline(ctx: Context) -> None:
    """The Decline button in the leader's hero draft request DM."""
    await _answer(ctx, False)


class HeroPreferenceModal(discord.ui.Modal, title="Your hero preference"):
    preference: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Heroes you'd like",
        style=discord.TextStyle.paragraph,
        max_length=hero_draft.MAX_PREFERENCE_LENGTH,
        placeholder="Names, bans, and the order you'd pick them",
    )

    def __init__(self, match_id: int, player: Player) -> None:
        super().__init__(timeout=900)
        self.match_id = match_id
        self.player = player

    async def on_submit(self, interaction: Interaction[Any]) -> None:
        async def submit() -> None:
            text = str(self.preference.value or "").strip()
            await interaction.response.defer(ephemeral=True, thinking=True)
            await db(hero_draft.set_preference_text, self.match_id, self.player, text)
            await interaction.edit_original_response(
                view=render_preference_saved(self.match_id, text)
            )

        await guarded(interaction, submit)


@handles("hero_preference_open")
async def hero_preference_open(ctx: Context) -> None:
    """The button in the preference DM: open a free-form text box."""
    player = await checked_actor(ctx.interaction, hero_draft.can_set_preference, ctx.match_id)
    await ctx.interaction.response.send_modal(HeroPreferenceModal(ctx.match_id, player))
