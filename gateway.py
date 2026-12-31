"""Small client for the Hosting Shared Reseller API. Never log raw responses."""

from dataclasses import dataclass
from ipaddress import IPv4Address
from typing import Any
from urllib.parse import urlsplit

import aiohttp


class Problem(Exception):
    """Safe to show to a Discord administrator."""


class GatewayError(Problem):
    pass


class PortConflict(GatewayError):
    pass


class Rejected(GatewayError):
    """The API explicitly refused the operation."""


class Uncertain(GatewayError):
    """A write may already have reached the gateway."""


def api_base(url: str) -> str:
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/api")
    ):
        raise ValueError("Use an HTTPS gateway address with no credentials or query string.")
    return url if parts.path else url + "/api"


def port_group(first: int) -> str:
    if not 11 <= first <= 99:
        raise ValueError("First port must be between 11 and 99.")
    offset = first - 11
    groups = [str(first)]
    for start, size in ((111, 3), (1111, 6), (11111, 10)):
        low = start + offset * size
        groups.append(f"{low}-{low + size - 1}")
    return ",".join(groups)


def port_set(spec: str) -> set[int]:
    if not isinstance(spec, str):
        raise TypeError("Expected a port list.")
    result = set()
    if not spec.strip():
        return result
    for part in spec.split(","):
        left, separator, right = part.partition("-")
        a = int(left)
        b = int(right) if separator else a
        if not 1 <= a <= b <= 65535:
            raise ValueError("Invalid port or range.")
        result.update(range(a, b + 1))
    return result


@dataclass(frozen=True)
class Node:
    id: str | int
    name: str
    ports: set[int]
    ip: str = ""

    @classmethod
    def parse(cls, raw: Any) -> "Node":
        try:
            if not isinstance(raw, dict):
                raise TypeError
            node_id = raw["id"]
            if type(node_id) not in (str, int) or not str(node_id).strip():
                raise ValueError
            name = raw.get("name", "")
            if not isinstance(name, str):
                raise TypeError
            return cls(node_id, name, port_set(raw["assigned_ports"]), ipv4(raw.get("public_ip")))
        except (KeyError, TypeError, ValueError):
            raise Uncertain("Unexpected node format. Check the gateway's /api/nodes response.") from None


def ipv4(raw: Any) -> str:
    try:
        return str(IPv4Address(str(raw)))
    except ValueError:
        return ""


def parse_nodes(raw: Any) -> list[Node]:
    # GET /nodes may return an array directly or a nodes/data envelope.
    if isinstance(raw, dict):
        raw = raw.get("nodes", raw.get("data"))
        if isinstance(raw, dict) and "nodes" in raw:
            raw = raw["nodes"]
    if not isinstance(raw, list):
        raise Uncertain("Expected a node list from /api/nodes. Check the API URL and key.")
    nodes = [Node.parse(item) for item in raw]
    if len({str(node.id) for node in nodes}) != len(nodes):
        raise Uncertain("The gateway returned duplicate node IDs.")
    return nodes


class Gateway:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        base: str,
        key: str,
        reseller_id: str = "",
        auto_forward: bool = True,
    ):
        self.session = session
        self.base = api_base(base)
        self.headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
        self.reseller_id = reseller_id
        self.auto_forward = auto_forward

    async def _request(self, method: str, path: str, payload: dict | None = None) -> Any:
        try:
            async with self.session.request(
                method,
                self.base + path,
                headers=self.headers,
                json=payload,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as response:
                status = response.status
                if status == 401:
                    raise Rejected("The gateway rejected API_KEY.")
                if status == 403:
                    raise Rejected("The API key lacks permission. Check the reseller pool.")
                if status == 400:
                    try:
                        body = await response.json(content_type=None)
                    except (ValueError, UnicodeError):
                        body = {}
                    message = str(body.get("error", "")).lower() if isinstance(body, dict) else ""
                    if path == "/nodes" and any(
                        word in message
                        for word in (
                            "reserved",
                            "already assigned",
                            "in use",
                            "overlap",
                            "conflict",
                            "already allocated",
                            "not available",
                            "already taken",
                        )
                    ):
                        raise PortConflict("That port set is unavailable.")
                    raise Rejected(
                        "The gateway refused the request. Check the pool, ports and reseller ID."
                    )
                if not 200 <= status < 300:
                    raise Uncertain(
                        f"Gateway returned HTTP {status}. Check the gateway before retrying."
                    )
                if path in ("/nodes/delete", "/nodes/assign") and (
                    status == 204 or response.content_length == 0
                ):
                    return None
                body = await response.json(content_type=None)
                if isinstance(body, dict) and (body.get("error") or body.get("success") is False):
                    raise Uncertain("The gateway did not confirm the operation.")
                return body
        except (TimeoutError, aiohttp.ClientError, ValueError):
            raise Uncertain(
                "Gateway unreachable or invalid response. Check connectivity and API URL."
            ) from None

    async def nodes(self) -> list[Node]:
        return parse_nodes(await self._request("GET", "/nodes"))

    async def create(self, name: str, ports: str) -> tuple[Node, str, str]:
        payload = {"name": name, "assigned_ports": ports, "auto_forward": self.auto_forward}
        if self.reseller_id:
            payload["reseller_id"] = self.reseller_id
        body = await self._request("POST", "/nodes", payload)
        if not isinstance(body, dict):
            raise Uncertain("Missing node response.")
        node = Node.parse(body.get("node"))
        if (node.name and node.name != name) or node.ports != port_set(ports):
            raise Uncertain("Returned allocation does not match the request.")
        command = body.get("install_command")
        return node, ipv4(body.get("public_ip")) or node.ip, command if isinstance(command, str) else ""

    async def delete(self, node_id: str | int) -> None:
        await self._request("POST", "/nodes/delete", {"node_id": node_id})

    async def assign(self, node_id: str | int, ports: str) -> None:
        await self._request("POST", "/nodes/assign", {"node_id": node_id, "assigned_ports": ports})
