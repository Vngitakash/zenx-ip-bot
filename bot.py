"""Start with python bot.py. Use --check or --check-discord for read-only diagnostics."""

import argparse
import asyncio
import io
import logging
import os
import re
import sqlite3
import time
from contextlib import suppress
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from dotenv import load_dotenv

from discord_access import check_discord, register_commands, status
from gateway import Gateway, GatewayError, Node, Problem, api_base, port_set
from leases import BASE_COST, SLOTS, Book, Lease, PrivateSetup, Service
from review import (
    ACTIONS,
    BRAND,
    INVITE_URL,
    PLAN,
    ConfirmDeletion,
    JoinRequired,
    Review,
    branded,
    report,
    request_card,
)

LOG = logging.getLogger("zenx")
DEFAULT_URL = "https://zenx-ip.vampirenodes.in/"
IPV4_GUILD_ID = 1547198576684306532
VAMPIRE_GUILD_ID = 1487102853846798416
PAGE_SIZE = 8


def required(key: str) -> str:
    value = os.getenv(key, "").strip()
    if not value or value.startswith("replace_"):
        raise Problem(f"Set {key} in .env.")
    return value


def lease_embed(lease: Lease, title: str) -> discord.Embed:
    card = discord.Embed(title=title, colour=0x1AB598)
    card.add_field(name="Public IPv4", value=lease.ip or "See dashboard")
    card.add_field(name="Assigned to", value=f"<@{lease.owner}>")
    card.add_field(name="Lease ID", value=f"`{lease.ref}`")
    card.add_field(
        name=f"{len(port_set(lease.ports))} public ports", value=f"`{lease.ports}`", inline=False
    )
    card.add_field(name="Expires", value=f"<t:{lease.expires}:F> · <t:{lease.expires}:R>", inline=False)
    card.set_footer(text=lease.name)
    return branded(card)


def add_dashboard(card: discord.Embed, token: str):
    # Only use on an owner's private card. Never put credentials into a link.
    card.add_field(
        name="Dashboard",
        value=f"[Open ZenX IP dashboard]({DEFAULT_URL})\n"
        "Choose **Node / Reseller** and paste your node token.",
        inline=False,
    )
    card.add_field(
        name="Login · Node token",
        value=f"```\n{token}\n```"
        if token
        else "Use the value after `--token` in your original private install command. "
        "If you no longer have it, contact staff.",
        inline=False,
    )
    card.set_footer(text="Keep your node token and install command private.")


def dashboard_card(row: Lease, token: str) -> discord.Embed:
    card = lease_embed(row, "Your IPv4 dashboard")
    card.description = "Your existing IP, ports and expiry are unchanged. No reinstall is needed."
    add_dashboard(card, token)
    return card


def private_setup(row: Lease, command: str, token: str = "") -> tuple[discord.Embed, list[discord.File]]:
    card = lease_embed(row, "Your VPS connection")
    files = []
    if not command.strip():
        card.description = (
            f"Open **Connect** for `{row.name}` in the gateway dashboard to get the setup command."
        )
    elif len(command) <= 990 and "```" not in command:
        card.add_field(name="Run on the target Linux VPS", value=f"```sh\n{command}\n```", inline=False)
    else:
        files.append(discord.File(io.BytesIO(command.encode()), filename="private-install.txt"))
        card.description = "Run the command from the attached file on the target Linux VPS."
    add_dashboard(card, token)
    return card, files


