import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from gateway import (
    Gateway,
    PortConflict,
    Rejected,
    Uncertain,
    api_base,
    parse_nodes,
    port_group,
)
from leases import Book, Service


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.status = 200
        self.body = {}
        self.overview = {}
        self.responses = []
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.respond)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.session = aiohttp.ClientSession()
        self.api = Gateway(self.session, "https://gateway.invalid/", "test-only", "pool-a")
        # Route only the test client to a temporary local HTTP server.
        self.api.base = str(self.server.make_url("/api"))

    async def asyncTearDown(self):
        await self.session.close()
        await self.server.close()

    async def respond(self, request):
        body = await request.json() if request.can_read_body else None
        self.requests.append((request.method, request.path, request.headers.get("Authorization"), body))
        if self.responses:
            return self.responses.pop(0)
        if self.status == 302:
            raise web.HTTPFound("/redirect")
        if self.status == 204:
            return web.Response(status=self.status)
        if request.path == "/api/overview":
            return web.json_response(self.overview)
        return web.json_response(self.body, status=self.status)

    async def test_contract(self):
        self.body = {"nodes": [{"name": "other", "id": "n1", "assigned_ports": "25570,25571"}]}
        nodes = await self.api.nodes()
        self.assertEqual(nodes[0].ports, {25570, 25571})
        self.body = {
            "public_ip": "192.0.2.1",
            "node": {"id": "vps-id", "assigned_ports": port_group(11)},
            "install_command": "test setup",
        }
        node, ip, command = await self.api.create("zenx-test", port_group(11))
        self.assertEqual((node.id, ip, command), ("vps-id", "192.0.2.1", "test setup"))
        self.status = 204
        await self.api.assign(node.id, port_group(11) + ",20000-20001")
        await self.api.delete(node.id)
        self.assertEqual(
            self.requests,
            [
                ("GET", "/api/nodes", "Bearer test-only", None),
                (
                    "POST",
                    "/api/nodes",
                    "Bearer test-only",
                    {
                        "name": "zenx-test",
                        "assigned_ports": port_group(11),
                        "auto_forward": True,
                        "reseller_id": "pool-a",
                    },
                ),
                (
                    "POST",
                    "/api/nodes/assign",
                    "Bearer test-only",
                    {"node_id": "vps-id", "assigned_ports": port_group(11) + ",20000-20001"},
                ),
                ("POST", "/api/nodes/delete", "Bearer test-only", {"node_id": "vps-id"}),
            ],
        )

    async def test_no_redirect_or_error_body_leak(self):
        for status, error in ((302, Uncertain), (401, Rejected), (403, Rejected), (500, Uncertain)):
            self.body = {"error": "sensitive-error-text"}
            self.status = status
            with self.assertRaises(error) as caught:
                await self.api.nodes()
            self.assertNotIn("sensitive-error-text", str(caught.exception))
        self.assertEqual(len(self.requests), 4)

    async def test_private_login_reads_only_requested_nodes_and_excludes_api_key(self):
        self.overview = {
            "token": "gateway-top-level",
            "nodes": {
                "main": {"id": "main", "name": "main", "assigned_ports": "25570", "token": "main-only"},
                "v1": {
                    "id": "v1",
                    "assigned_ports": port_group(11),
                    "name": "a",
                    "token": "login-only-v1",
                },
                "v2": {"id": "v2", "assigned_ports": port_group(12), "name": "b", "token": "test-only"},
                "v3": {"id": "v3", "assigned_ports": port_group(13), "name": "c", "token": "main-only"},
            },
        }
        self.body = self.overview
        nodes = await self.api.login_nodes({"v1", "v2", "v3"})
        self.assertEqual({n.id: n.token for n in nodes}, {"v1": "login-only-v1", "v2": "", "v3": ""})
        self.assertNotIn("login-only-v1", repr(nodes))
        self.assertTrue(all(not n.token for n in await self.api.nodes()))
        self.assertTrue(all(r[0] == "GET" for r in self.requests))

    async def test_token_fallback_requires_matching_node(self):
        visible = {"id": "a", "name": "assigned", "assigned_ports": "11"}
        self.overview = {"nodes": [{**visible, "token": "********"}]}
        self.body = {"nodes": [{**visible, "token": "private-a", "name": "changed"}]}
        self.assertFalse((await self.api.login_nodes({"a"}))[0].token)
        self.body = {"nodes": [{**visible, "token": "private-a"}]}
        self.assertEqual((await self.api.login_nodes({"a"}))[0].token, "private-a")

    async def test_login_with_nodes_only_and_masked_tokens(self):
        visible = {"id": "a", "name": "assigned", "assigned_ports": "11"}
        self.responses = [web.Response(status=404)]
        self.body = {
            "nodes": [{**visible, "token": "xxxxxxxxxxxx", "install_command": "agent --token private-a"}]
        }
        self.assertEqual((await self.api.login_nodes({"a"}))[0].token, "private-a")
        self.assertEqual([r[1] for r in self.requests], ["/api/overview", "/api/nodes"])
        self.overview = {"nodes": []}
        self.body = {"nodes": [{**visible, "token": "xxxxxxxxxxxx"}]}
        self.assertFalse((await self.api.login_nodes({"a"}))[0].token)

    async def test_second_inventory_cannot_supply_main_node_credential(self):
        visible = {"id": "a", "name": "assigned", "assigned_ports": "11"}
        self.overview = {"nodes": [visible]}
        self.body = {
            "nodes": [
                {**visible, "token": "shared-token"},
                {"id": "main", "name": "main", "assigned_ports": "25570", "token": "shared-token"},
            ]
        }
        nodes = await self.api.login_nodes({"a"})
        self.assertEqual([(n.id, n.token) for n in nodes], [("a", "")])

    async def test_deploy_login_uses_node_or_its_install_token(self):
        base = {"id": "vps", "name": "requested", "assigned_ports": port_group(11)}
        for command in ("agent node --token 'my-private-token'", "agent node --token=my-private-token"):
            self.body = {"node": base, "install_command": command, "token": "other-token"}
            node, _, result = await self.api.create("requested", port_group(11))
            self.assertEqual(node.token, "my-private-token")
            self.assertEqual(result, command)
        self.body = {"node": {**base, "token": "actual-node-token"}}
        node, _, _ = await self.api.create("requested", port_group(11))
        self.assertEqual(node.token, "actual-node-token")
        self.body["install_command"] = "agent node --token wrong-token"
        node, _, result = await self.api.create("requested", port_group(11))
        self.assertFalse(node.token)
        self.assertFalse(result)
        self.body = {
            "node": {**base, "token": "test-only"},
            "install_command": "agent node --token test-only",
        }
        node, _, result = await self.api.create("requested", port_group(11))
        self.assertFalse(node.token)
        self.assertFalse(result)

    async def test_transient_reads_retry_once_and_keep_existing_allocations(self):
        self.responses = [
            web.Response(status=502, text="private"),
            web.json_response(
                {
                    "nodes": {
                        str(i): {"id": str(i), "name": "test", "assigned_ports": port_group(i)}
                        for i in range(11, 14)
                    }
                }
            ),
        ]
        with (
            patch("gateway.asyncio.sleep", new_callable=AsyncMock) as pause,
            self.assertLogs("zenx.gateway") as logs,
        ):
            nodes = await self.api.nodes()
        self.assertEqual(len(nodes), 3)
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertEqual([r[0] for r in self.requests], ["GET", "GET"])
        pause.assert_awaited_once()
        self.assertNotIn("private", str(logs.output))
        self.assertIn("GET /api/nodes", str(logs.output))

    async def test_repeated_failure_stops_and_does_not_spend_invites(self):
        self.status = 504
        with tempfile.TemporaryDirectory() as temp:
            book = Book(Path(temp) / "test.db", "test")
            try:
                service = Service(book, self.api, set())
                with (
                    patch("gateway.asyncio.sleep", new_callable=AsyncMock),
                    self.assertLogs("zenx.gateway"),
                    self.assertRaisesRegex(Uncertain, "HTTP 504"),
                ):
                    await service.deploy(1, 2, 4)
                self.assertEqual([r[0] for r in self.requests], ["GET", "GET"])
                self.assertEqual(book.spent(1), 0)
                self.assertFalse(book.all())
            finally:
                book.close()

    async def test_writes_are_never_retried_after_uncertain_response(self):
        self.status = 503
        for operation in (
            self.api.create("test", port_group(14)),
            self.api.assign("test", port_group(14)),
            self.api.delete("test"),
        ):
            with self.assertRaisesRegex(Uncertain, "HTTP 503"):
                await operation
        self.assertEqual(
            [r[1] for r in self.requests], ["/api/nodes", "/api/nodes/assign", "/api/nodes/delete"]
        )

    async def test_read_errors_are_specific_without_leaking_gateway_content(self):
        for response, reason in (
            (web.Response(text="<html>private</html>", content_type="text/html"), "HTML"),
            (web.Response(text="private", content_type="application/json"), "invalid JSON"),
            (web.Response(status=403, headers={"cf-mitigated": "challenge"}), "Cloudflare challenge"),
            (web.Response(status=429), "rate limited"),
        ):
            self.responses = [response]
            with self.assertRaisesRegex(Uncertain, reason) as err:
                await self.api.nodes()
            self.assertIn("GET /api/nodes", str(err.exception))
            self.assertNotIn("private", str(err.exception))
        self.assertEqual(len(self.requests), 4)

    async def test_transport_errors_are_classified_and_redacted(self):
        cases = (
            (TimeoutError("sensitive"), "timed out", 2),
            (aiohttp.ClientConnectorDNSError(None, OSError("sensitive")), "DNS", 2),
            (aiohttp.ClientConnectorCertificateError(None, ValueError("sensitive")), "TLS", 1),
            (aiohttp.ServerDisconnectedError("sensitive"), "connection", 2),
            (aiohttp.ClientPayloadError("sensitive"), "incomplete", 2),
        )
        for failure, reason, attempts in cases:
            with (
                patch.object(self.session, "request", side_effect=failure) as send,
                patch("gateway.asyncio.sleep", new_callable=AsyncMock),
                patch("gateway.LOG.warning"),
                self.assertRaisesRegex(Uncertain, reason) as err,
            ):
                await self.api.nodes()
            self.assertEqual(send.call_count, attempts)
            self.assertNotIn("sensitive", str(err.exception))

    async def test_reserved_and_other_400(self):
        self.status = 400
        self.body = {"error": "port is reserved"}
        with self.assertRaises(PortConflict):
            await self.api.create("test", port_group(11))
        self.body = {"error": "pool does not allow requested range"}
        with self.assertRaises(Rejected):
            await self.api.create("test", port_group(11))

    async def test_response_validation(self):
        self.assertEqual(api_base("https://gateway.invalid/api/"), "https://gateway.invalid/api")
        self.assertEqual(api_base("https://gateway.invalid/"), "https://gateway.invalid/api")
        with self.assertRaises(ValueError):
            api_base("http://gateway.invalid")
        for raw in (None, {}, [{}], [{"id": "x", "assigned_ports": "1-70000"}]):
            with self.assertRaises(Uncertain):
                parse_nodes(raw)
        self.body = {"node": {"id": "x", "assigned_ports": "22"}}
        with self.assertRaises(Uncertain):
            await self.api.create("test", port_group(11))

    async def test_dashboard_node_map_and_envelopes(self):
        first = {"id": "a", "name": "first", "assigned_ports": "11,111-113", "token": "private"}
        second = {"id": "b", "name": "second", "assigned_ports": "25570"}
        mapping = {"a": first, "b": second}
        for body in (
            mapping,
            {"nodes": mapping},
            {"data": mapping},
            {"data": {"nodes": mapping}},
            [first, second],
            {"nodes": [first, second]},
            {"data": [first, second]},
        ):
            with self.subTest(layout=type(body).__name__):
                self.body = body
                rows = await self.api.nodes()
                self.assertEqual([node.id for node in rows], ["a", "b"])
                self.assertEqual(rows[0].ports, {11, 111, 112, 113})
                self.assertNotIn("private", repr(rows))
                self.assertEqual(self.api.node_source, "/api/nodes")
        self.assertTrue(all(req[1] == "/api/nodes" for req in self.requests))
        self.assertEqual(parse_nodes({"nodes": {}}), [])
        self.assertEqual(parse_nodes({"nodes": {"one": {"assigned_ports": "123"}}})[0].id, "one")

    async def test_bare_empty_or_unknown_uses_read_only_dashboard_inventory(self):
        self.overview = {
            "nodes": {"x": {"id": "x", "name": "test", "assigned_ports": "11115"}},
            "rules": [{"id": "not-a-node"}],
            "resellers": {"other": {}},
        }
        for body in ({}, None, {"nodes": None}, {"unrecognized": "private"}):
            self.body = body
            self.requests.clear()
            rows = await self.api.nodes()
            self.assertEqual(rows[0].ports, {11115})
            self.assertEqual(self.api.node_source, "/api/overview")
            self.assertEqual(
                [(r[0], r[1]) for r in self.requests], [("GET", "/api/nodes"), ("GET", "/api/overview")]
            )
        self.overview = {"nodes": {}, "rules": {}}
        self.assertEqual(await self.api.nodes(), [])

    async def test_invalid_rows_never_result_in_free_ports(self):
        self.overview = {"nodes": {}}
        for bad in (
            {"nodes": {"a": {"id": "b", "assigned_ports": "11"}}},
            {"nodes": {"a": {"id": "a", "assigned_ports": "11"}, "b": "private"}},
            {"nodes": {"a": {"id": "a", "assigned_ports": "70000"}}},
            {"nodes": [{"id": "a", "assigned_ports": "11"}, {"id": "a", "assigned_ports": "12"}]},
        ):
            self.body = bad
            with self.assertRaises(Uncertain) as caught:
                await self.api.nodes()
            self.assertNotIn("private", str(caught.exception))
        self.assertTrue(all(r[1] == "/api/nodes" for r in self.requests))

    async def test_unreadable_inventory_blocks_deployment_and_spending(self):
        self.body = {"unrecognized": "sensitive"}
        self.overview = {"rules": [], "token": "sensitive"}
        with tempfile.TemporaryDirectory() as temp:
            book = Book(Path(temp) / "leases.sqlite3", "test")
            try:
                service = Service(book, self.api, set())
                with self.assertRaises(Uncertain) as error:
                    await service.deploy(1, 2, 4)
                self.assertNotIn("sensitive", str(error.exception))
                self.assertEqual(book.spent(1), 0)
                self.assertEqual(book.all(), [])
                self.assertTrue(all(r[0] == "GET" for r in self.requests))
                self.overview = {"nodes": {"a": {"id": "a", "assigned_ports": "11115"}}}
                self.assertEqual(service.available(await self.api.nodes())[0], 12)
            finally:
                book.close()
