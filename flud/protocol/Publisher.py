"""
Publisher.py -- batched, off-critical-path DHT publishing.

Previously every file store ended with a synchronous k_store of the file's
metadata: an iterative lookup (O(log N) sequential round trips) followed by
k individual PUTs -- per file.  For a bulk backup of 10k small files that's
10k lookups and 120k RPCs, all on the critical path.

Now file records (and manifest tree nodes) are enqueued here and published
in batches, Provide-Sweep style: for each batch the k closest nodes of
every key are computed (from the node's membership view -- see
Membership.closest_known -- falling back to iterative lookups when the view
is too small), items are grouped by target node, and each target receives
ONE store_value_many RPC carrying all of its items.  A key is published
once `write_quorum` of its targets acknowledge it; failed keys are retried.

PUTM (UpdateManifest) calls flush() before publishing the manifest root, so
"manifest published" still means "everything it references is published";
the root pointer itself is written synchronously with a quorum.

Also here: signed, sequence-numbered root pointers.  A node's manifest
pointer lives under its own node ID; replicas only accept a new pointer if
it is signed by the key matching that ID and has a higher sequence number
than the one they hold, so pointers can't be forged, rolled back, or
clobbered by an unsigned write.
"""

import asyncio
import hashlib
import logging
import os
import time

import msgpack

import flud.FludkRouting as FludkRouting
from flud.fencode import fencode, fdecode
from flud.identity import PeerKey

logger = logging.getLogger("flud.publisher")

LINGER_S = float(os.environ.get("FLUD_PUBLISH_LINGER_MS", 100)) / 1000.0
BATCH_MAX = 512
ITEMS_PER_RPC = 256
MAX_ATTEMPTS = 4
RPC_TIMEOUT_S = 30.0


METADATA_REPLICA_TARGET = int(os.environ.get("FLUD_METADATA_REPLICA_TARGET", 12))


def _write_quorum(n):
    from flud.protocol.ClientDHTPrimitives import _normalize_write_quorum
    minimum = int(os.environ.get("FLUD_MIN_METADATA_REPLICAS",
                                 1 if os.environ.get("FLUD_TEST_MODE") == "1" else 2))
    return max(minimum, _normalize_write_quorum(METADATA_REPLICA_TARGET, n))


async def _targets_for(node, key):
    from flud.protocol.Membership import closest_known, onehop_enabled
    from flud.protocol.ClientDHTPrimitives import _k_find_node_impl
    k = FludkRouting.k
    from flud.protocol.ClientDHTPrimitives import _onehop_view
    if _onehop_view(node):
        return closest_known(node, key, k)
    result = await _k_find_node_impl(node, key)
    return result['k']


class Publisher:
    def __init__(self, node):
        self.node = node
        self._pending = {}       # key -> (val, attempts)
        self._inflight = set()
        self._wake = None
        self._idle = None
        self._task = None
        self.failed = {}         # key -> last error (after MAX_ATTEMPTS)
        self.published = 0
        # called with [(key, val)] confirmed at the metadata write quorum
        self.confirm_listeners = []

    def _ensure(self):
        # must run on the node's runtime loop (file ops and PUTM are always
        # dispatched there); the background publishing task lives there too
        if self._task is None or self._task.done():
            self._wake = asyncio.Event()
            self._idle = asyncio.Event()
            self._task = asyncio.get_running_loop().create_task(self._run())

    def enqueue(self, key, val):
        self._ensure()
        self._pending[key] = (val, 0)
        self.failed.pop(key, None)
        self._idle.clear()
        self._wake.set()

    def pending_count(self):
        return len(self._pending) + len(self._inflight)

    async def flush(self, keys=None):
        """Waits until everything enqueued so far is published (or has
        permanently failed).  Returns {key: error} for failures."""
        if self._task is None:
            return {}
        self._wake.set()
        while True:
            pending = self._pending.keys() | self._inflight
            if not pending or (keys is not None and pending.isdisjoint(keys)):
                break
            self._idle.clear()
            self._wake.set()
            await self._idle.wait()
        return {key: error for key, error in self.failed.items()
                if keys is None or key in keys}

    async def _run(self):
        while True:
            await self._wake.wait()
            self._wake.clear()
            if not self._pending:
                self._idle.set()
                continue
            # linger briefly so concurrent stores share a batch
            if len(self._pending) < BATCH_MAX:
                await asyncio.sleep(LINGER_S)
            batch = {}
            for key in list(self._pending)[:BATCH_MAX]:
                batch[key] = self._pending.pop(key)
            self._inflight.update(batch)
            try:
                await self._publish(batch)
            except Exception:
                logger.exception("publish batch failed")
                for key, (val, attempts) in batch.items():
                    self._retry(key, val, attempts, "batch error")
            finally:
                self._inflight.difference_update(batch)
                self._idle.set()
            if self._pending:
                self._wake.set()

    def _retry(self, key, val, attempts, error):
        if key in self._pending:
            return
        if attempts + 1 >= MAX_ATTEMPTS:
            self.failed[key] = error
            logger.warning("giving up publishing %s: %s", fencode(key)[:16], error)
        else:
            self._pending[key] = (val, attempts + 1)

    async def _publish(self, batch):
        node = self.node
        from flud.protocol.ClientDHTPrimitives import _node_dht_cache
        sem = asyncio.Semaphore(16)

        async def _resolve(key):
            async with sem:
                try:
                    return key, await _targets_for(node, key)
                except Exception as exc:
                    return key, exc

        resolved = await asyncio.gather(*(_resolve(k) for k in batch))
        by_node = {}
        targets_of = {}
        for key, targets in resolved:
            val, attempts = batch[key]
            if isinstance(targets, Exception) or not targets:
                self._retry(key, val, attempts, "no targets: %s" % targets)
                continue
            targets_of[key] = targets
            for t in targets:
                target = (t[0], int(t[1]), t[3])
                by_node.setdefault(target, []).append(key)
        acks = {key: set() for key in targets_of}

        async def _send(target, keys):
            from flud.protocol.FludCommUtil import updateNode
            from flud.protocol.rpc import MAX_FRAME

            addr = target[:2]
            batch_keys = []
            items = []
            size = 1024  # space for the RPC envelope
            groups = []
            for key in keys:
                try:
                    item = ["%x" % key, fencode(batch[key][0])]
                except ValueError:
                    continue
                length = len(msgpack.packb(item, use_bin_type=True))
                if length + 1024 > MAX_FRAME:
                    continue
                if size + length > MAX_FRAME or len(items) == ITEMS_PER_RPC:
                    groups.append((batch_keys, items))
                    batch_keys, items, size = [], [], 1024
                batch_keys.append(key)
                items.append(item)
                size += length
            if items:
                groups.append((batch_keys, items))
            for chunk, items in groups:
                try:
                    conn = await node.peers.get(*addr, expected_key=target[2])
                    result = await conn.call("store_value_many", {"items": items},
                            timeout=RPC_TIMEOUT_S)
                except Exception as exc:
                    logger.info("store_value_many to %s:%s failed: %s",
                            addr[0], addr[1], exc)
                    book = getattr(node, "address_book", None)
                    if book is not None:
                        book.failed_addr(*addr)
                    return
                updateNode(node.client, node.config, addr[0], addr[1], conn.peer_key)
                for key, ok in zip(chunk, result.get("ok", [])):
                    if ok:
                        acks[key].add(conn.peer_key.id())

        await asyncio.gather(*(_send(addr, keys) for addr, keys in by_node.items()))
        cache = _node_dht_cache(node)
        confirmed = []
        for key, targets in targets_of.items():
            val, attempts = batch[key]
            if len(acks[key]) >= _write_quorum(len(targets)):
                self.published += 1
                self.failed.pop(key, None)
                cache.set(key, fencode(val))
                confirmed.append((key, val))
            else:
                self._retry(key, val, attempts,
                        "quorum not reached (%d/%d)" % (len(acks[key]), len(targets)))
        for listener in self.confirm_listeners:
            try:
                await listener(confirmed)
            except Exception:
                logger.exception("publication listener failed")


