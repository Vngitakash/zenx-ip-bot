"""Durable allocations. All gateway mutations run under one asyncio lock."""

import asyncio
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from gateway import (
    Gateway,
    GatewayError,
    Node,
    PortConflict,
    Problem,
    Rejected,
    Uncertain,
    port_group,
    port_set,
)

PERIOD = 28 * 24 * 60 * 60
SLOTS = {n: port_set(port_group(n)) for n in range(11, 100)}
BASE_COST = 4
EXTRA_POOL = set(range(20000, 25000))
log = logging.getLogger("zenx.leases")


def ranges(ports: set[int]) -> str:
    """Compress extra ports into a gateway-compatible list of ranges."""
    result = []
    ordered = sorted(ports)
    i = 0
    while i < len(ordered):
        start = end = ordered[i]
        i += 1
        while i < len(ordered) and ordered[i] == end + 1:
            end = ordered[i]
            i += 1
        result.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(result)


@dataclass(frozen=True)
class PrivateSetup:
    command: str = field(default="", repr=False)
    token: str = field(default="", repr=False)


@dataclass(frozen=True)
class Lease:
    ref: str
    slot: int
    owner: int
    admin: int
    created: int
    expires: int
    state: str = "pending"
    node_id: str | int | None = None
    ip: str = ""
    extra: str = ""
    updating: str = ""
    paid: int = BASE_COST

    @property
    def name(self) -> str:
        return f"zenx-{self.slot}-{self.ref}"

    @property
    def ports(self) -> str:
        return port_group(self.slot) + ("," + self.extra if self.extra else "")

    def matches(self, node: Node) -> bool:
        return (
            self.name == node.name
            and (self.node_id is None or str(self.node_id) == str(node.id))
            and node.ports == SLOTS[self.slot] | port_set(self.extra)
        )


