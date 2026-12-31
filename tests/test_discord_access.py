import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import discord

from bot import run
from discord_access import (
    LOG_PERMISSIONS,
    inspect_discord,
    install_url,
    register_commands,
)
from gateway import Problem


def denied():
    return discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),
        {"code": 50001, "message": "sensitive error message"},
    )


class AccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.permissions_for.return_value = discord.Permissions(
            **dict.fromkeys(LOG_PERMISSIONS, True)
        )
        self.guild = SimpleNamespace(
            id=10, fetch_channel=AsyncMock(return_value=self.channel), fetch_member=AsyncMock()
        )
        self.client = SimpleNamespace(
            application_id=42,
            user=SimpleNamespace(id=42),
            application=SimpleNamespace(interactions_endpoint_url=None),
            fetch_guild=AsyncMock(return_value=self.guild),
        )
        self.tree = AsyncMock()

    async def inspect(self):
        with redirect_stdout(io.StringIO()) as out:
            await inspect_discord(self.client, self.tree, 10, 11, 20)
        return out.getvalue()

    async def test_read_only_success(self):
        self.assertIn("access checks passed", await self.inspect())
        self.tree.fetch_commands.assert_awaited_once_with(guild=self.guild)
        self.tree.sync.assert_not_awaited()
        self.channel.send.assert_not_called()
        self.assertEqual(self.client.fetch_guild.await_count, 2)

    async def test_separate_install_links(self):
        self.client.fetch_guild.side_effect = [denied(), denied()]
        with self.assertRaises(Problem) as error:
            await self.inspect()
        message = str(error.exception)
        self.assertNotIn("sensitive", message)
        for guild, main in ((10, True), (11, False)):
            url = install_url(42, guild, staff_server=main)
            self.assertIn(url, message)
            params = parse_qs(urlsplit(url).query)
            self.assertEqual(params["client_id"], ["42"])
            self.assertEqual(params["guild_id"], [str(guild)])
            self.assertEqual(params["scope"], ["bot applications.commands"])
            self.assertFalse(discord.Permissions(int(params["permissions"][0])).administrator)
            if not main:
                self.assertEqual(params["permissions"], ["0"])

    async def test_command_and_channel_errors_reported_together(self):
        self.tree.fetch_commands.side_effect = denied()
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        with self.assertRaises(Problem) as error:
            await self.inspect()
        self.assertIn("Command access denied", str(error.exception))
        self.assertIn("Send Messages", str(error.exception))
        self.assertNotIn("sensitive", str(error.exception))

    async def test_registration_error_identifies_stage(self):
        self.tree.sync.side_effect = denied()
        with self.assertRaises(Problem) as error:
            await register_commands(self.tree, self.guild, 42)
        self.assertIn("GUILD_ID=10", str(error.exception))
        self.assertIn("50001", str(error.exception))
        self.assertNotIn("sensitive", str(error.exception))
        self.tree.sync.side_effect = [[], denied()]
        with self.assertRaisesRegex(Problem, "global /req"):
            await register_commands(self.tree, self.guild, 42)

    async def test_check_discord_bypasses_gateway_and_database(self):
        with (
            patch.dict(os.environ, {"DISCORD_TOKEN": "fake", "LOG_CHANNEL_ID": "20"}, clear=True),
            patch("bot.load_dotenv"),
            patch("bot.check_discord", new_callable=AsyncMock) as check,
            patch("bot.Book") as book,
            patch("bot.Gateway") as api,
        ):
            await run(False, True)
            check.assert_awaited_once_with("fake", 1547198576684306532, 1487102853846798416, 20)
            book.assert_not_called()
            api.assert_not_called()
