"""Discord request controls. Bind an approval to a stored message, never to user-supplied text."""

import logging
import time
from contextlib import suppress

import discord
from discord import app_commands

from discord_access import status
from gateway import Problem
from leases import Lease

LOG = logging.getLogger("zenx.review")
BRAND = "ZenXCloud × VampireNodes"
INVITE_URL = "https://discord.gg/tKa9beGMFs"
PROVIDER = "www.vampirenodes.com"
PROVIDER_URL = f"https://{PROVIDER}"
ACTIONS = {"deploy": "Assign IPv4", "addports": "Add ports", "renew": "Renew IPv4"}
PLAN = "4 invites → IPv4 with 20 ports for 28 days\n1 invite → 2 extra ports until expiry\n4 new invites → 28 more days"


class JoinRequired(Problem):
    """The claimant is missing from the required Vampire Nodes server."""


def branded(card: discord.Embed) -> discord.Embed:
    card.set_author(name=BRAND, url=PROVIDER_URL)
    card.add_field(name="Provider", value=f"[{PROVIDER}]({PROVIDER_URL})", inline=False)
    return card


def request_card(title: str, description: str, *, blocked: bool = False) -> discord.Embed:
    card = discord.Embed(title=title, description=description, colour=0xF2AB42 if blocked else 0x1AB598)
    card.add_field(name="Invite rewards", value=PLAN, inline=False)
    return branded(card)


def join_button() -> discord.ui.View:
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Join Vampire Nodes", url=INVITE_URL))
    return view


async def report(interaction: discord.Interaction, error: Exception):
    cause = getattr(error, "original", error)
    if interaction.type is discord.InteractionType.modal_submit:
        interaction.extras["review_started"] = True
    if isinstance(cause, discord.HTTPException):
        LOG.warning("Discord request failed (%s).", status(cause))
        if cause.code in (10062, 40060):
            # Expired or already acknowledged. A second initial reply cannot succeed.
            return
    try:
        await send_error(interaction, cause)
    except discord.HTTPException as exc:
        LOG.warning("Discord could not deliver the error reply (%s).", status(exc))


async def send_error(interaction: discord.Interaction, cause: Exception):
    if isinstance(cause, JoinRequired):
        instructions = (
            "Join Vampire Nodes, complete any membership screening, then send me `/req` again."
            if interaction.guild_id is None
            else "The recipient must join Vampire Nodes before approval. Share the invite below and retry."
        )
        card = request_card("Vampire Nodes membership required", instructions, blocked=True)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=card, view=join_button())
        else:
            await interaction.response.send_message(embed=card, view=join_button(), ephemeral=True)
        return
    if isinstance(cause, app_commands.CommandOnCooldown):
        text = (
            f"Please wait {int(cause.retry_after) + 1} seconds before requesting your dashboard again."
        )
    elif isinstance(cause, app_commands.CheckFailure):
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


class ConfirmDeletion(discord.ui.View):
    """A private, one-use confirmation for a single lease snapshot."""

    def __init__(self, bot, origin: discord.Interaction, member: discord.Member, row: Lease):
        super().__init__(timeout=60)
        self.bot = bot
        self.origin = origin
        self.admin_id = origin.user.id
        self.member = member
        self.row = row
        self.deadline = time.monotonic() + 60

    def claim(self, interaction: discord.Interaction):
        self.bot.require_staff(interaction, admin_only=True)
        if interaction.user.id != self.admin_id:
            raise Problem("Only the administrator who opened this confirmation can use it.")
        if self.is_finished() or time.monotonic() >= self.deadline:
            raise Problem("This confirmation has ended. Check /leases before starting again.")
        # Claim the prompt before the first await so a double click cannot run it twice.
        self.stop()

    @discord.ui.button(label="Delete IPv4 allocation", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.claim(interaction)
        await interaction.response.edit_message(
            content="Checking the allocation with the gateway…", embed=None, view=None
        )
        await self.bot.delete_ip(interaction, self.member, self.row)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.claim(interaction)
        await interaction.response.edit_message(content="Deletion cancelled.", embed=None, view=None)

    async def on_timeout(self):
        with suppress(discord.HTTPException):
            await self.origin.edit_original_response(
                content="Confirmation expired. Nothing was deleted.", embed=None, view=None
            )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item):
        await report(interaction, error)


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
        interaction.extras["review_started"] = True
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