def publisher(node):
    pub = getattr(node, "publisher", None)
    if pub is None:
        pub = Publisher(node)
        node.publisher = pub
    return pub


# --------------------------------------------------------------------------
# signed root pointers
# --------------------------------------------------------------------------

ROOT_FMT = 3


def _root_message(key_int, seq, root_blob):
    return b"|".join([b"flud-root-v1", ("%064x" % key_int).encode(),
            str(int(seq)).encode(), hashlib.sha256(root_blob).digest()])


def make_root_pointer(identity, seq, root_blob):
    key_int = int(identity.node_id, 16)
    return {"fmt": ROOT_FMT, "seq": int(seq), "root": root_blob,
            "pub": identity.pub.hex(),
            "sig": identity.sign(_root_message(key_int, seq, root_blob))}


def is_root_pointer(value):
    return isinstance(value, dict) and value.get("fmt") == ROOT_FMT and "sig" in value


def verify_root_pointer(key_int, value):
    try:
        if type(value["seq"]) is not int or value["seq"] < 1:
            return False
        key = PeerKey.from_wire(value["pub"])
        return key.int_id() == key_int and key.verify(
                value["sig"], _root_message(key_int, value["seq"], value["root"]))
    except (KeyError, TypeError, ValueError):
        return False


def check_value_update(key_int, new_value, old_encoded):
    """Server-side admission rule for DHT writes.  Returns None if the
    write is acceptable, else a reason string."""
    old = None
    if old_encoded:
        try:
            old = fdecode(old_encoded)
        except Exception:
            old = None
    if is_root_pointer(new_value):
        if not verify_root_pointer(key_int, new_value):
            return "bad root pointer signature"
        if is_root_pointer(old) and int(new_value["seq"]) < int(old["seq"]):
            return "stale root pointer (seq %s < %s)" % (new_value["seq"], old["seq"])
        if is_root_pointer(old) and new_value["seq"] == old["seq"] and new_value != old:
            return "conflicting root pointer at the same sequence"
        return None
    if is_root_pointer(old):
        return "refusing unsigned overwrite of a root pointer"
    return None


def _write_root_state(metadir, name, text):
    path = os.path.join(metadir, name)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(metadir, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_root_pointer(metadir, pointer):
    """Keep the last published root pointer available after a restart."""
    _write_root_state(metadir, "root.pointer", fencode(pointer))


def load_root_pointer(metadir, key_int):
    """The saved root pointer, or None if there isn't a valid one for this
    node ID."""
    try:
        with open(os.path.join(metadir, "root.pointer")) as f:
            pointer = fdecode(f.read())
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.warning("ignoring unreadable root pointer: %s", exc)
        return None
    if not is_root_pointer(pointer) or not verify_root_pointer(key_int, pointer):
        logger.warning("ignoring invalid saved root pointer")
        return None
    return pointer


def next_seq(metadir, floor=0):
    """Monotonic sequence numbers for this node's root pointer."""
    path = os.path.join(metadir, "root.seq")
    last = 0
    try:
        with open(path) as f:
            last = int(f.read().strip() or 0)
    except (OSError, ValueError):
        pass
    seq = max(max(last, floor) + 1, int(time.time() * 1000))
    _write_root_state(metadir, "root.seq", str(seq))
    return seq
