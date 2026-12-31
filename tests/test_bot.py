import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot import IPV4_GUILD_ID, VAMPIRE_GUILD_ID, Bot, private_setup, show_leases
from gateway import Node, Problem, port_group, port_set
from leases import Book, Lease, Service
from review import ConfirmDeletion, JoinRequired, Review, Verify, report
from tests.test_leases import FakeGateway


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.book = Book(Path(self.tempdir.name) / "data.db", "bot")
        self.service = Service(self.book, FakeGateway(), set())
        self.bot = Bot(self.service, 10, 20)
        self.interaction = SimpleNamespace(
            type=discord.InteractionType.application_command,
            extras={},
            user=SimpleNamespace(id=2, bot=False),
            permissions=discord.Permissions(administrator=True),
            guild_id=10,
            channel_id=20,
            edit_original_response=AsyncMock(),
            response=AsyncMock(),
        )
        self.message = SimpleNamespace(edit=AsyncMock())
        self.member = SimpleNamespace(id=1, bot=False, send=AsyncMock(return_value=self.message))
        self.bot.member = AsyncMock(return_value=self.member)
        self.channel = MagicMock()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=42))
        self.log = AsyncMock()
        self.channel.get_partial_message.return_value = self.log
        self.bot.staff_channel = lambda: self.channel

    def tearDown(self):
        self.book.close()
        self.tempdir.cleanup()

    def command(self, name):
        return self.bot.tree.get_command(name, guild=self.bot.guild)

    async def test_leases_defers_before_reading_database(self):
        def read():
            self.interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            return []

        with patch.object(self.book, "all", side_effect=read):
            await self.command("leases").callback(self.interaction)
        self.interaction.edit_original_response.assert_awaited_once()

    async def test_three_leases_four_nodes_verification_is_read_only(self):
        for owner in (10, 11, 12):
            await self.service.deploy(owner, 2, 4)
        gateway = self.service.gateway
        gateway.live["untracked"] = Node("untracked", "private name", port_set(port_group(14)))
        original = self.book.all()
        await self.command("leases").callback(self.interaction, verify=True)
        card = self.interaction.edit_original_response.await_args.kwargs["embed"]
        self.assertIn("**4** visible", card.description)
        self.assertIn("**3** matching", card.description)
        self.assertIn("**1** unmatched", card.description)
        self.assertIn("Includes group 14", card.fields[0].value)
        self.assertNotIn("private name", str(card.to_dict()))
        self.assertEqual(self.book.all(), original)
        self.assertEqual(len(gateway.creates), 3)
        self.assertFalse(gateway.deleted)
        self.assertEqual(self.book.spent(13), 0)

    async def test_gateway_comparison_distinguishes_absent_or_changed_ports(self):
        row, _ = await self.service.deploy(1, 2, 4)
        missing = show_leases([row], 1, [])
        self.assertIn("Absent from gateway", missing.fields[0].value)
        changed = show_leases([row], 1, [Node(row.node_id, row.name, {11})])
        self.assertIn("Gateway details differ", changed.fields[1].value)
        self.assertIn("Overlaps group 11", changed.fields[0].value)
        self.assertIn(row.name, changed.fields[0].value)

    async def test_timeout_diagnostics_hide_arguments(self):
        self.interaction.data = {"name": "req", "options": [{"value": "private-message"}]}
        self.interaction.response.is_done = MagicMock(return_value=True)
        with (
            patch("bot.asyncio.sleep", new_callable=AsyncMock),
            self.assertLogs("zenx", "INFO") as lines,
        ):
            await self.bot.on_interaction(self.interaction)
        self.assertIn("Discord acknowledged /req", str(lines.output))
        self.assertNotIn("private-message", str(lines.output))
        self.interaction.response.send_message.assert_not_awaited()

    async def test_stale_modal_gets_private_reply_without_processing_purchase(self):
        self.interaction.type = discord.InteractionType.modal_submit
        self.interaction.response.is_done = MagicMock(return_value=False)
        with patch("bot.asyncio.sleep", new_callable=AsyncMock):
            await self.bot.on_interaction(self.interaction)
            self.interaction.extras["review_started"] = True
            with self.assertLogs("zenx", "WARNING"):
                await self.bot.on_interaction(self.interaction)
        self.interaction.response.send_message.assert_awaited_once()
        self.assertTrue(self.interaction.response.send_message.await_args.kwargs["ephemeral"])
        self.assertFalse(self.service.gateway.creates)

    async def test_expired_interaction_is_not_retried(self):
        failure = discord.NotFound(
            SimpleNamespace(status=404, reason="Unknown"), {"code": 10062, "message": "private"}
        )
        with self.assertLogs("zenx.review", "WARNING") as lines:
            await report(self.interaction, failure)
        self.assertIn("10062", str(lines.output))
        self.assertNotIn("private", str(lines.output))
        self.interaction.response.send_message.assert_not_awaited()

    def assert_brand(self, card):
        self.assertEqual(card.author.name, "ZenXCloud × VampireNodes")
        self.assertEqual(card.author.url, "https://www.vampirenodes.com")
        self.assertIn(
            ("Provider", "[www.vampirenodes.com](https://www.vampirenodes.com)"),
            [(field.name, field.value) for field in card.fields],
        )

    async def test_missing_member_gets_join_link_and_can_retry(self):
        bot = Bot(self.service, IPV4_GUILD_ID, 20)
        self.member.pending = False
        main = SimpleNamespace(unavailable=False, fetch_member=AsyncMock(return_value=self.member))
        missing = discord.NotFound(SimpleNamespace(status=404, reason="missing"), "unknown member")
        other = SimpleNamespace(
            unavailable=False, fetch_member=AsyncMock(side_effect=[missing, self.member])
        )
        bot.get_guild = {IPV4_GUILD_ID: main, VAMPIRE_GUILD_ID: other}.get
        bot.staff_channel = lambda: self.channel
        incoming = SimpleNamespace(
            type=discord.InteractionType.application_command,
            guild_id=None,
            user=self.member,
            channel=MagicMock(spec=discord.DMChannel),
            response=AsyncMock(),
            edit_original_response=AsyncMock(),
        )
        incoming.response.is_done = MagicMock(return_value=True)
        with self.assertRaises(JoinRequired) as caught:
            await bot.publish_request(incoming, "Request")
        await report(
            incoming,
            discord.app_commands.CommandInvokeError(bot.tree.get_command("req"), caught.exception),
        )
        response = incoming.edit_original_response.await_args.kwargs
        self.assert_brand(response["embed"])
        self.assertIn("/req", response["embed"].description)
        (button,) = response["view"].children
        self.assertEqual(button.label, "Join Vampire Nodes")
        self.assertEqual(button.url, "https://discord.gg/tKa9beGMFs")
        self.assertEqual(button.style, discord.ButtonStyle.link)
        self.channel.send.assert_not_awaited()
        self.assertIsNone(self.book.request(1))
        self.assertEqual(self.book.spent(1), 0)
        await bot.publish_request(incoming, "Request")
        self.assertEqual(self.book.requester(42), 1)
        self.assert_brand(incoming.edit_original_response.await_args.kwargs["embed"])
        self.assert_brand(self.channel.send.await_args.kwargs["embed"])

    async def test_staff_membership_prompt_keeps_approval_private(self):
        self.interaction.response.is_done = MagicMock(return_value=False)
        await report(self.interaction, JoinRequired("Vampire Nodes"))
        response = self.interaction.response.send_message.await_args.kwargs
        self.assertTrue(response["ephemeral"])
        self.assertIn("recipient", response["embed"].description)
        self.assertEqual(response["view"].children[0].url, "https://discord.gg/tKa9beGMFs")

    async def test_guild_and_admin_checks(self):
        dms = self.bot.tree.get_commands()
        self.assertEqual({dm.name for dm in dms}, {"dashboard", "req"})
        for dm in dms:
            self.assertEqual(dm.to_dict(self.bot.tree)["contexts"], [1])
        commands = self.bot.tree.get_commands(guild=self.bot.guild)
        self.assertEqual(
            {c.name for c in commands},
            {"staff", "deploy", "leases", "renew", "release", "addports", "deleteip"},
        )
        for command in commands:
            self.assertTrue(command.guild_only)
            self.assertTrue(await command._check_can_run(self.interaction))
            self.interaction.permissions = discord.Permissions.none()
            with self.assertRaises(discord.app_commands.CheckFailure):
                await command._check_can_run(self.interaction)
            self.book.set_staff(2, True)
            if command.name in ("staff", "release", "deleteip"):
                self.assertTrue(command.default_permissions.administrator)
                with self.assertRaises(discord.app_commands.CheckFailure):
                    await command._check_can_run(self.interaction)
            else:
                self.assertTrue(await command._check_can_run(self.interaction))
            self.interaction.permissions = discord.Permissions(administrator=True)
            self.interaction.guild_id = 11
            with self.assertRaises(discord.app_commands.CheckFailure):
                await command._check_can_run(self.interaction)
            self.interaction.guild_id = 10
            self.book.set_staff(2, False)

    async def prompt_delete(self):
        await self.command("deleteip").callback(self.interaction, self.member)
        prompt = self.interaction.response.send_message.await_args.kwargs
        self.assertTrue(prompt["ephemeral"])
        self.assertIsInstance(prompt["view"], ConfirmDeletion)
        self.assertEqual(prompt["view"].timeout, 60)
        self.assertIn("60 seconds", prompt["embed"].description)
        self.interaction.type = discord.InteractionType.component
        self.interaction.response.is_done = MagicMock(return_value=True)
        return prompt["view"]

    async def test_deleteip_private_confirmation_staff_audit_and_owner_dm(self):
        await self.service.deploy(1, 2, 4)
        row = await self.service.addports(1, 5)
        view = await self.prompt_delete()
        prompt = str(self.interaction.response.send_message.await_args.kwargs["embed"].to_dict())
        for expected in ("<@1>", row.ref, row.ports, "22 public ports"):
            self.assertIn(expected, prompt)
        self.assertFalse(self.service.gateway.deleted)
        await view.confirm.callback(self.interaction)
        self.interaction.response.edit_message.assert_awaited_once()
        self.assertIsNone(self.interaction.response.edit_message.await_args.kwargs["view"])
        self.assertEqual(self.service.gateway.deleted, [row.node_id])
        self.assertEqual(self.book.get(row.ref).state, "held")
        self.member.send.assert_awaited_once()
        dm = self.member.send.await_args.kwargs["embed"]
        self.assert_brand(dm)
        self.assertIn(row.ref, dm.description)
        self.assertIn("22 ports", dm.description)
        self.channel.send.assert_awaited_once()
        audit = self.channel.send.await_args.args[0]
        for expected in ("<@1>", "<@2>", row.ref, "22 ports"):
            self.assertIn(expected, audit)
        outcome = self.interaction.edit_original_response.await_args.kwargs["content"]
        self.assertIn(f"/release lease_id:{row.ref} tunnel_closed:true", outcome)
        for text in (prompt, outcome, audit, str(dm.to_dict())):
            self.assertNotIn("test-login-", text)
            self.assertNotIn("sensitive-install-placeholder", text)
        with self.assertRaises(Problem):
            await view.confirm.callback(self.interaction)
        self.assertEqual(self.service.gateway.deleted, [row.node_id])
        await self.bot.deliver_existing_dashboards()
        self.member.send.assert_awaited_once()

    async def test_deleteip_rechecks_invoker_guild_permission_and_cancel(self):
        row, _ = await self.service.deploy(1, 2, 4)
        view = await self.prompt_delete()
        self.book.set_staff(2, True)
        for user, guild, admin in [(9, 10, True), (2, 11, True), (2, 10, False)]:
            self.interaction.user = SimpleNamespace(id=user)
            self.interaction.guild_id = guild
            self.interaction.permissions = discord.Permissions(administrator=admin)
            with self.assertRaises(Problem):
                await view.confirm.callback(self.interaction)
        self.interaction.permissions = discord.Permissions(administrator=True)
        await view.cancel.callback(self.interaction)
        with self.assertRaises(Problem):
            await view.confirm.callback(self.interaction)
        self.assertEqual(self.book.get(row.ref), row)
        self.assertFalse(self.service.gateway.deleted)
        self.member.send.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_deleteip_expiry_and_renewal_invalidate_confirmation(self):
        with self.assertRaises(Problem):
            await self.command("deleteip").callback(self.interaction, self.member)
        await self.service.deploy(1, 2, 4)
        view = await self.prompt_delete()
        view.deadline = 0
        with self.assertRaises(Problem):
            await view.confirm.callback(self.interaction)
        await view.on_timeout()
        self.assertIsNone(self.interaction.edit_original_response.await_args.kwargs["view"])
        view = await self.prompt_delete()
        renewed = await self.service.renew(1, 8)
        with self.assertRaises(Problem) as error:
            await view.confirm.callback(self.interaction)
        await view.on_error(self.interaction, error.exception, view.confirm)
        self.assertIn("changed", self.interaction.edit_original_response.await_args.kwargs["content"])
        self.assertEqual(self.book.get(renewed.ref), renewed)
        self.assertFalse(self.service.gateway.deleted)
        self.member.send.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_deleteip_reports_discord_failures_without_repeating_deletion(self):
        row, _ = await self.service.deploy(1, 2, 4)
        view = await self.prompt_delete()
        self.member.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="closed"), "blocked"
        )
        self.channel.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="closed"), "blocked"
        )
        with self.assertLogs("zenx", "INFO") as entries:
            await view.confirm.callback(self.interaction)
        self.assertIn(row.ref, str(entries.output))
        content = self.interaction.edit_original_response.await_args.kwargs["content"]
        self.assertIn("Staff log delivery failed", content)
        self.assertIn("could not receive a DM", content)
        self.assertEqual(self.service.gateway.deleted, [row.node_id])
        self.assertEqual(self.book.get(row.ref).state, "held")

    async def test_dm_request_approval_and_duplicate_protection(self):
        incoming = SimpleNamespace(
            guild_id=None,
            user=self.member,
            channel=MagicMock(spec=discord.DMChannel),
            response=AsyncMock(),
            edit_original_response=AsyncMock(),
        )
        await self.bot.publish_request(incoming, "I completed my invites.")
        self.assertEqual(self.book.requester(42), 1)
        self.assertIsInstance(self.channel.send.await_args.kwargs["view"], Review)
        self.assertTrue(self.channel.send.await_args.kwargs["view"].is_persistent())
        self.assertFalse(self.book.all())
        with self.assertRaises(Problem):
            await self.bot.publish_request(incoming, "Again.")
        self.channel.send.assert_awaited_once()
        await self.bot.approve(self.interaction, "deploy", 1, 4, message_id=42)
        self.assertIsNone(self.book.request(1))
        self.assertIn(
            "sensitive-install-placeholder", str(self.message.edit.await_args.kwargs["embed"].to_dict())
        )
        summary = self.interaction.edit_original_response.await_args.kwargs["embed"]
        self.assert_brand(summary)
        self.assert_brand(self.message.edit.await_args.kwargs["embed"])
        private = str(self.message.edit.await_args.kwargs["embed"].to_dict())
        self.assertIn("test-login-1", private)
        self.assertIn("https://zenx-ip.vampirenodes.in/", private)
        self.assertIn("Node / Reseller", private)
        self.assertNotIn("test-login-1", str(summary.to_dict()))
        self.assertNotIn("test-login-1", str(self.log.edit.await_args))
        self.assertEqual(self.book.delivery(self.book.all()[0].ref), "delivered")
        self.assert_brand(show_leases(self.book.all(), 1))
        self.assertNotIn("sensitive-install-placeholder", str(summary.to_dict()))
        self.assertNotIn("sensitive-install-placeholder", str(self.log.edit.await_args))
        self.assertNotIn("sensitive-install-placeholder", str(show_leases(self.book.all(), 1).to_dict()))
        with self.assertRaises(Problem):
            await self.bot.approve(self.interaction, "renew", 1, 8, message_id=42)
        self.assertEqual(self.book.spent(1), 4)

    async def test_existing_dashboard_dms_match_three_owners_once_across_restarts(self):
        members = {i: SimpleNamespace(id=i, send=AsyncMock()) for i in (11, 12, 13)}
        self.bot.member = AsyncMock(side_effect=members.__getitem__)
        api = self.service.gateway
        api.live["main"] = Node("main", "gateway-main", {25570}, token="never-send-main")
        for owner in members:
            await self.service.deploy(owner, 2, 4)
        before = self.book.all()
        # Simulate opening a database from before this feature existed.
        self.book.db.execute("DROP TABLE dashboard_delivery")
        self.book.close()
        self.book = Book(Path(self.tempdir.name) / "data.db", "bot")
        self.service.book = self.book
        with self.assertLogs("zenx", "INFO") as logs:
            await asyncio.gather(
                self.bot.deliver_existing_dashboards(), self.bot.deliver_existing_dashboards()
            )
        self.assertIn("3 with token", str(logs.output))
        self.assertNotIn("test-login-", str(logs.output))
        self.assertEqual(self.book.all(), before)
        self.assertEqual(len(api.creates), 3)
        self.assertFalse(api.deleted)
        for row in before:
            target = members[row.owner]
            target.send.assert_awaited_once()
            text = str(target.send.await_args.kwargs["embed"].to_dict())
            self.assertIn("https://zenx-ip.vampirenodes.in/", text)
            self.assertIn("Node / Reseller", text)
            self.assertIn(f"test-login-{row.node_id}", text)
            self.assertEqual(text.count("test-login-"), 1)
            self.assertNotIn("never-send-main", text)
            self.assertEqual(self.book.delivery(row.ref), "delivered")
            self.assertEqual(self.book.spent(row.owner), 4)
        self.book.close()
        self.assertNotIn(b"test-login-", (Path(self.tempdir.name) / "data.db").read_bytes())
        self.book = Book(Path(self.tempdir.name) / "data.db", "bot")
        self.service.book = self.book
        await self.bot.deliver_existing_dashboards()
        for member in members.values():
            member.send.assert_awaited_once()

    async def test_dashboard_never_sends_expired_changed_or_missing_nodes(self):
        row, _ = await self.service.deploy(1, 2, 4)
        api = self.service.gateway
        node = api.live[row.node_id]
        with self.assertLogs("zenx", "WARNING"):
            for altered in (
                replace(node, name="different"),
                replace(node, ports={123}),
                replace(node, id="other"),
            ):
                api.live[row.node_id] = altered
                await self.bot.deliver_existing_dashboards()
            api.live.clear()
            await self.bot.deliver_existing_dashboards()
            api.live[row.node_id] = node
            self.bot.member.side_effect = Problem("not in server")
            await self.bot.deliver_existing_dashboards()
        self.bot.member.side_effect = None
        self.book.save(replace(row, expires=1))
        await self.bot.deliver_existing_dashboards()
        self.member.send.assert_not_awaited()

    async def test_dashboard_dm_self_service_after_blocked_dm(self):
        row, _ = await self.service.deploy(1, 2, 4)
        self.member.send.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="closed"), "forbidden"
        )
        with self.assertLogs("zenx", "WARNING"):
            await self.bot.deliver_existing_dashboards()
        self.assertEqual(self.book.delivery(row.ref), "failed")
        self.interaction.user = self.member
        with self.assertRaises(Problem):
            await self.bot.dashboard_request(self.interaction)
        self.interaction.guild_id = None
        self.interaction.channel = MagicMock(spec=discord.DMChannel)
        self.interaction.user = SimpleNamespace(id=999)
        with self.assertRaises(Problem):
            await self.bot.dashboard_request(self.interaction)
        self.interaction.edit_original_response.assert_not_called()
        self.interaction.user = self.member
        await self.bot.dashboard_request(self.interaction)
        self.assertIn(
            "test-login-1",
            str(self.interaction.edit_original_response.await_args.kwargs["embed"].to_dict()),
        )
        self.assertEqual(self.book.delivery(row.ref), "delivered")
        self.assertEqual(self.book.get(row.ref), row)

    async def test_redacted_tokens_get_instructions_without_gateway_credentials(self):
        row, setup = await self.service.deploy(1, 2, 4)
        self.assertNotIn(setup.token, repr(setup))
        api = self.service.gateway
        api.live[row.node_id] = replace(api.live[row.node_id], token="")
        await self.bot.deliver_existing_dashboards()
        text = str(self.member.send.await_args.kwargs["embed"].to_dict())
        self.assertIn("--token", text)
        self.assertNotIn(setup.token, text)
        self.assertEqual(self.book.delivery(row.ref), "instructions")

    async def test_request_only_accepts_a_dm_from_a_member(self):
        with self.assertRaises(Problem):
            await self.bot.publish_request(self.interaction, "test")
        self.interaction.guild_id = None
        self.interaction.channel = MagicMock(spec=discord.DMChannel)
        self.bot.member.side_effect = Problem("Not a member.")
        with self.assertRaises(Problem):
            await self.bot.publish_request(self.interaction, "test")
        self.channel.send.assert_not_awaited()

    async def test_two_server_checks_run_again_before_approval(self):
        bot = Bot(self.service, IPV4_GUILD_ID, 20)
        self.assertEqual(bot.guild.id, 1547198576684306532)
        self.assertEqual(bot.required_guild_id, 1487102853846798416)
        self.assertFalse(bot.tree.get_commands(guild=discord.Object(id=VAMPIRE_GUILD_ID)))
        self.member.pending = False
        main = SimpleNamespace(unavailable=False, fetch_member=AsyncMock(return_value=self.member))
        other = SimpleNamespace(unavailable=False, fetch_member=AsyncMock(return_value=self.member))
        bot.get_guild = {IPV4_GUILD_ID: main, VAMPIRE_GUILD_ID: other}.get
        bot.staff_channel = lambda: self.channel
        incoming = SimpleNamespace(
            guild_id=None,
            user=self.member,
            channel=MagicMock(spec=discord.DMChannel),
            response=AsyncMock(),
            edit_original_response=AsyncMock(),
        )
        await bot.publish_request(incoming, "Request")
        self.assertEqual(self.book.requester(42), 1)
        other.fetch_member.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="gone"), "missing"
        )
        self.interaction.guild_id = IPV4_GUILD_ID
        with self.assertRaisesRegex(Problem, "Vampire Nodes"):
            await bot.approve(self.interaction, "deploy", 1, 4, message_id=42)
        self.assertEqual(other.fetch_member.await_count, 2)
        self.assertEqual(main.fetch_member.await_count, 2)
        self.assertEqual(self.book.spent(1), 0)
        self.assertEqual(self.book.requester(42), 1)
        self.assertFalse(self.service.gateway.creates)

    async def test_no_claims_when_vampire_membership_cannot_be_verified(self):
        bot = Bot(self.service, 10, 20)
        self.member.pending = False
        main = SimpleNamespace(unavailable=False, fetch_member=AsyncMock(return_value=self.member))
        bot.get_guild = {10: main}.get
        for action in ("deploy", "renew", "addports"):
            with self.assertRaisesRegex(Problem, "Vampire Nodes"):
                await bot.approve(self.interaction, action, 1, 10)
        self.assertFalse(self.service.gateway.creates)
        self.assertEqual(self.book.spent(1), 0)

    async def test_revoked_access_checked_again_at_modal_submission(self):
        self.book.open_request(1, 42, 0)
        self.interaction.permissions = discord.Permissions.none()
        self.book.set_staff(2, True)
        view = Review(self.bot)
        self.assertTrue(await view.interaction_check(self.interaction))
        modal = Verify(self.bot, 42, "deploy", 1)
        modal.total._value = "4"
        self.book.set_staff(2, False)
        with self.assertRaises(Problem):
            await modal.on_submit(self.interaction)
        self.assertEqual(self.book.requester(42), 1)
        self.assertFalse(self.book.all())

    async def test_deployed_by_agent_and_extended_later(self):
        self.interaction.permissions = discord.Permissions.none()
        self.book.set_staff(2, True)
        await self.command("deploy").callback(self.interaction, self.member, 4)
        self.interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        await self.command("addports").callback(self.interaction, self.member, 5)
        await self.command("renew").callback(self.interaction, self.member, 9)
        self.assertEqual(self.book.spent(1), 9)
        self.assertEqual(self.service.current(1).extra, "20000-20001")
        with self.assertRaises(Problem):
            await self.bot.approve(self.interaction, "deploy", 2, 4)

    async def test_decline_closes_without_spending(self):
        self.interaction.message = SimpleNamespace(id=42)
        self.book.open_request(1, 42, 0)
        await self.bot.decline(self.interaction)
        self.assertIsNone(self.book.request(1))
        self.assertEqual(self.book.spent(1), 0)
        self.member.send.assert_awaited_once()

    async def test_admin_staff_command_and_restart(self):
        await self.command("staff").callback(self.interaction, self.member, True)
        self.assertTrue(self.book.is_staff(1))
        self.book.open_request(1, 74, 100)
        self.book.close()
        self.book = Book(Path(self.tempdir.name) / "data.db", "bot")
        self.service.book = self.book
        self.assertTrue(self.book.is_staff(1))
        self.assertEqual(self.book.requester(74), 1)
        await self.command("staff").callback(self.interaction, self.member, False)
        self.assertFalse(self.book.is_staff(1))

    async def test_verify_modal_requires_enough_invites_and_allows_retry(self):
        self.book.open_request(1, 42, 0)
        modal = Verify(self.bot, 42, "deploy", 1)
        modal.total._value = "3"
        with self.assertRaises(Problem):
            await modal.on_submit(self.interaction)
        self.assertEqual(self.book.requester(42), 1)
        self.assertFalse(self.service.gateway.creates)
        retry = Verify(self.bot, 42, "deploy", 1)
        retry.total._value = "4"
        await retry.on_submit(self.interaction)
        self.assertIsNone(self.book.request(1))
        self.assertEqual(self.book.spent(1), 4)

    async def test_closed_dms_block_creation(self):
        failure = discord.Forbidden(SimpleNamespace(status=403, reason="closed"), "forbidden")
        self.member.send.side_effect = failure
        with self.assertRaises(Problem):
            await self.bot.approve(self.interaction, "deploy", 1, 4)
        self.assertFalse(self.service.gateway.creates)

    async def test_long_install_command(self):
        row = Lease("ab123", 11, 1, 2, 1000, 2500000, "active", "node", "192.0.2.5")
        command = "private " + "x" * 1500
        embed, files = private_setup(row, command)
        self.assertNotIn(command, str(embed.to_dict()))
        self.assertEqual(files[0].fp.read(), command.encode())
        files[0].close()