class Book:
    def __init__(self, path: Path, scope: str):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = self.db = sqlite3.connect(path, timeout=1, isolation_level=None)
        try:
            # Keep exclusive access for this process, even between transactions.
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
            db.execute("CREATE TABLE IF NOT EXISTS config (scope TEXT NOT NULL)")
            saved = db.execute("SELECT scope FROM config").fetchone()
            if saved and saved[0] != scope:
                raise Problem("This database belongs to another guild, API base or reseller.")
            if not saved:
                db.execute("INSERT INTO config VALUES (?)", (scope,))
            db.execute("""CREATE TABLE IF NOT EXISTS leases (
                ref TEXT PRIMARY KEY, slot INTEGER NOT NULL UNIQUE,
                owner INTEGER NOT NULL, admin INTEGER NOT NULL,
                created INTEGER NOT NULL, expires INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','active','held')),
                node_id UNIQUE, ip TEXT NOT NULL, extra TEXT NOT NULL,
                updating TEXT NOT NULL, paid INTEGER NOT NULL
            )""")
            db.execute("CREATE TABLE IF NOT EXISTS staff (member INTEGER PRIMARY KEY)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS spent (member INTEGER PRIMARY KEY, amount INTEGER NOT NULL)"
            )
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                member INTEGER PRIMARY KEY, message INTEGER UNIQUE, created INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS dashboard_delivery (
                ref TEXT PRIMARY KEY, state TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS deletion_attempts (
                ref TEXT PRIMARY KEY, node_id TEXT NOT NULL, expires INTEGER NOT NULL, ports TEXT NOT NULL
            )""")
            db.commit()
        except BaseException:
            db.close()
            raise

    def all(self) -> list[Lease]:
        return [Lease(*r) for r in self.db.execute("SELECT * FROM leases ORDER BY slot")]

    def get(self, ref: str) -> Lease:
        row = self.db.execute("SELECT * FROM leases WHERE ref=?", (ref.strip().lower(),)).fetchone()
        if not row:
            raise Problem("Unknown lease. Check /leases for its ID.")
        return Lease(*row)

    def save(self, lease: Lease) -> Lease:
        self.db.execute(
            """INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ref) DO UPDATE SET expires=excluded.expires, state=excluded.state,
                node_id=excluded.node_id, ip=excluded.ip, extra=excluded.extra,
                updating=excluded.updating, paid=excluded.paid""",
            (
                lease.ref,
                lease.slot,
                lease.owner,
                lease.admin,
                lease.created,
                lease.expires,
                lease.state,
                lease.node_id,
                lease.ip,
                lease.extra,
                lease.updating,
                lease.paid,
            ),
        )
        return lease

    def forget(self, ref: str) -> None:
        row = self.get(ref)
        self.db.execute("BEGIN")
        try:
            if row.state == "held":
                self.db.execute(
                    """INSERT INTO spent VALUES (?,?) ON CONFLICT(member)
                    DO UPDATE SET amount=amount+excluded.amount""",
                    (row.owner, row.paid),
                )
            self.db.execute("DELETE FROM dashboard_delivery WHERE ref=?", (ref,))
            self.clear_deletion(ref)
            self.db.execute("DELETE FROM leases WHERE ref=?", (ref,))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def spent(self, member: int) -> int:
        saved = self.db.execute("SELECT amount FROM spent WHERE member=?", (member,)).fetchone()
        return (saved[0] if saved else 0) + sum(r.paid for r in self.all() if r.owner == member)

    def delivery(self, ref: str) -> str:
        row = self.db.execute("SELECT state FROM dashboard_delivery WHERE ref=?", (ref,)).fetchone()
        return row[0] if row else ""

    def mark_delivery(self, ref: str, state: str):
        if state not in {"sending", "delivered", "instructions", "failed"}:
            raise ValueError("Invalid delivery state.")
        self.db.execute("INSERT OR REPLACE INTO dashboard_delivery VALUES (?,?)", (ref, state))

    def record_deletion(self, row: Lease):
        self.db.execute(
            "INSERT OR REPLACE INTO deletion_attempts VALUES (?,?,?,?)",
            (row.ref, str(row.node_id), row.expires, row.ports),
        )

    def deletion_attempted(self, row: Lease) -> bool:
        saved = self.db.execute(
            "SELECT node_id,expires,ports FROM deletion_attempts WHERE ref=?", (row.ref,)
        ).fetchone()
        return saved == (str(row.node_id), row.expires, row.ports)

    def clear_deletion(self, ref: str):
        self.db.execute("DELETE FROM deletion_attempts WHERE ref=?", (ref,))

    def set_staff(self, member: int, allow: bool) -> None:
        query = "INSERT OR IGNORE INTO staff VALUES (?)" if allow else "DELETE FROM staff WHERE member=?"
        self.db.execute(query, (member,))

    def is_staff(self, member: int) -> bool:
        return self.db.execute("SELECT 1 FROM staff WHERE member=?", (member,)).fetchone() is not None

    def request(self, member: int):
        return self.db.execute(
            "SELECT message, created FROM requests WHERE member=?", (member,)
        ).fetchone()

    def open_request(self, member: int, message: int, created: int):
        self.db.execute("INSERT OR REPLACE INTO requests VALUES (?,?,?)", (member, message, created))

    def close_request(self, member: int):
        self.db.execute("DELETE FROM requests WHERE member=?", (member,))

    def requester(self, message: int) -> int:
        row = self.db.execute("SELECT member FROM requests WHERE message=?", (message,)).fetchone()
        if not row:
            raise Problem("This request was already handled or replaced.")
        return row[0]

    def close(self) -> None:
        self.db.close()


class Service:
    def __init__(self, book: Book, gateway: Gateway, exclude: set[int], clock=time.time):
        self.book = book
        self.gateway = gateway
        self.exclude = exclude
        self.clock = clock
        self.lock = asyncio.Lock()

    def available(self, nodes: list[Node]) -> list[int]:
        used = self.exclude.copy()
        for node in nodes:
            used.update(node.ports)
        blocked = {lease.slot for lease in self.book.all()}
        return [n for n, ports in SLOTS.items() if n not in blocked and ports.isdisjoint(used)]

    def credits(self, member: int, verified: int, required: int) -> int:
        spent = self.book.spent(member)
        remaining = verified - spent
        if remaining < required:
            raise Problem(
                f"Requires {required} unused invite(s). Verified total {verified}, "
                f"already spent {spent}. Need {required - remaining} more."
            )
        return remaining

    def extras(self, nodes: list[Node], credits: int, current: str = "") -> str:
        if not credits:
            return current
        pool = EXTRA_POOL - self.exclude
        for node in nodes:
            pool.difference_update(node.ports)
        for row in self.book.all():
            pool.difference_update(port_set(row.extra), port_set(row.updating))
        if len(pool) < credits * 2:
            raise Problem("Not enough free add-on ports for that many invites.")
        extra = ranges(port_set(current) | set(sorted(pool)[: credits * 2]))
        if len(extra) > 850:
            raise Problem("The add-on pool is too fragmented. Check the gateway.")
        return extra

    def recover(self, row: Lease, nodes: list[Node]) -> Lease:
        # An earlier POST may have succeeded even if the socket timed out.
        found = [n for n in nodes if row.matches(n)]
        if len(found) != 1:
            return row
        node = found[0]
        return self.book.save(replace(row, node_id=node.id, ip=node.ip, state="active"))

    async def deploy(self, owner: int, admin: int, verified: int) -> tuple[Lease, PrivateSetup]:
        async with self.lock:
            for previous in self.book.all():
                if previous.owner == owner and previous.state == "active":
                    raise Problem("This member already has a lease. Use /addports or /renew.")
                if previous.owner == owner and previous.state == "pending":
                    recovered = self.recover(previous, await self.gateway.nodes())
                    raise Problem(
                        f"Previous request {recovered.ref} is {recovered.state}. "
                        "Check /leases and the dashboard before deploying again."
                    )
            self.credits(owner, verified, BASE_COST)
            nodes = await self.gateway.nodes()
            for slot in self.available(nodes):
                now = int(self.clock())
                row = self.book.save(Lease(secrets.token_hex(6), slot, owner, admin, now, now + PERIOD))
                try:
                    node, ip, command = await self.gateway.create(row.name, row.ports)
                except PortConflict:
                    self.book.forget(row.ref)
                    continue
                except Rejected:
                    self.book.forget(row.ref)
                    raise
                except Uncertain as exc:
                    # Do not repeat a create request whose outcome is unknown.
                    log.warning(
                        "Checking unconfirmed lease %s without repeating creation. %s", row.ref, exc
                    )
                    try:
                        row = self.recover(row, await self.gateway.nodes())
                    except GatewayError as check_error:
                        log.warning("Could not verify lease %s. %s", row.ref, check_error)
                    if row.state == "active":
                        return row, PrivateSetup()
                    raise Problem(
                        f"Creation of {row.name} is unconfirmed. Check the dashboard and "
                        "/leases. The bot will recheck without creating a duplicate."
                    ) from None
                row = self.book.save(replace(row, node_id=node.id, state="active", ip=ip))
                return row, PrivateSetup(command, node.token)
            raise Problem(
                "No complete port group is available. Check /leases, the gateway and EXCLUDED_PORTS."
            )

    def current(self, member: int) -> Lease:
        for row in self.book.all():
            if row.owner == member and row.state == "active" and row.expires > self.clock():
                if row.updating:
                    raise Problem("An earlier port change is awaiting verification. Check the gateway.")
                return row
        raise Problem("This member has no active, unexpired lease.")

    async def renew(self, member: int, verified: int) -> Lease:
        async with self.lock:
            row = self.current(member)
            self.credits(member, verified, BASE_COST)
            if not any(row.matches(node) for node in await self.gateway.nodes()):
                raise Problem("Gateway allocation is missing or changed. Check the dashboard.")
            if row.expires <= self.clock():
                raise Problem("Lease expired during verification. Deploy a new one.")
            return self.book.save(replace(row, expires=row.expires + PERIOD, paid=row.paid + BASE_COST))

    def reconcile_change(self, row: Lease, nodes: list[Node]) -> Lease:
        updated = replace(row, extra=row.updating, updating="")
        if any(updated.matches(n) for n in nodes):
            cost = (len(port_set(updated.extra)) - len(port_set(row.extra))) // 2
            return self.book.save(replace(updated, paid=row.paid + cost))
        if any(row.matches(n) for n in nodes):
            return self.book.save(replace(row, updating=""))
        return row

    async def addports(self, member: int, verified: int, pairs: int = 1) -> Lease:
        async with self.lock:
            row = self.current(member)
            if not 1 <= pairs <= len(EXTRA_POOL) // 2:
                raise Problem("Choose between 1 and 2500 pairs of extra ports.")
            self.credits(member, verified, pairs)
            nodes = await self.gateway.nodes()
            if not any(row.matches(n) for n in nodes) or row.expires <= self.clock():
                raise Problem("Allocation changed or expired. Check the gateway.")
            target = self.extras(nodes, pairs, row.extra)
            row = self.book.save(replace(row, updating=target))
            updated = replace(row, extra=target, updating="", paid=row.paid + pairs)
            try:
                await self.gateway.assign(row.node_id, updated.ports)
            except Rejected:
                self.book.save(replace(row, updating=""))
                raise
            except Uncertain as exc:
                log.warning("Checking unconfirmed port update for %s. %s", row.ref, exc)
                actual = self.reconcile_change(row, await self.gateway.nodes())
                if actual.extra == target:
                    return actual
                raise Problem(
                    "Port change unconfirmed. Check /leases and the gateway before retrying."
                ) from None
            return self.book.save(updated)

    async def delete_ip(self, confirmed: Lease) -> Lease:
        """End only the allocation shown to the admin. Keep its ports held until /release."""
        async with self.lock:
            row = self.current(confirmed.owner)
            if row != confirmed or row.node_id is None:
                raise Problem("The lease changed. Check /leases and start /deleteip again.")

            def candidates(nodes: list[Node]) -> list[Node]:
                return [n for n in nodes if str(n.id) == str(row.node_id) or n.name == row.name]

            def hold() -> Lease:
                ended = self.book.save(replace(row, state="held", expires=int(self.clock())))
                self.book.clear_deletion(row.ref)
                return ended

            found = candidates(await self.gateway.nodes())
            if self.current(row.owner) != confirmed:
                raise Problem("The lease changed during verification. Check /leases.")
            if not found and self.book.deletion_attempted(row):
                # An earlier confirmed POST lost its reply and inventory was unavailable.
                # Finish that exact lease locally, without issuing a second POST.
                return hold()
            if len(found) != 1 or not row.matches(found[0]):
                raise Problem(
                    "No unique gateway match for this lease. Nothing deleted. Check /leases verify:true."
                )
            self.book.record_deletion(row)
            try:
                await self.gateway.delete(row.node_id)
            except Rejected:
                self.book.clear_deletion(row.ref)
                raise
            except Uncertain:
                # A lost POST reply can mean success. Never repeat a deletion on a timeout.
                try:
                    remaining = candidates(await self.gateway.nodes())
                except GatewayError:
                    raise Problem(
                        "Deletion unconfirmed. When the gateway returns, check /leases verify:true. "
                        "Use /deleteip again to finish the removal."
                    ) from None
                if remaining:
                    raise Problem(
                        "Deletion unconfirmed. The node is still listed. Check /leases verify:true."
                    ) from None
            return hold()

    async def sweep(self) -> None:
        async with self.lock:
            rows = [
                r
                for r in self.book.all()
                if r.state == "pending"
                or r.updating
                or (r.state == "active" and r.expires <= self.clock())
            ]
            if not rows:
                return
            nodes = await self.gateway.nodes()
            for row in rows:
                if row.state == "pending":
                    row = self.recover(row, nodes)
                if row.updating:
                    row = self.reconcile_change(row, nodes)
                if row.state != "active" or row.expires > self.clock():
                    continue
                if any(row.matches(node) for node in nodes):
                    try:
                        await self.gateway.delete(row.node_id)
                    except GatewayError as exc:
                        log.warning("Expiry of %s will retry: %s", row.ref, exc)
                        continue
                elif any(str(n.id) == str(row.node_id) or n.name == row.name for n in nodes):
                    log.warning(
                        "Allocation %s changed. Inspect in the dashboard before removal.", row.name
                    )
                    continue
                # A missing node can also mean an earlier delete succeeded before a crash.
                self.book.save(replace(row, state="held"))
                log.info(
                    "Lease %s ended. Verify tunnel closure before reusing group %d.", row.ref, row.slot
                )

    async def release(self, ref: str, tunnel_closed: bool) -> Lease:
        async with self.lock:
            row = self.book.get(ref)
            if row.state == "active":
                raise Problem(
                    "This allocation is still managed. Only held or unconfirmed groups can be released."
                )
            if not tunnel_closed:
                raise Problem("Verify the old tunnel is closed in the dashboard first.")
            nodes = await self.gateway.nodes()
            if any(
                n.name == row.name
                or str(n.id) == str(row.node_id)
                or not n.ports.isdisjoint(port_set(row.ports))
                for n in nodes
            ):
                raise Problem(
                    "The node or some of the ports still appear on the gateway. Release cancelled."
                )
            self.book.forget(row.ref)
            return row
