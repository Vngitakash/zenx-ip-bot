"""Read-only Discord checks and sanitized, actionable startup errors."""

import discord
from discord import app_commands

from gateway import Problem

LOG_PERMISSIONS = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "embed_links": "Embed Links",
    "read_message_history": "Read Message History",
}


def install_url(app_id: int, guild_id: int, *, staff_server: bool) -> str:
    permissions = discord.Permissions.none()
    if staff_server:
        permissions.update(**dict.fromkeys(LOG_PERMISSIONS, True))
    return discord.utils.oauth_url(
        app_id,
        guild=discord.Object(id=guild_id),
        permissions=permissions,
        scopes=("bot", "applications.commands"),
        disable_guild_select=True,
    )


def status(exc: discord.HTTPException) -> str:
    # Only include numeric codes. API response text can contain private data.
    return f"HTTP {exc.status}, Discord code {exc.code}"


async def register_commands(tree: app_commands.CommandTree, guild: discord.Object, app_id: int):
    try:
        await tree.sync(guild=guild)
    except discord.Forbidden as exc:
        raise Problem(
            f"Discord denied IPv4 server command registration ({status(exc)}). "
            f"Check GUILD_ID={guild.id} and application ID {app_id}. "
            "Install this app on the IPv4 server with bot and applications.commands, then restart.\n"
            f"{install_url(app_id, guild.id, staff_server=True)}"
        ) from None
    except discord.HTTPException as exc:
        raise Problem(
            f"IPv4 server command registration failed for {guild.id} ({status(exc)})."
        ) from None
    try:
        await tree.sync()
    except discord.HTTPException as exc:
        raise Problem(
            f"IPv4 server commands registered, but global /req and /dashboard registration failed ({status(exc)}). "
            f"Check Discord application {app_id} and its installation settings."
        ) from None


async def inspect_discord(
    client: discord.Client, tree: app_commands.CommandTree, main_id: int, required_id: int, log_id: int
):
    """Inspect the signed-in application's access without syncing commands or sending messages."""
    app_id = client.application_id
    print(f"Discord login OK. Application ID {app_id}, bot user ID {client.user.id}.")
    issues = []
    if client.application.interactions_endpoint_url:
        issues.append(
            "Clear Interactions Endpoint URL in this application's General Information. "
            "This bot receives commands over the Discord gateway."
        )
    for label, guild_id in (("IPv4 server", main_id), ("Vampire Nodes", required_id)):
        main = guild_id == main_id
        try:
            guild = await client.fetch_guild(guild_id, with_counts=False)
        except (discord.Forbidden, discord.NotFound) as exc:
            setting = "GUILD_ID" if main else "REQUIRED_GUILD_ID"
            issues.append(
                f"{label} unavailable ({status(exc)}). Check {setting}={guild_id}. "
                "If correct, authorize the bot on this server using the following link.\n"
                f"{install_url(app_id, guild_id, staff_server=main)}"
            )
            continue
        except discord.HTTPException as exc:
            issues.append(f"Could not check {label} {guild_id} ({status(exc)}). Retry later.")
            continue
        print(f"{label} {guild_id} accessible.")
        if not main:
            continue
        try:
            await tree.fetch_commands(guild=guild)
            print("IPv4 server command list accessible.")
        except discord.Forbidden as exc:
            issues.append(
                f"Command access denied ({status(exc)}). Reauthorize on the IPv4 server.\n"
                f"{install_url(app_id, guild_id, staff_server=True)}"
            )
        except discord.HTTPException as exc:
            issues.append(f"Could not read IPv4 commands ({status(exc)}).")
        try:
            channel = await guild.fetch_channel(log_id)
            if not isinstance(channel, discord.TextChannel):
                issues.append("LOG_CHANNEL_ID must identify a text channel on the IPv4 server.")
                continue
            member = await guild.fetch_member(client.user.id)
            permissions = channel.permissions_for(member)
            missing = [name for flag, name in LOG_PERMISSIONS.items() if not getattr(permissions, flag)]
            if missing:
                issues.append(f"Allow these bot permissions in channel {log_id} — " + ", ".join(missing))
            else:
                print(f"Staff text channel {log_id} permissions OK.")
        except (discord.InvalidData, discord.HTTPException) as exc:
            detail = status(exc) if isinstance(exc, discord.HTTPException) else "wrong channel or server"
            issues.append(
                f"Check LOG_CHANNEL_ID={log_id} and bot access to the private IPv4 staff channel "
                f"({detail})."
            )
    if issues:
        raise Problem("\n".join(issues))
    print("Discord access checks passed. Start the bot to register commands.")


async def check_discord(token: str, main_id: int, required_id: int, log_id: int):
    # Use a plain Client so login cannot run the bot's command-registration hook.
    async with discord.Client(intents=discord.Intents.none()) as client:
        try:
            await client.login(token)
        except discord.HTTPException as exc:
            raise Problem(
                f"Discord login failed before checking either server ({status(exc)})."
            ) from None
        await inspect_discord(client, app_commands.CommandTree(client), main_id, required_id, log_id)
