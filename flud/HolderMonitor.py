"""
HolderMonitor.py -- notices storage nodes that have disappeared, and repairs
what they held.

The audit loop (FileStore.repair_once) samples segments at random, so on a
large backup it can take months to reach everything a dead node held.  This
loop works from the other end: it pings every node that holds our shares
(one small request per *node*, however many shares it holds), and once a
node has been unreachable for NODE_GRACE_S it repairs every segment with a
share there, most-endangered segments first.

Details that matter:
- Reachability is measured here, by this node, rather than taken from the
  address book: gossip refreshes the book's last_seen for nodes nobody has
  actually contacted.
- Down-since times persist (segments.db), so restarts don't restart the
  clock.  A node is only "gone" after the grace period AND several failed
  checks, so being offline ourselves between two checks isn't enough.
- If no holder at all answers, the problem is most likely our own network,
  and the round is ignored.
- Repairs work in slices, re-pinging holders in between, so a node that
  comes back stops being repaired.
"""

import asyncio
import logging
import os
import random
import time

from flud import FileStore
from flud.identity import PeerKey

logger = logging.getLogger("flud.holders")

CHECK_INTERVAL_S = float(os.environ.get("FLUD_HOLDER_CHECK_INTERVAL_S", 600))
PING_TIMEOUT_S = 10.0
PING_CONCURRENCY = 32
REPAIR_CONCURRENCY = int(os.environ.get("FLUD_REPAIR_CONCURRENCY", 4))
# wait before retrying a segment that couldn't be (fully) repaired
RETRY_S = 3600.0


async def _ping(node, entry):
    try:
        result = await asyncio.wait_for(node.peers.call(entry[0], entry[1], "ping",
                timeout=PING_TIMEOUT_S, expected_key=PeerKey.from_wire(entry[3])),
                2 * PING_TIMEOUT_S)
        return int(result["id"], 16) == int(entry[2])
    except Exception as exc:
        logger.debug("ping %s:%s failed: %s", entry[0], entry[1], exc)
        return False


async def _find_moved(node, nid, old):
    """Last check before writing a node off: does the network know it at a
    different address?"""
    from flud.protocol.FludCommUtil import updateNode
    try:
        found = await node.client.k_find_node(int(nid, 16))
    except Exception:
        return False
    for cand in found.get("k", []):
        if int(cand[2]) != int(nid, 16) or (old and tuple(cand[:2]) == tuple(old[:2])):
            continue
        if await _ping(node, cand):
            updateNode(node.client, node.config, cand[0], int(cand[1]),
                    PeerKey.from_wire(cand[3]), nid)
            return True
    return False


async def check_holders(node, now=None):
    """Pings every node holding our shares and updates its down state.
    Returns the set of node IDs considered permanently gone."""
    index = FileStore.state(node).index
    now = time.time() if now is None else now
    holders = [nid for nid in index.holders() if nid != node.config.nodeID]
    sem = asyncio.Semaphore(PING_CONCURRENCY)

    async def _check(nid):
        async with sem:
            entry = FileStore.local_node_entry(node.config, nid)
            up = entry is not None and await _ping(node, entry)
            if not up and index.would_be_gone(nid, now):
                up = await _find_moved(node, nid, entry)
            return nid, up

    results = await asyncio.gather(*(_check(nid) for nid in holders))
    if results and not any(up for _nid, up in results):
        logger.warning("none of %d storage nodes is reachable; assuming the "
                "problem is local", len(results))
        # nobody to repair from or to, whatever the cause
        return set()
    before = index.gone(now)
    for nid, up in results:
        index.note_holder(nid, up, now)
    gone = index.gone(now)
    for nid in gone - before:
        logger.warning("storage node %s unreachable past the grace period; "
                "repairing its shares", nid[:16])
    return gone


async def repair_gone(node, gone, budget_s=None, now=None):
    """Repairs segments with shares on `gone` nodes, those with the most
    lost shares first, starting no new repairs after budget_s.  Returns
    {"repaired": shares re-placed, "remaining": segments not reached}."""
    st = FileStore.state(node)
    now = time.time() if now is None else now
    retry = node.__dict__.setdefault("_repair_retry_at", {})
    for si in [s for s, at in retry.items() if at <= now]:
        del retry[si]
    sis = await asyncio.to_thread(st.index.held_by, gone)
    todo = iter([si for si in sis if si not in retry])
    deadline = None if budget_s is None else time.monotonic() + budget_s
    stats = {"repaired": 0, "remaining": 0}

    async def _worker():
        while deadline is None or time.monotonic() < deadline:
            si = next(todo, None)
            if si is None:
                return
            try:
                _lost, repaired = await FileStore.repair_segment(node, st.index.get(si))
                stats["repaired"] += repaired
            except Exception:
                logger.exception("repair of %s failed", si[:12])
            if st.index.has_holder(si, gone):
                retry[si] = now + RETRY_S

    await asyncio.gather(*(_worker() for _ in range(REPAIR_CONCURRENCY)))
    stats["remaining"] = sum(1 for _ in todo)
    return stats


async def holder_loop(node):
    await asyncio.sleep(min(60.0, CHECK_INTERVAL_S) * (0.5 + random.random()))
    unpublished = False
    while True:
        remaining = 0
        try:
            gone = await check_holders(node)
            if gone:
                stats = await repair_gone(node, gone, budget_s=CHECK_INTERVAL_S)
                remaining = stats["remaining"]
                unpublished = unpublished or stats["repaired"] > 0
                if stats["repaired"]:
                    logger.info("repair after node loss: %s", stats)
            if unpublished and not remaining:
                # the published records still name the old holders
                node.republish_soon()
                unpublished = False
        except Exception:
            logger.exception("holder check failed")
            remaining = 0
        if not remaining:
            await asyncio.sleep(CHECK_INTERVAL_S * (0.5 + random.random()))
