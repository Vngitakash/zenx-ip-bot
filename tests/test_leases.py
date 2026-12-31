import asyncio
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from gateway import (
    Node,
    PortConflict,
    Problem,
    Rejected,
    Uncertain,
    port_group,
    port_set,
)
from leases import PERIOD, SLOTS, Book, Service


class FakeGateway:
    def __init__(self):
        self.live = {}
        self.creates = []
        self.deleted = []
        self.next_error = None
        self.fail_delete = False

    async def nodes(self):
        await asyncio.sleep(0)
        return list(self.live.values())

    async def create(self, name, ports):
        self.creates.append(ports)
        await asyncio.sleep(0)
        error, self.next_error = self.next_error, None
        if isinstance(error, Exception):
            raise error
        node = Node(
            str(len(self.creates)),
            name,
            port_set(ports),
            "203.0.113.3",
            f"test-login-{len(self.creates)}",
        )
        self.live[node.id] = node
        if error == "lost":
            raise Uncertain("Lost response")
        return node, node.ip, "sensitive-install-placeholder"

    async def login_nodes(self, ids):
        return [n for n in self.live.values() if str(n.id) in ids]

    async def assign(self, node_id, ports):
        self.live[node_id] = replace(self.live[node_id], ports=port_set(ports))
        if self.next_error == "lost":
            self.next_error = None
            raise Uncertain()

    async def delete(self, node_id):
        self.deleted.append(node_id)
        if self.fail_delete:
            raise Uncertain("Temporary error")
        del self.live[node_id]


class PortTests(unittest.TestCase):
    def test_reference_groups(self):
        expected = [
            "11,111-113,1111-1116,11111-11120",
            "12,114-116,1117-1122,11121-11130",
            "13,117-119,1123-1128,11131-11140",
            "14,120-122,1129-1134,11141-11150",
            "15,123-125,1135-1140,11151-11160",
            "16,126-128,1141-1146,11161-11170",
        ]
        self.assertEqual([port_group(n) for n in range(11, 17)], expected)

    def test_every_slot_is_disjoint_and_has_the_right_digit_counts(self):
        seen = set()
        self.assertEqual(len(SLOTS), 89)
        for first, ports in SLOTS.items():
            self.assertEqual(min(ports), first)
            self.assertEqual(len(ports), 20)
            self.assertEqual([sum(len(str(p)) == k for p in ports) for k in (2, 3, 4, 5)], [1, 3, 6, 10])
            self.assertFalse(seen & ports)
            seen.update(ports)
        self.assertFalse({25570, 25571} & seen)
        with self.assertRaises(ValueError):
            port_group(100)


class LeaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "leases.sqlite3"
        self.now = 1_770_000_000
        self.api = FakeGateway()
        self.start_service()

    def start_service(self):
        self.db = Book(self.path, "scope")
        self.service = Service(self.db, self.api, set(), lambda: self.now)

    def tearDown(self):
        self.db.close()
        self.tempdir.cleanup()

    async def test_skip_existing_partial_overlaps_exclusions_and_gateway_conflicts(self):
        self.api.live["other"] = Node("other", "other", {11115, 25570})
        self.service.exclude.add(1119)
        self.api.next_error = PortConflict()
        row, _ = await self.service.deploy(1, 2, 4)
        self.assertEqual(row.slot, 14)
        self.assertEqual(self.api.creates, [port_group(13), port_group(14)])
        self.assertEqual(self.db.all(), [row])

    async def test_parallel_deploys_take_different_slots(self):
        results = await asyncio.gather(*(self.service.deploy(i, 2, 4) for i in range(8)))
        self.assertEqual([row.slot for row, _ in results], list(range(11, 19)))
        self.assertEqual(len(self.db.all()), 8)

    async def test_exhausted_capacity_does_not_create(self):
        self.service.exclude = set(range(11, 100))
        with self.assertRaises(Problem):
            await self.service.deploy(1, 1, 4)
        self.assertFalse(self.api.creates)

    async def test_renew_then_restart_and_expire(self):
        row, _ = await self.service.deploy(1, 2, 4)
        self.assertEqual(row.expires, self.now + 28 * 86400)
        self.now += 100
        renewed = await self.service.renew(1, 8)
        self.assertEqual(renewed.expires, row.expires + PERIOD)
        self.now = renewed.expires - 1
        await self.service.sweep()
        self.assertEqual(self.api.deleted, [])
        self.db.close()
        self.assertNotIn(b"sensitive-install-placeholder", self.path.read_bytes())
        self.start_service()
        self.now += 1
        with self.assertRaises(Problem):
            await self.service.renew(1, 8)
        await self.service.sweep()
        await self.service.sweep()
        self.assertEqual(self.api.deleted, [row.node_id])
        self.assertEqual(self.db.get(row.ref).state, "held")
        self.assertEqual(self.service.available([])[0], 12)
        with self.assertRaises(Problem):
            await self.service.release(row.ref, False)
        await self.service.release(row.ref, True)
        self.assertEqual(self.service.available([])[0], 11)

    async def test_manual_delete_isolates_one_of_three_and_holds_all_ports(self):
        self.api.live["main"] = Node("main", "gateway-main", {25570, 25571}, "203.0.113.3")
        for owner in (1, 3, 4):
            await self.service.deploy(owner, 2, 4)
        row = await self.service.addports(3, 6, pairs=2)
        before = dict(self.api.live)
        del before[row.node_id]
        results = await asyncio.gather(
            self.service.delete_ip(row), self.service.delete_ip(row), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(x, Problem) for x in results), 1)
        self.assertEqual(self.api.deleted, [row.node_id])
        self.assertEqual(self.api.live, before)
        self.db.close()
        self.start_service()
        await self.service.sweep()
        held = self.db.get(row.ref)
        self.assertEqual((held.state, held.expires), ("held", self.now))
        self.assertEqual(self.db.spent(3), 6)
        self.assertNotIn(row.slot, self.service.available([]))
        self.assertTrue(port_set(row.extra).isdisjoint(port_set(self.service.extras([], 2))))
        with self.assertRaises(Problem):
            self.service.current(3)
        with self.assertRaises(Problem):
            await self.service.release(row.ref, False)
        await self.service.release(row.ref, True)
        self.assertEqual(self.db.spent(3), 6)
        self.assertIn(row.slot, self.service.available([]))
        self.assertEqual(self.service.extras([], 2), row.extra)
        replacement, _ = await self.service.deploy(3, 2, 10)
        with self.assertRaises(Problem):
            await self.service.delete_ip(row)
        self.assertEqual(self.service.current(3), replacement)
        self.assertEqual(self.api.deleted, [row.node_id])

    async def test_manual_delete_refuses_missing_ambiguous_changed_or_expired_nodes(self):
        row, _ = await self.service.deploy(1, 2, 4)
        node = self.api.live[row.node_id]
        for inventory in (
            [],
            [replace(node, id="other")],
            [replace(node, name="main")],
            [replace(node, ports={25570})],
            [node, replace(node, id="other")],
        ):
            self.api.live = {n.id: n for n in inventory}
            with self.assertRaises(Problem):
                await self.service.delete_ip(row)
            self.assertEqual(self.db.get(row.ref), row)
        self.api.live = {node.id: node}
        changed = await self.service.addports(1, 5)
        with self.assertRaises(Problem):
            await self.service.delete_ip(row)
        self.now = changed.expires
        with self.assertRaises(Problem):
            await self.service.delete_ip(changed)
        self.assertFalse(self.api.deleted)

    async def test_manual_delete_handles_lost_response_without_second_post(self):
        row, _ = await self.service.deploy(1, 2, 4)
        delete = self.api.delete

        async def lost(node_id):
            await delete(node_id)
            raise Uncertain("Response lost")

        with patch.object(self.api, "delete", side_effect=lost) as send:
            held = await self.service.delete_ip(row)
            send.assert_awaited_once_with(row.node_id)
        self.assertEqual(held.state, "held")
        self.assertEqual(self.api.deleted, [row.node_id])

    async def test_manual_delete_preserves_lease_on_rejection_and_unconfirmed_failure(self):
        row, _ = await self.service.deploy(1, 2, 4)
        for error in (Rejected(), Uncertain()):
            with patch.object(self.api, "delete", side_effect=error) as send:
                with self.assertRaises(Problem):
                    await self.service.delete_ip(row)
                send.assert_awaited_once_with(row.node_id)
            self.assertEqual(self.db.get(row.ref), row)
            self.assertEqual(self.db.deletion_attempted(row), isinstance(error, Uncertain))
        self.api.fail_delete = True
        inventory = AsyncMock(side_effect=[list(self.api.live.values()), Uncertain()])
        with patch.object(self.api, "nodes", inventory), self.assertRaisesRegex(Problem, "unconfirmed"):
            await self.service.delete_ip(row)
        self.assertEqual(self.api.deleted, [row.node_id])
        self.assertEqual(self.db.get(row.ref), row)

    async def test_manual_delete_recovers_after_lost_reply_and_offline_restart(self):
        row, _ = await self.service.deploy(1, 2, 4)
        other, _ = await self.service.deploy(3, 2, 4)
        delete = self.api.delete

        async def disconnect(node_id):
            await delete(node_id)
            raise Uncertain("No reply")

        with (
            patch.object(self.api, "delete", side_effect=disconnect),
            patch.object(self.api, "nodes", side_effect=[list(self.api.live.values()), Uncertain()]),
            self.assertRaisesRegex(Problem, "unconfirmed"),
        ):
            await self.service.delete_ip(row)
        self.db.close()
        self.start_service()
        self.assertTrue(self.db.deletion_attempted(row))
        self.assertFalse(self.db.deletion_attempted(other))
        self.assertFalse(self.db.deletion_attempted(replace(row, expires=row.expires + PERIOD)))
        self.assertFalse(self.db.deletion_attempted(replace(row, extra="20000-20001")))
        self.assertFalse(self.db.deletion_attempted(replace(row, node_id="different")))
        self.assertEqual((await self.service.delete_ip(row)).state, "held")
        self.assertFalse(self.db.deletion_attempted(row))
        self.assertEqual(self.api.deleted, [row.node_id])
        self.assertEqual(self.service.current(3), other)

    async def test_delete_retries_and_ignores_changed_resource(self):
        first, _ = await self.service.deploy(1, 2, 4)
        second, _ = await self.service.deploy(3, 2, 4)
        self.api.live[first.node_id] = replace(self.api.live[first.node_id], name="somebody-else")
        self.now += PERIOD
        self.api.fail_delete = True
        with self.assertLogs("zenx.leases", "WARNING"):
            await self.service.sweep()
        self.assertEqual(self.db.get(second.ref).state, "active")
        self.api.fail_delete = False
        with self.assertLogs("zenx.leases", "WARNING"):
            await self.service.sweep()
        self.assertEqual(self.api.deleted, [second.node_id, second.node_id])
        self.assertIn(first.node_id, self.api.live)
        self.assertEqual(self.db.get(second.ref).state, "held")

    async def test_uncertain_create_recovered_once(self):
        self.api.next_error = "lost"
        row, setup = await self.service.deploy(1, 2, 4)
        self.assertEqual(row.state, "active")
        self.assertFalse(setup.command)
        self.assertEqual(len(self.api.creates), 1)
        self.now += PERIOD
        await self.service.sweep()
        self.assertEqual(self.api.deleted, [row.node_id])

    async def test_pending_is_reconciled_after_crash(self):
        self.api.next_error = Uncertain()
        with self.assertRaises(Problem):
            await self.service.deploy(1, 2, 4)
        (pending,) = self.db.all()
        self.assertEqual(pending.state, "pending")
        with self.assertRaises(Problem):
            await self.service.deploy(1, 2, 4)
        self.assertEqual(len(self.api.creates), 1)
        self.api.live["late"] = Node("late", pending.name, SLOTS[11])
        self.db.close()
        self.start_service()
        await self.service.sweep()
        self.assertEqual(self.db.get(pending.ref).node_id, "late")
        self.assertEqual(self.db.get(pending.ref).state, "active")

    async def test_refused_create_does_not_reserve(self):
        self.api.next_error = Rejected()
        with self.assertRaises(Rejected):
            await self.service.deploy(1, 2, 4)
        self.assertFalse(self.db.all())
        self.assertEqual(len(self.api.creates), 1)

    async def test_no_early_release_or_release_on_conflict(self):
        row, _ = await self.service.deploy(1, 2, 4)
        with self.assertRaises(Problem):
            await self.service.release(row.ref, True)
        self.now += PERIOD
        await self.service.sweep()
        self.api.live["outside"] = Node("outside", "external", {111})
        with self.assertRaises(Problem):
            await self.service.release(row.ref, True)

    async def test_database_cannot_be_shared_or_retargeted(self):
        with self.assertRaises(sqlite3.OperationalError):
            Book(self.path, "scope")
        self.db.close()
        with self.assertRaises(Problem):
            Book(self.path, "different")

    async def test_invite_plan_and_shared_expiry(self):
        with self.assertRaises(Problem):
            await self.service.deploy(1, 2, 3)
        with self.assertRaises(Problem):
            await self.service.addports(1, 7)
        self.assertFalse(self.api.creates)
        row, _ = await self.service.deploy(1, 2, 10)
        self.assertEqual(self.db.spent(1), 4)
        self.assertEqual(row.ports, port_group(11))
        with self.assertRaises(Problem):
            await self.service.deploy(1, 2, 10)
        self.now += 27 * 86400
        more = await self.service.addports(1, 6, 2)
        self.assertEqual(len(port_set(more.ports)), 24)
        self.assertEqual(more.expires, row.expires)
        self.assertEqual(more.node_id, row.node_id)
        self.assertEqual(self.db.spent(1), 6)
        with self.assertRaises(Problem):
            await self.service.addports(1, 6)
        with self.assertRaises(Problem):
            await self.service.renew(1, 9)
        renewed = await self.service.renew(1, 10)
        self.assertEqual(renewed.ports, more.ports)
        self.assertEqual(renewed.expires, row.expires + PERIOD)
        self.assertEqual(self.db.spent(1), 10)
        self.now = renewed.expires
        await self.service.sweep()
        self.assertFalse(self.api.live)
        await self.service.release(row.ref, True)
        self.assertEqual(self.db.spent(1), 10)
        with self.assertRaises(Problem):
            await self.service.deploy(1, 2, 13)
        await self.service.deploy(1, 2, 14)
        self.assertEqual(self.db.spent(1), 14)

    async def test_addon_avoids_used_ports_and_recovers_timeout(self):
        await self.service.deploy(1, 2, 4)
        self.api.live["unrelated"] = Node("unrelated", "other", {20000, 20002})
        self.service.exclude.add(20003)
        self.api.next_error = "lost"
        row = await self.service.addports(1, 5)
        self.assertEqual(row.extra, "20001,20004")
        self.assertEqual(self.db.spent(1), 5)
        self.assertFalse(row.updating)
        self.now = row.expires
        await self.service.sweep()
        self.assertEqual(set(self.api.live), {"unrelated"})

    async def test_same_verified_total_cannot_pay_twice(self):
        await self.service.deploy(1, 2, 4)
        results = await asyncio.gather(
            self.service.addports(1, 5), self.service.addports(1, 5), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(result, Problem) for result in results), 1)
        self.assertEqual(self.db.spent(1), 5)
        self.db.close()
        self.start_service()
        self.assertEqual(self.db.spent(1), 5)
        self.assertEqual(len(port_set(self.service.current(1).ports)), 22)
