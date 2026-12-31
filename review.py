"""Discord request controls. Bind an approval to a stored message, never to user-supplied text."""

import logging

import discord
from discord import app_commands

from gateway import Problem

LOG = logging.getLogger("zenx.review")
ACTIONS = {"deploy": "Assign IPv4", "addports": "Add ports", "renew": "Renew IPv4"}
PLAN = "4 invites → IPv4 with 20 ports for 28 days\n1 invite → 2 extra ports until expiry\n4 new invites → 28 more days"


async def report(interaction: discord.Interaction, error: Exception):
    cause = getattr(error, "original", error)
    if isinstance(cause, app_commands.CheckFailure):
        text = "You don't have permission to do that on this server."
    elif isinstance(cause, Problem):
        text = str(cause)
    else:
        LOG.error("Discord action failed (%s). Check /leases and the gateway.", type(cause).__name__)
        text = "Action failed. Staff should check /leases and the gateway before trying again."
    if interaction.response.is_done():
        await interaction.edit_original_response(content=text)
    else:
        await interaction.response.send_message(text, ephemeral=True)


class Verify(discord.ui.Modal):
    def __init__(self, bot, message_id: int, action: str, owner: int):
        super().__init__(title=ACTIONS[action], timeout=300)
        self.bot = bot
        self.message_id = message_id
        self.owner = owner
        self.action = action
        used = bot.service.book.spent(owner)
        self.total = discord.ui.TextInput(placeholder="Total from your invite tracker", max_length=9)
        self.add_item(
            discord.ui.Label(
                text="Verified lifetime invites",
                description=f"Member {owner} has spent {used}. Include those in the total.",
                component=self.total,
            )
        )
        if action == "addports":
            self.pairs = discord.ui.TextInput(default="1", max_length=4)
            self.add_item(
                discord.ui.Label(
                    text="Number of port pairs",
                    description="1 invite buys 2 ports. The expiry stays the same.",
                    component=self.pairs,
                )
            )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            verified = int(self.total.value)
            pairs = int(self.pairs.value) if self.action == "addports" else 1
            if verified < 0:
                raise ValueError
        except ValueError:
            raise Problem("Enter whole, positive invite and pair counts.") from None
        # Access, request state, membership and budget are all checked again at submission.
        await self.bot.approve(interaction, self.action, self.owner, verified, pairs, self.message_id)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await report(interaction, error)


class Review(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction):
        self.bot.require_staff(interaction)
        if interaction.channel_id != self.bot.log_id:
            raise Problem("Open this request in the configured staff channel.")
        return True

    async def choose(self, interaction: discord.Interaction, action: str):
        message_id = interaction.message.id
        member = self.bot.service.book.requester(message_id)
        await interaction.response.send_modal(Verify(self.bot, message_id, action, member))

    @discord.ui.button(label="Assign IPv4", style=discord.ButtonStyle.success, custom_id="zenx:deploy")
    async def deploy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.choose(interaction, "deploy")

    @discord.ui.button(label="Add ports", style=discord.ButtonStyle.primary, custom_id="zenx:addports")
    async def addports(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.choose(interaction, "addports")

    @discord.ui.button(label="Renew", style=discord.ButtonStyle.secondary, custom_id="zenx:renew")
    async def renew(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.choose(interaction, "renew")

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger, custom_id="zenx:decline")
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.bot.decline(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await report(interaction, error)
