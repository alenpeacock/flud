"""
Membership.py -- a node's view of network membership.

Two things live here:

1. AddressBook: every peer this node knows (ID, address, key, last time it
   was seen), persisted in FLUDHOME/peers.db so a restarted node doesn't
   cold-bootstrap from the gateway with an empty routing table (previously
   known nodes were never saved).

2. Gossip: a lightweight anti-entropy exchange.  Every GOSSIP_INTERVAL a
   node swaps membership with one random peer (a digest first, the member
   list only if the digests differ).  At flud's target scale (hundreds to
   a few thousand nodes) the full membership is ~100-300 KB, so every node
   converges on knowing every live node, and DHT operations can go
   straight to the k closest nodes for a key ("one-hop" routing) instead
   of walking O(log N) sequential rounds.  Iterative Kademlia lookups
   remain the fallback when the view is incomplete, so correctness never
   depends on gossip having converged, and nothing is centralized.

Gossip-learned entries are non-authoritative: they never overwrite an
address learned by direct, authenticated contact, and every entry's ID is
checked against its public key before use.
"""

import asyncio
import hashlib
import logging
import os
import random
import sqlite3
import threading
import time

from flud.identity import PeerKey

logger = logging.getLogger("flud.membership")

GOSSIP_INTERVAL_S = float(os.environ.get("FLUD_GOSSIP_INTERVAL_S", 15))
GOSSIP_MAX_MEMBERS = 256
MEMBER_TTL_S = float(os.environ.get("FLUD_MEMBER_TTL_S", 6 * 3600))
SUSPECT_FAILURES = 3
FLUSH_INTERVAL_S = 30.0