def show_leases(rows: list[Lease], page: int, nodes: list[Node] | None = None) -> discord.Embed:
    total = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    if not 1 <= page <= total:
        raise Problem(f"Choose a page between 1 and {total}.")
    card = discord.Embed(title="IPv4 leases", colour=0x5865F2)
    verification = {}
    if nodes is not None:
        matched = set()
        for row in rows:
            candidates = [
                node
                for node in nodes
                if node.name == row.name
                or (row.node_id is not None and str(row.node_id) == str(node.id))
            ]
            if len(candidates) == 1 and row.matches(candidates[0]):
                matched.add(str(candidates[0].id))
                verification[row.ref] = "Gateway match"
            elif candidates:
                verification[row.ref] = "Gateway details differ"
            else:
                verification[row.ref] = "Absent from gateway"
        card.description = (
            f"**{len(nodes)}** visible gateway nodes · **{len(matched)}** matching bot records · "
            f"**{len(nodes) - len(matched)}** unmatched"
        )
        unmatched = [node for node in nodes if str(node.id) not in matched]
        if unmatched:
            details = []
            for node in unmatched[:5]:
                # Never echo arbitrary external node names or the gateway's raw response.
                label = (
                    f"`{node.name}`"
                    if re.fullmatch(r"zenx-[0-9]{2}-[0-9a-f]{12}", node.name)
                    else "Other node"
                )
                groups = [str(n) for n, ports in SLOTS.items() if ports <= node.ports]
                overlap = [str(n) for n, ports in SLOTS.items() if ports & node.ports]
                if groups:
                    detail = "Includes group " + ", ".join(groups[:3])
                elif overlap:
                    detail = "Overlaps group " + ", ".join(overlap[:3])
                else:
                    detail = "Outside base groups"
                details.append(f"{label} · {detail} · {len(node.ports)} ports")
            if len(unmatched) > 5:
                details.append(f"Plus {len(unmatched) - 5} more in the dashboard.")
            card.add_field(
                name="Check in the dashboard before retrying", value="\n".join(details), inline=False
            )
    elif not rows:
        card.description = "No leases yet. Use /deploy for the next available group."
    for row in rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]:
        if row.state == "held":
            status = "Ended · verify tunnel closure before /release"
        elif row.state == "pending":
            status = "Unconfirmed · check the gateway"
        elif row.updating:
            status = "Verifying a port update"
        elif row.expires <= time.time():
            status = "Expired · removal pending, check logs"
        else:
            status = f"Expires <t:{row.expires}:R>"
        if nodes is not None:
            status += f"\n**{verification[row.ref]}** · `{row.name}`"
        ports = row.ports if len(row.ports) < 240 else row.ports[:230] + "…"
        card.add_field(
            name=f"{row.ref}  ·  {row.ip or row.name}",
            value=f"<@{row.owner}> · {status}\n`{ports}`",
            inline=False,
        )
    card.set_footer(text=f"Page {page} of {total}  •  {len(rows)} records")
    return branded(card)


