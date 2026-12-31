"""Small client for the Hosting Shared Reseller API. Never log raw responses."""

import asyncio
import logging
import re
import shlex
from collections import defaultdict
from dataclasses import dataclass, field, replace
from ipaddress import IPv4Address
from typing import Any
from urllib.parse import urlsplit

import aiohttp

LOG = logging.getLogger("zenx.gateway")
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=25, connect=8, sock_read=18)
TEMPORARY_CODES = {408, 502, 503, 504, 520, 521, 522, 523, 524}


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


class TemporaryFailure(Uncertain):
    """Safe to retry only when the original request was a read."""


class UnknownCollection(Uncertain):
    """No identifiable node collection was returned."""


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


def node_token(value: Any, forbidden: str) -> str:
    """Accept a single printable node credential, never the gateway's own key."""
    if not isinstance(value, str):
        return ""
    token = value.strip()
    if (
        not re.fullmatch(r"[a-zA-Z0-9_.~+/=-]{1,960}", token)
        or token == forbidden
        or "..." in token
        or re.fullmatch(r"[xX]+", token)
        or token.lower() in ("redacted", "undefined", "null", "hidden", "masked", "none")
    ):
        return ""
    return token


def install_token(command: str, forbidden: str) -> str:
    # Only parse the node agent's --token argument. Never run the command.
    try:
        args = shlex.split(command)
    except ValueError:
        return ""
    values = []
    for i, word in enumerate(args):
        if word == "--token" and i + 1 < len(args):
            values.append(args[i + 1])
        elif word.startswith("--token="):
            values.append(word.partition("=")[2])
    return node_token(values[0], forbidden) if len(values) == 1 else ""


@dataclass(frozen=True)
class Node:
    id: str | int
    name: str
    ports: set[int]
    ip: str = ""
    token: str = field(default="", repr=False, compare=False)

    @classmethod
    def parse(cls, raw: Any, *, exclude_key: str | None = None) -> "Node":
        try:
            if not isinstance(raw, dict):
                raise TypeError
            node_id = raw["id"]
            if type(node_id) not in (str, int) or not str(node_id).strip():
                raise ValueError
            name = raw.get("name", "")
            if not isinstance(name, str):
                raise TypeError
            token = ""
            if exclude_key is not None:
                token = node_token(raw.get("token"), exclude_key) or node_token(
                    raw.get("node_token"), exclude_key
                )
                if not token and isinstance(raw.get("install_command"), str):
                    token = install_token(raw["install_command"], exclude_key)
            return cls(node_id, name, port_set(raw["assigned_ports"]), ipv4(raw.get("public_ip")), token)
        except (KeyError, TypeError, ValueError):
            raise Uncertain("Unexpected node format. Check the gateway's /api/nodes response.") from None


def ipv4(raw: Any) -> str:
    try:
        return str(IPv4Address(str(raw)))
    except ValueError:
        return ""