class AddressBook:
    def __init__(self, path):
        self.path = path
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS peers ("
                "id TEXT PRIMARY KEY, host TEXT, port INTEGER, pub TEXT, "
                "last_seen REAL, failures INTEGER)")
        if "direct" not in {row[1] for row in self._db.execute("PRAGMA table_info(peers)")}:
            self._db.execute("ALTER TABLE peers ADD COLUMN direct INTEGER NOT NULL DEFAULT 0")
        self._direct = set()
        self._lock = threading.Lock()
        self.entries = {}       # id_hex -> [host, port, pub, last_seen, failures]
        self._dirty = set()
        self._digest = None
        for row in self._db.execute(
                "SELECT id, host, port, pub, last_seen, failures, direct FROM peers"):
            self.entries[row[0]] = [row[1], int(row[2]), row[3], row[4] or 0.0,
                    row[5] or 0]
            if row[6]:
                self._direct.add(row[0])

    def seen(self, nid, host, port, pub, when=None, direct=True):
        when = time.time() if when is None else when
        with self._lock:
            if direct:
                self._direct.add(nid)
            cur = self.entries.get(nid)
            if cur is None:
                self.entries[nid] = [host, int(port), pub, when, 0]
                self._digest = None
            else:
                if direct:
                    cur[0], cur[1] = host, int(port)
                    cur[4] = 0
                cur[2] = pub
                if direct and when > cur[3]:
                    cur[3] = when
            self._dirty.add(nid)

    def verified(self, nid):
        return nid in self._direct

    def failed(self, nid):
        with self._lock:
            cur = self.entries.get(nid)
            if cur is not None:
                cur[4] += 1
                self._dirty.add(nid)

    def failed_addr(self, host, port):
        port = int(port)
        for nid, e in list(self.entries.items()):
            if e[0] == host and e[1] == port:
                self.failed(nid)

    def is_suspect(self, nid):
        cur = self.entries.get(nid)
        return cur is not None and cur[4] >= SUSPECT_FAILURES

    def live(self, now=None):
        """[(host, port, id_int, pub)] for peers seen recently and not
        currently failing."""
        now = time.time() if now is None else now
        out = []
        for nid, (host, port, pub, last_seen, failures) in list(self.entries.items()):
            if failures >= SUSPECT_FAILURES:
                continue
            if last_seen and now - last_seen > MEMBER_TTL_S:
                continue
            out.append((host, port, int(nid, 16), pub))
        return out

    def digest(self):
        d = self._digest
        if d is None:
            d = hashlib.sha256("|".join(sorted(self.entries)).encode()).hexdigest()
            self._digest = d
        return d

    def export(self, limit=GOSSIP_MAX_MEMBERS):
        now = time.time()
        rows = [(nid, e) for nid, e in list(self.entries.items())
                if e[4] < SUSPECT_FAILURES and (not e[3] or now - e[3] <= MEMBER_TTL_S)]
        if len(rows) > limit:
            verified = [row for row in rows if self.verified(row[0])]
            hints = [row for row in rows if not self.verified(row[0])]
            rows = random.sample(verified, min(limit, len(verified)))
            rows += random.sample(hints, min(limit - len(rows), len(hints)))
        return [[e[0], e[1], nid, e[2]] for nid, e in rows]

    def expire(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            stale = [nid for nid, e in self.entries.items()
                     if e[3] and now - e[3] > MEMBER_TTL_S * 2]
            for nid in stale:
                del self.entries[nid]
                self._direct.discard(nid)
                self._dirty.add(nid)
            if stale:
                self._digest = None
        return stale

    def flush(self):
        with self._lock:
            dirty, self._dirty = self._dirty, set()
            rows = []
            gone = []
            for nid in dirty:
                e = self.entries.get(nid)
                if e is None:
                    gone.append((nid,))
                else:
                    rows.append((nid, e[0], e[1], e[2], e[3], e[4], int(self.verified(nid))))
        if rows:
            self._db.executemany("INSERT OR REPLACE INTO peers VALUES (?,?,?,?,?,?,?)", rows)
        if gone:
            self._db.executemany("DELETE FROM peers WHERE id=?", gone)

    def close(self):
        try:
            self.flush()
        finally:
            self._db.close()


def closest_known(node, key, count):
    """The `count` live known nodes XOR-closest to key (one-hop routing)."""
    book = getattr(node, "address_book", None)
    pool = {}
    if book is not None:
        for entry in book.live():
            pool[entry[2]] = entry
    for entry in node.config.routing.findNode(key):
        pool.setdefault(int(entry[2]), tuple(entry))
    return sorted(pool.values(), key=lambda e: int(e[2]) ^ key)[:count]


def onehop_enabled(node):
    if os.environ.get("FLUD_ONEHOP", "1") == "0":
        return False
    book = getattr(node, "address_book", None)
    return book is not None and len(book.entries) > 0


# --------------------------------------------------------------------------
# gossip
# --------------------------------------------------------------------------

def handle_members(node, args):
    """Server side of the gossip exchange."""
    book = node.address_book
    digest = book.digest()
    if args.get("digest") == digest:
        return {"digest": digest}
    # merge what the caller sent us, then return our view
    _merge(node, args.get("members") or [])
    return {"digest": book.digest(), "members": book.export()}


def _merge(node, members):
    from flud.protocol.FludCommUtil import getCanonicalIP, updateNode
    for m in members[:GOSSIP_MAX_MEMBERS]:
        try:
            host, port, nid, pub = m[0], int(m[1]), m[2], m[3]
            key = PeerKey.from_wire(pub)
            if key.id() != nid or not host or not 0 < port < 65536:
                continue
            updateNode(node.client, node.config, getCanonicalIP(host), port, key,
                    nid, authoritative=False)
        except Exception:
            continue


async def gossip_once(node):
    book = node.address_book
    peers = [e for e in book.live() if "%064x" % e[2] != node.config.nodeID]
    if not peers:
        return False
    host, port, _nid, pub = random.choice(peers)
    try:
        conn = await node.peers.get(host, port, expected_key=pub)
        result = await conn.call("members", {"digest": book.digest(),
                "members": book.export()}, timeout=10.0)
    except Exception as exc:
        logger.debug("gossip with %s:%s failed: %s", host, port, exc)
        return False
    from flud.protocol.FludCommUtil import updateNode
    updateNode(node.client, node.config, host, port, conn.peer_key)
    if "members" in result:
        _merge(node, result["members"])
    return True


async def gossip_loop(node):
    # a quick first exchange right after start, then periodic
    await asyncio.sleep(min(2.0, GOSSIP_INTERVAL_S))
    last_flush = time.monotonic()
    while True:
        try:
            await gossip_once(node)
            if time.monotonic() - last_flush > FLUSH_INTERVAL_S:
                node.address_book.expire()
                await asyncio.to_thread(node.address_book.flush)
                last_flush = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("gossip round failed")
        await asyncio.sleep(GOSSIP_INTERVAL_S * (0.5 + random.random()))