class Bot(discord.Client):
    def __init__(
        self, service: Service, guild_id: int, log_id: int, required_guild_id: int = VAMPIRE_GUILD_ID
    ):
        super().__init__(
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.watching, name=BRAND),
        )
        self.tree = app_commands.CommandTree(self)
        self.guild = discord.Object(id=guild_id)
        self.required_guild_id = required_guild_id
        self.log_id = log_id
        self.service = service
        self.review_lock = asyncio.Lock()
        self.dashboard_lock = asyncio.Lock()
        self.register()

    def require_staff(self, interaction: discord.Interaction, admin_only: bool = False):
        if interaction.guild_id != self.guild.id:
            raise Problem("Use this command on the configured server.")
        if not interaction.permissions.administrator and (
            admin_only or not self.service.book.is_staff(interaction.user.id)
        ):
            raise Problem(
                "Only server administrators can do that."
                if admin_only
                else "This action requires an administrator or an authorized IPv4 agent."
            )
        return True

    def staff_channel(self) -> discord.TextChannel:
        channel = self.get_channel(self.log_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.guild.id:
            raise Problem("Cannot find the staff log channel. Check LOG_CHANNEL_ID and bot access.")
        return channel

    async def fetch_membership(self, guild_id: int, label: str, member_id: int) -> discord.Member:
        guild = self.get_guild(guild_id)
        if guild is None or guild.unavailable:
            raise Problem(
                f"Cannot verify {label} membership. Ask staff to check the bot is in that server."
            )
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound:
            if guild_id == self.required_guild_id == VAMPIRE_GUILD_ID:
                raise JoinRequired("The recipient must join Vampire Nodes first.") from None
            raise Problem(
                f"The recipient must join **{label}** (server ID `{guild_id}`) first."
            ) from None
        except discord.HTTPException:
            raise Problem(
                f"Discord could not verify {label} membership. Please try again later."
            ) from None
        if member.pending:
            if guild_id == self.required_guild_id == VAMPIRE_GUILD_ID:
                raise JoinRequired("Finish membership screening in Vampire Nodes.")
            raise Problem(f"The recipient must finish membership screening in **{label}** first.")
        if member.bot:
            raise Problem("Select a human member.")
        return member

    async def member(self, member_id: int) -> discord.Member:
        # Fetch both memberships on each request and approval. Never rely on cached roles.
        member = await self.fetch_membership(self.guild.id, "the IPv4 server", member_id)
        await self.fetch_membership(self.required_guild_id, "Vampire Nodes", member_id)
        return member

    def verified_token(self, row: Lease, nodes: list[Node]) -> str:
        current = self.service.current(row.owner)
        if row.node_id is None or current != row:
            raise Problem("Your lease changed. Please try /dashboard again.")
        matches = [node for node in nodes if row.matches(node)]
        if len(matches) != 1:
            raise Problem("Staff must verify this lease in the gateway before sending login details.")
        return matches[0].token

    async def dashboard_request(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.guild_id is not None or not isinstance(interaction.channel, discord.DMChannel):
            raise Problem("Use /dashboard in a direct message to the bot.")
        owner = interaction.user.id
        async with self.dashboard_lock:
            row = self.service.current(owner)
            await self.member(owner)
            nodes = await self.service.gateway.login_nodes({str(row.node_id)})
            token = self.verified_token(row, nodes)
            await interaction.edit_original_response(embed=dashboard_card(row, token))
            self.service.book.mark_delivery(row.ref, "delivered" if token else "instructions")

    async def deliver_existing_dashboards(self):
        book = self.service.book
        async with self.dashboard_lock:
            # Wait for any in-progress deployment to finish sending its initial setup.
            async with self.review_lock:
                rows = [
                    r
                    for r in book.all()
                    if r.state == "active"
                    and r.node_id is not None
                    and not r.updating
                    and r.expires > self.service.clock()
                    and book.delivery(r.ref) in ("", "failed")
                ]
            if not rows:
                return
            nodes = await self.service.gateway.login_nodes({str(r.node_id) for r in rows})
            sent = instructions = skipped = 0
            for row in rows:
                try:
                    member = await self.member(row.owner)
                    if member.id != row.owner:
                        raise Problem("Member mismatch.")
                    token = self.verified_token(row, nodes)
                    # Record the attempt before sending. An interrupted delivery can
                    # be recovered with /dashboard without a duplicate automatic DM.
                    book.mark_delivery(row.ref, "sending")
                    await member.send(embed=dashboard_card(row, token))
                except Problem:
                    skipped += 1
                    LOG.warning(
                        "Dashboard skipped for lease %s. Check membership and /leases verify:true.",
                        row.ref,
                    )
                except discord.HTTPException as exc:
                    skipped += 1
                    book.mark_delivery(row.ref, "failed")
                    LOG.warning("Dashboard DM failed for lease %s (%s).", row.ref, status(exc))
                else:
                    book.mark_delivery(row.ref, "delivered" if token else "instructions")
                    if token:
                        sent += 1
                    else:
                        instructions += 1
            LOG.info(
                "Dashboard delivery complete. %d with token, %d with instructions only, %d skipped.",
                sent,
                instructions,
                skipped,
            )

    async def publish_request(self, interaction: discord.Interaction, message: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.guild_id is not None or not isinstance(interaction.channel, discord.DMChannel):
            raise Problem("Please send /req in a direct message to the bot.")
        member = await self.member(interaction.user.id)
        async with self.review_lock:
            book = self.service.book
            previous = book.request(member.id)
            now = int(time.time())
            if previous and now - previous[1] < 86400:
                raise Problem("You already have a request in review. You can resend it after 24 hours.")
            card = discord.Embed(title="IPv4 request", colour=0x5865F2)
            card.add_field(name="Member", value=f"<@{member.id}> · `{member.id}`", inline=False)
            card.add_field(
                name="Message from member",
                value=discord.utils.escape_markdown(discord.utils.escape_mentions(message))[:1000],
                inline=False,
            )
            card.add_field(name="Plan", value=PLAN, inline=False)
            card.add_field(name="Invites already spent", value=str(book.spent(member.id)))
            if self.required_guild_id == VAMPIRE_GUILD_ID:
                card.add_field(name="Membership verified", value=f"[Vampire Nodes]({INVITE_URL})")
            current = next((r for r in book.all() if r.owner == member.id and r.state == "active"), None)
            if current:
                card.add_field(
                    name="Current lease",
                    value=f"{len(port_set(current.ports))} ports · ends <t:{current.expires}:R>",
                )
            card.set_footer(text="Check your invite tracker and enter the verified lifetime total.")
            try:
                post = await self.staff_channel().send(embed=branded(card), view=Review(self))
            except discord.HTTPException:
                raise Problem("Couldn't reach the staff log. Please contact an administrator.") from None
            book.open_request(member.id, post.id, now)
        receipt = request_card(
            "IPv4 request received",
            "Staff will check your invites. Keep DMs open for their reply.",
        )
        if self.required_guild_id == VAMPIRE_GUILD_ID:
            receipt.add_field(name="Required server", value=f"[Vampire Nodes]({INVITE_URL}) · Joined")
        await interaction.edit_original_response(embed=receipt)

    async def finish_request(self, member_id: int, text: str):
        book = self.service.book
        request = book.request(member_id)
        if request:
            book.close_request(member_id)
        try:
            channel = self.staff_channel()
            if request:
                try:
                    await channel.get_partial_message(request[0]).edit(content=text, view=None)
                    return
                except discord.HTTPException:
                    pass
            await channel.send(text)
        except (Problem, discord.HTTPException):
            LOG.warning("Staff channel update failed. Check channel permissions.")

    async def decline(self, interaction: discord.Interaction):
        async with self.review_lock:
            self.require_staff(interaction)
            owner = self.service.book.requester(interaction.message.id)
            await self.finish_request(owner, f"Declined by <@{interaction.user.id}> for <@{owner}>.")
            notified = False
            with suppress(Problem, discord.HTTPException):
                target = await self.member(owner)
                await target.send(
                    embed=request_card(
                        "IPv4 request declined",
                        "Check the invite requirements with staff before submitting another request.",
                        blocked=True,
                    )
                )
                notified = True
            await interaction.edit_original_response(
                content="Request declined."
                if notified
                else "Request declined. The member could not receive a DM."
            )

    async def approve(
        self,
        interaction: discord.Interaction,
        action: str,
        owner: int,
        verified: int,
        pairs: int = 1,
        message_id: int | None = None,
    ):
        async with self.review_lock:
            self.require_staff(interaction)
            book = self.service.book
            staff = interaction.user.id
            if message_id is not None and (
                interaction.channel_id != self.log_id or book.requester(message_id) != owner
            ):
                raise Problem("This request is no longer available.")
            if owner == staff and not interaction.permissions.administrator:
                raise Problem("Ask another agent or an administrator to verify your own invites.")
            target = await self.member(owner)
            if target.id != owner:
                raise Problem("Could not verify the recipient.")
            cost = pairs if action == "addports" else BASE_COST
            if not 1 <= cost <= 2500:
                raise Problem("Choose between 1 and 2500 port pairs.")
            self.service.credits(owner, verified, cost)
            if action == "deploy" and any(
                r.owner == owner and r.state in ("active", "pending") for r in book.all()
            ):
                raise Problem("There is already an allocation for this member. Check /leases.")
            pending = None
            if action == "deploy" and owner != staff:
                try:
                    pending = await target.send(
                        f"**{BRAND}**\nStaff are preparing your IPv4 connection…"
                    )
                except discord.HTTPException:
                    raise Problem("The member can't receive DMs. No allocation was requested.") from None
            setup = PrivateSetup()
            try:
                if action == "deploy":
                    row, setup = await self.service.deploy(owner, staff, verified)
                elif action == "addports":
                    row = await self.service.addports(owner, verified, pairs)
                elif action == "renew":
                    row = await self.service.renew(owner, verified)
                else:
                    raise Problem("Unknown action.")
            except Exception:
                if pending is not None:
                    with suppress(discord.HTTPException):
                        await pending.edit(
                            content="Setup is incomplete. Please contact your server administrator."
                        )
                raise

            spent = book.spent(owner)
            audit = (
                f"**{ACTIONS[action]}** · <@{owner}> · approved by <@{staff}>\n"
                f"Verified {verified} · charged {cost} · remaining {verified - spent} · "
                f"{len(port_set(row.ports))} ports · ends <t:{row.expires}:R> · `{row.ref}`"
            )
            await self.finish_request(owner, audit)
            card = lease_embed(
                row,
                {
                    "deploy": "IPv4 assigned",
                    "addports": "Ports added",
                    "renew": "Renewed for 28 more days",
                }[action],
            )
            card.description = (
                f"Charged **{cost}** invite(s). **{verified - spent}** remaining from this total."
            )
            files = []
            if action == "deploy":
                token = setup.token
                if not token:
                    with suppress(Problem):
                        nodes = await self.service.gateway.login_nodes({str(row.node_id)})
                        token = self.verified_token(row, nodes)
                private, files = private_setup(row, setup.command, token)
                book.mark_delivery(row.ref, "sending")
                try:
                    if pending is None:
                        await interaction.edit_original_response(embed=private, attachments=files)
                    else:
                        await pending.edit(content=None, embed=private, attachments=files)
                except discord.HTTPException:
                    book.mark_delivery(row.ref, "failed")
                    card.description += "\nDM failed. The node exists. Use **Connect** in the dashboard."
                else:
                    book.mark_delivery(row.ref, "delivered" if token else "instructions")
                    if pending is None:
                        return
                    card.description += (
                        "\nSetup sent privately."
                        if setup.command
                        else "\nUse **Connect** in the dashboard to supply the private command."
                    )
            elif owner != staff:
                try:
                    await target.send(embed=card)
                except discord.HTTPException:
                    card.description += "\nThe change succeeded, but the member could not receive a DM."
            await interaction.edit_original_response(embed=card)

    async def delete_ip(
        self, interaction: discord.Interaction, member: discord.Member, confirmed: Lease
    ):
        self.require_staff(interaction, admin_only=True)
        if member.id != confirmed.owner or member.bot:
            raise Problem("The recipient does not match the confirmed allocation.")
        LOG.info("Admin %s confirmed removal of lease %s.", interaction.user.id, confirmed.ref)
        # Use the same lock order as startup delivery. A revoked token must not be sent afterward.
        async with self.dashboard_lock, self.review_lock:
            ended = await self.service.delete_ip(confirmed)

        count = len(port_set(ended.ports))
        audit = (
            f"**IPv4 allocation deleted** · <@{ended.owner}> by <@{interaction.user.id}>\n"
            f"Lease `{ended.ref}` · {count} ports held · node token revoked."
        )
        LOG.info(
            "Admin %s deleted IPv4 lease %s for member %s. %d ports held.",
            interaction.user.id,
            ended.ref,
            ended.owner,
            count,
        )
        reply = [
            audit,
            (
                "After verifying the old tunnel is closed, run "
                f"`/release lease_id:{ended.ref} tunnel_closed:true` to make these ports available."
            ),
        ]
        try:
            await self.staff_channel().send(audit)
        except (Problem, discord.HTTPException):
            LOG.warning("Could not log the deletion of lease %s in the staff channel.", ended.ref)
            reply.append("Staff log delivery failed. Check the channel permissions.")

        notice = discord.Embed(
            title="IPv4 allocation removed",
            description=(
                f"A server administrator ended your lease `{ended.ref}`. "
                f"Your {count} ports and node token have been revoked. "
                "Contact server staff if you have questions."
            ),
            colour=0xE05353,
        )
        try:
            await member.send(embed=branded(notice))
        except discord.HTTPException:
            reply.append("The member could not receive a DM.")
        else:
            reply.append("Member notified by DM.")
        await interaction.edit_original_response(content="\n".join(reply))

    def register(self):
        tree = self.tree
        service = self.service

        def server(name, description, admin_only=False):
            def can_use(interaction):
                try:
                    return self.require_staff(interaction, admin_only)
                except Problem as exc:
                    raise app_commands.CheckFailure(str(exc)) from None

            def register(callback):
                if admin_only:
                    callback = app_commands.default_permissions(administrator=True)(callback)
                callback = app_commands.guild_only()(callback)
                callback = app_commands.check(can_use)(callback)
                return tree.command(name=name, description=description, guild=self.guild)(callback)

            return register

        @tree.command(
            name="dashboard", description="Privately retrieve your active IPv4 dashboard login"
        )
        @app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
        @app_commands.allowed_installs(guilds=True, users=False)
        @app_commands.checks.cooldown(1, 30)
        async def dashboard(interaction: discord.Interaction):
            await self.dashboard_request(interaction)

        @tree.command(name="req", description="Ask server staff for IPv4, extra ports or renewal")
        @app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
        @app_commands.allowed_installs(guilds=True, users=False)
        @app_commands.describe(
            message="Your request to staff. Never include passwords or private commands."
        )
        async def req(
            interaction: discord.Interaction,
            message: app_commands.Range[
                str, 1, 450
            ] = "I completed my invites. Can I get an IPv4 please?",
        ):
            await self.publish_request(interaction, message)

        @server(
            "staff",
            "Allow or revoke a member's permission to issue IPv4 and port upgrades",
            admin_only=True,
        )
        @app_commands.describe(
            member="Member who can verify invites", allow="True to grant, false to revoke"
        )
        async def staff(interaction: discord.Interaction, member: discord.Member, allow: bool):
            if member.bot:
                raise Problem("Select a human member.")
            await interaction.response.defer(ephemeral=True, thinking=True)
            async with self.review_lock:
                service.book.set_staff(member.id, allow)
            text = f"<@{interaction.user.id}> {'granted' if allow else 'revoked'} IPv4 agent access for <@{member.id}>."
            await interaction.edit_original_response(content=text)
            with suppress(Problem, discord.HTTPException):
                await self.staff_channel().send(text)

        @server("deploy", "Spend 4 unused invites for exactly 20 ports and 28 days")
        @app_commands.describe(
            member="IPv4 recipient", verified_invites="Verified lifetime total including spent invites"
        )
        async def deploy(
            interaction: discord.Interaction,
            member: discord.Member,
            verified_invites: app_commands.Range[int, 4, 999999999],
        ):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.approve(interaction, "deploy", member.id, verified_invites)

        @server("addports", "Spend 1 unused invite per extra pair of ports until the main lease expires")
        @app_commands.describe(
            member="IPv4 owner",
            verified_invites="Verified lifetime total including spent invites",
            pairs="Number of invites to spend, 2 ports each",
        )
        async def addports(
            interaction: discord.Interaction,
            member: discord.Member,
            verified_invites: app_commands.Range[int, 1, 999999999],
            pairs: app_commands.Range[int, 1, 2500] = 1,
        ):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.approve(interaction, "addports", member.id, verified_invites, pairs)

        @server("renew", "Spend 4 unused invites to extend the current IPv4 and its ports by 28 days")
        @app_commands.describe(
            member="IPv4 owner", verified_invites="Verified lifetime total including spent invites"
        )
        async def renew(
            interaction: discord.Interaction,
            member: discord.Member,
            verified_invites: app_commands.Range[int, 4, 999999999],
        ):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.approve(interaction, "renew", member.id, verified_invites)

        @server("leases", "Show members, IPv4s, port groups, lease IDs and expiry times")
        @app_commands.describe(
            verify="Compare leases with the live gateway without changing assignments"
        )
        async def leases(
            interaction: discord.Interaction,
            page: app_commands.Range[int, 1, 12] = 1,
            verify: bool = False,
        ):
            await interaction.response.defer(ephemeral=True, thinking=True)
            if verify:
                async with service.lock:
                    nodes = await service.gateway.nodes()
                    card = show_leases(service.book.all(), page, nodes)
            else:
                card = show_leases(service.book.all(), page)
            await interaction.edit_original_response(embed=card)

        @server(
            "deleteip", "End a member's IPv4 lease and revoke all its ports and token", admin_only=True
        )
        @app_commands.describe(member="Member whose active IPv4 allocation you want to remove")
        async def deleteip(interaction: discord.Interaction, member: discord.Member):
            self.require_staff(interaction, admin_only=True)
            if member.bot:
                raise Problem("Select a human member.")
            row = service.current(member.id)
            card = lease_embed(row, "Delete this IPv4 allocation?")
            card.colour = discord.Colour.red()
            card.description = (
                f"This will disconnect the node assigned to <@{row.owner}>, remove all its forwarding rules "
                "and revoke its token. Extra ports are included. Invites will not be refunded.\n"
                "Only this allocation is affected. Confirm within 60 seconds."
            )
            await interaction.response.send_message(
                embed=card, view=ConfirmDeletion(self, interaction, member, row), ephemeral=True
            )

        @server(
            "release",
            "Make a held group available after verifying the old tunnel is gone",
            admin_only=True,
        )
        @app_commands.describe(
            lease_id="Held or unconfirmed lease ID from /leases",
            tunnel_closed="Confirm the old node and tunnel are gone",
        )
        async def release(interaction: discord.Interaction, lease_id: str, tunnel_closed: bool):
            await interaction.response.defer(ephemeral=True, thinking=True)
            row = await service.release(lease_id, tunnel_closed)
            await interaction.edit_original_response(content=f"Group `{row.ports}` is available again.")

        @release.autocomplete("lease_id")
        async def suggest(interaction: discord.Interaction, current: str):
            if interaction.guild_id != self.guild.id or not interaction.permissions.administrator:
                return []
            choices = []
            for row in service.book.all():
                if row.state == "active":
                    continue
                label = f"{row.ref} · group {row.slot} · {row.owner} · {row.state}"
                if current.lower() in label:
                    choices.append(app_commands.Choice(name=label, value=row.ref))
            return choices[:25]

        tree.error(report)

    async def setup_hook(self):
        self.add_view(Review(self))
        if self.application and self.application.interactions_endpoint_url:
            LOG.error(
                "Discord is routing interactions to an HTTP endpoint. Clear Interactions Endpoint URL "
                "in the Developer Portal for application %s so this bot receives commands.",
                self.application_id,
            )
        await register_commands(self.tree, self.guild, self.application_id)
        LOG.info("Registered server commands and DM requests.")

    async def on_disconnect(self):
        LOG.warning("Discord gateway disconnected. Waiting for reconnect.")

    async def on_resumed(self):
        LOG.info("Discord gateway session resumed.")

    async def on_interaction(self, interaction: discord.Interaction):
        # The library dispatches commands, buttons and modals separately. Observe
        # delivery here without logging arguments, component IDs or form values.
        kind = interaction.type
        if kind not in (
            discord.InteractionType.application_command,
            discord.InteractionType.component,
            discord.InteractionType.modal_submit,
        ):
            return
        action = kind.name
        if kind is discord.InteractionType.application_command:
            name = (interaction.data or {}).get("name")
            if name in (
                "req",
                "dashboard",
                "leases",
                "deploy",
                "renew",
                "addports",
                "staff",
                "deleteip",
                "release",
            ):
                action = "/" + name
        LOG.info("Received Discord interaction %s", action)
        await asyncio.sleep(1.5)
        if interaction.response.is_done():
            LOG.info("Discord acknowledged %s", action)
            return
        # A form may outlive its 5-minute handler or the container that opened
        # it. discord.py silently drops these submissions. Never replay a purchase.
        if kind is discord.InteractionType.modal_submit and not interaction.extras.get("review_started"):
            try:
                await interaction.response.send_message(
                    "This approval form expired. Check /leases and reopen the request in the staff channel.",
                    ephemeral=True,
                )
            except discord.HTTPException as exc:
                LOG.warning("Expired form reply failed (%s).", status(exc))
            return
        LOG.warning("Discord response still pending for %s after 1.5 seconds.", action)

    async def on_ready(self):
        LOG.info("Discord bot connected. Application ID %s.", self.application_id)
        if self.get_guild(self.required_guild_id) is None:
            LOG.error(
                "Install the bot in Vampire Nodes too. IPv4 claims are blocked until membership is verifiable."
            )
        try:
            self.staff_channel()
        except Problem as exc:
            LOG.error("%s", exc)
        try:
            await self.deliver_existing_dashboards()
        except GatewayError as exc:
            LOG.warning("Dashboard delivery unavailable. %s Members can use /dashboard later.", exc)


async def expire(service: Service):
    while True:
        try:
            await service.sweep()
        except Problem as exc:
            LOG.warning("Expiry check will retry: %s", exc)
        except Exception as exc:  # noqa: BLE001 - never log credentials or raw HTTP responses
            LOG.error("Expiry check failed (%s). Retrying in one minute.", type(exc).__name__)
        await asyncio.sleep(60)


async def run(check: bool, discord_only: bool = False):
    load_dotenv(Path(__file__).with_name(".env"), interpolate=False)
    guild_id = int(os.getenv("GUILD_ID", str(IPV4_GUILD_ID)))
    required_guild_id = int(os.getenv("REQUIRED_GUILD_ID", str(VAMPIRE_GUILD_ID)))
    log_id = int(required("LOG_CHANNEL_ID"))
    if not all(0 < value < 2**63 for value in (guild_id, required_guild_id, log_id)):
        raise Problem("Check the numeric server and staff channel IDs.")
    if guild_id == required_guild_id:
        raise Problem("The IPv4 and Vampire Nodes server IDs must be different.")
    if discord_only:
        await check_discord(required("DISCORD_TOKEN"), guild_id, required_guild_id, log_id)
        return
    key = required("API_KEY")
    base = api_base(os.getenv("API_BASE_URL", DEFAULT_URL))
    reseller = os.getenv("RESELLER_ID", "").strip()
    auto = os.getenv("AUTO_FORWARD", "true").strip().lower()
    if auto not in ("true", "false"):
        raise Problem("Set AUTO_FORWARD to true or false.")
    excluded = port_set(os.getenv("EXCLUDED_PORTS", ""))
    async with aiohttp.ClientSession() as session:
        gateway = Gateway(session, base, key, reseller, auto == "true")
        if check:
            nodes = await gateway.nodes()
            print(
                f"API connected. {len(nodes)} visible nodes via {gateway.node_source}. No changes made."
            )
            return
        token = required("DISCORD_TOKEN")
        db = Book(Path("data/leases.sqlite3"), f"{guild_id}|{base}|{reseller}")
        try:
            service = Service(db, gateway, excluded)
            task = asyncio.create_task(expire(service))
            try:
                async with Bot(service, guild_id, log_id, required_guild_id) as client:
                    await client.start(token)
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        finally:
            db.close()


def main():
    parser = argparse.ArgumentParser()
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument(
        "--check", action="store_true", help="Validate API access without changing the gateway."
    )
    checks.add_argument(
        "--check-discord",
        action="store_true",
        help="Check Discord login, both servers and staff channel access without changing anything.",
    )
    args = parser.parse_args()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    # Avoid library tracebacks or HTTP debug logs that could include credentials.
    for name in ("discord", "aiohttp"):
        logger = logging.getLogger(name)
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
    with suppress(KeyboardInterrupt):
        try:
            asyncio.run(run(args.check, args.check_discord))
        except Problem as exc:
            raise SystemExit(str(exc)) from None
        except sqlite3.OperationalError:
            raise SystemExit(
                "Cannot open or update the lease database. Check permissions and run one bot."
            ) from None
        except (ValueError, OverflowError):
            raise SystemExit(
                "Check GUILD_ID, REQUIRED_GUILD_ID, LOG_CHANNEL_ID, API_BASE_URL and EXCLUDED_PORTS in .env."
            ) from None
        except discord.LoginFailure:
            raise SystemExit("Discord rejected DISCORD_TOKEN.") from None
        except discord.HTTPException as exc:
            raise SystemExit(
                f"Discord connection failed ({status(exc)}). Run python bot.py --check-discord."
            ) from None
        except Exception as exc:  # noqa: BLE001 - never log credentials or raw HTTP responses
            raise SystemExit(
                f"Startup failed ({type(exc).__name__}). Check Discord access and settings."
            ) from None


if __name__ == "__main__":
    main()