def parse_nodes(raw: Any, *, overview: bool = False, exclude_key: str | None = None) -> list[Node]:
    """Accept arrays and the dashboard's ID-keyed node maps. Never skip a malformed row."""
    if isinstance(raw, dict) and "nodes" not in raw and "data" in raw:
        raw = raw["data"]
    named = isinstance(raw, dict) and "nodes" in raw
    if named:
        raw = raw["nodes"]
    elif overview:
        # An overview also contains rules, pools and other non-node collections.
        raise UnknownCollection("Missing nodes field in /api/overview.")

    if isinstance(raw, list):
        nodes = [Node.parse(item, exclude_key=exclude_key) for item in raw]
    elif isinstance(raw, dict):
        if not named and not any(
            isinstance(item, dict) and "assigned_ports" in item for item in raw.values()
        ):
            # A bare {} could be a missing result. Confirm empty inventories via /overview.
            raise UnknownCollection("Unrecognized node object from /api/nodes.")
        nodes = []
        for key, item in raw.items():
            if not isinstance(item, dict):
                raise Uncertain("Invalid entry in the gateway's node map.")
            if "id" not in item and named:
                item = {**item, "id": key}
            node = Node.parse(item, exclude_key=exclude_key)
            if str(node.id) != str(key):
                raise Uncertain("The gateway returned a node ID that disagrees with its map key.")
            nodes.append(node)
    else:
        raise UnknownCollection(f"Unsupported node collection type ({type(raw).__name__}).")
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
        self.node_source = "/api/nodes"

    async def _request(self, method: str, path: str, payload: dict | None = None) -> Any:
        try:
            return await self._send(method, path, payload)
        except TemporaryFailure as exc:
            if method != "GET":
                raise
            LOG.warning("%s Retrying this read once.", exc)
        await asyncio.sleep(1)
        return await self._send(method, path, payload)

    async def _send(self, method: str, path: str, payload: dict | None) -> Any:
        operation = f"{method} /api{path}"
        try:
            async with self.session.request(
                method,
                self.base + path,
                headers=self.headers,
                json=payload,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                status = response.status
                if response.headers.get("cf-mitigated") == "challenge":
                    raise Uncertain(
                        f"{operation} received a Cloudflare challenge (HTTP {status}). "
                        "Ask the gateway operator to check API access for this VPS."
                    )
                if status == 401:
                    raise Rejected(f"{operation} returned HTTP 401. Check API_KEY.")
                if status == 403:
                    raise Rejected(
                        f"{operation} returned HTTP 403. Check gateway access and key permissions."
                    )
                if status == 404 and path == "/overview":
                    raise Rejected(f"{operation} is unavailable (HTTP 404).")
                if status == 429:
                    raise Uncertain(
                        f"{operation} was rate limited (HTTP 429). Wait before checking again."
                    )
                if 300 <= status < 400:
                    raise Uncertain(
                        f"{operation} redirected (HTTP {status}). Check API_BASE_URL. "
                        "The bot does not forward credentials through redirects."
                    )
                if status in TEMPORARY_CODES:
                    raise TemporaryFailure(
                        f"{operation} returned HTTP {status}. Gateway temporarily unavailable."
                    )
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
                    raise Uncertain(f"{operation} returned HTTP {status}. Check the gateway.")
                if path in ("/nodes/delete", "/nodes/assign") and (
                    status == 204 or response.content_length == 0
                ):
                    return None
                try:
                    body = await response.json(content_type=None)
                except ValueError:
                    # Describe the format, never the page or any tokens in the body.
                    prefix = (await response.read())[:100].lstrip().lower()
                    if response.content_type == "text/html" or prefix.startswith(
                        (b"<html", b"<!doctype")
                    ):
                        raise Uncertain(
                            f"{operation} returned HTML (HTTP {status}). "
                            "Check the dashboard URL and reverse proxy."
                        ) from None
                    raise Uncertain(
                        f"{operation} returned invalid JSON (HTTP {status}). "
                        "Check the gateway response format."
                    ) from None
                if isinstance(body, dict) and (body.get("error") or body.get("success") is False):
                    raise Uncertain(f"{operation} returned an API error (HTTP {status}).")
                return body
        except aiohttp.ClientConnectorDNSError:
            raise TemporaryFailure(
                f"{operation} could not resolve the gateway hostname. Check Docker DNS."
            ) from None
        except aiohttp.ClientSSLError:
            raise Uncertain(
                f"{operation} failed TLS verification. Check the certificate and VPS clock."
            ) from None
        except TimeoutError:
            raise TemporaryFailure(
                f"{operation} timed out. Check VPS connectivity and gateway response time."
            ) from None
        except aiohttp.ClientPayloadError:
            raise TemporaryFailure(
                f"{operation} received an incomplete or corrupted response."
            ) from None
        except aiohttp.ClientConnectionError:
            raise TemporaryFailure(
                f"{operation} could not establish or keep a connection to the gateway."
            ) from None
        except (aiohttp.InvalidURL, ValueError):
            raise Uncertain(
                f"{operation} could not prepare the request. Check API_BASE_URL and the key format."
            ) from None
        except aiohttp.ClientError as exc:
            raise Uncertain(
                f"{operation} failed ({type(exc).__name__}). Check the gateway and proxy."
            ) from None

    async def nodes(self) -> list[Node]:
        body = await self._request("GET", "/nodes")
        try:
            nodes = parse_nodes(body)
        except UnknownCollection as first:
            # Use the same read-only inventory as the gateway dashboard. Do not
            # fall back on HTTP errors, conflicting IDs or malformed node records.
            overview = await self._request("GET", "/overview")
            try:
                nodes = parse_nodes(overview, overview=True)
            except UnknownCollection as second:
                raise Uncertain(
                    f"Cannot verify gateway ports. /api/nodes: {first} /api/overview: {second}"
                ) from None
            self.node_source = "/api/overview"
        else:
            self.node_source = "/api/nodes"
        return nodes

    async def login_nodes(self, ids: set[str]) -> list[Node]:
        """Read node credentials only for private delivery, never for routine inventory."""
        key = self.headers["Authorization"].removeprefix("Bearer ")
        extra = []
        try:
            raw = await self._request("GET", "/overview")
            nodes = parse_nodes(raw, overview=True, exclude_key=key)
        except (Rejected, UnknownCollection):
            # Some keys expose nodes without granting access to the full dashboard.
            nodes = parse_nodes(await self._request("GET", "/nodes"), exclude_key=key)
        else:
            if ids - {str(n.id) for n in nodes if n.token}:
                try:
                    extra = parse_nodes(await self._request("GET", "/nodes"), exclude_key=key)
                except GatewayError:
                    extra = []

        # Reject a credential shared with any other node, including the main node.
        owners = defaultdict(set)
        for node in nodes + extra:
            if node.token:
                owners[node.token].add(str(node.id))
        selected = {str(n.id): n for n in nodes if str(n.id) in ids}
        for other in extra:
            node_id = str(other.id)
            if node_id not in ids:
                continue
            node = selected.get(node_id)
            if node is None:
                selected[node_id] = other
            elif (
                node.name != other.name
                or node.ports != other.ports
                or (node.token and other.token and node.token != other.token)
            ):
                selected[node_id] = replace(node, token="")
            elif not node.token:
                selected[node_id] = other
        return [
            n if n.token and len(owners[n.token]) == 1 else replace(n, token="")
            for n in selected.values()
        ]

    async def create(self, name: str, ports: str) -> tuple[Node, str, str]:
        payload = {"name": name, "assigned_ports": ports, "auto_forward": self.auto_forward}
        if self.reseller_id:
            payload["reseller_id"] = self.reseller_id
        body = await self._request("POST", "/nodes", payload)
        if not isinstance(body, dict):
            raise Uncertain("Missing node response.")
        key = self.headers["Authorization"].removeprefix("Bearer ")
        node = Node.parse(body.get("node"), exclude_key=key)
        if (node.name and node.name != name) or node.ports != port_set(ports):
            raise Uncertain("Returned allocation does not match the request.")
        command = body.get("install_command")
        if not isinstance(command, str) or key in command:
            command = ""
        explicit = node.token or node_token(body.get("node_token"), key)
        embedded = install_token(command, key)
        if explicit and embedded and explicit != embedded:
            # Conflicting secrets must never reach a recipient.
            command, explicit, embedded = "", "", ""
        return replace(node, token=explicit or embedded), ipv4(body.get("public_ip")) or node.ip, command

    async def delete(self, node_id: str | int) -> None:
        await self._request("POST", "/nodes/delete", {"node_id": node_id})

    async def assign(self, node_id: str | int, ports: str) -> None:
        await self._request("POST", "/nodes/assign", {"node_id": node_id, "assigned_ports": ports})
