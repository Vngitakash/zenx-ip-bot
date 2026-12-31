import unittest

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


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.status = 200
        self.body = {}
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
        if self.status == 302:
            raise web.HTTPFound("/redirect")
        if self.status == 204:
            return web.Response(status=self.status)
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
