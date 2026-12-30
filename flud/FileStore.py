"""
FileStore.py -- flud's file storage pipeline (format v3).

Replaces the original StoreFile/RetrieveFile pipeline, which for every file
regardless of size: hashed the whole file, AES-encrypted it 16 bytes per
Python call on the event loop into a temp file, erasure-coded it (20+20)
into 40 share files plus 40 metadata share files, re-hashed every share,
uploaded 40 shares to 40 nodes, and (on retrieve) ran a full DHT lookup
per share and wrote four temp copies of the file.

Size classes (all thresholds configurable via env, see below):

  inline   <= INLINE_MAX (4 KiB): the data lives inside the file's sealed
           record; no shares at all.
  pack     <= PACK_MAX (1 MiB): the file is appended to a per-node pack;
           a pack is sealed (at PACK_TARGET bytes, or PACK_LINGER after its
           first entry) and stored as one erasure-coded segment.  Many
           small files cost one set of shares.
  segments larger files: content-defined segments (FastCDC, averaging
           about SEGMENT_SIZE, between SEGMENT_SIZE/4 and 2 x SEGMENT_SIZE),
           each encrypted and erasure-coded (k=15, n=30 by default, 2x)
           and stored independently, through a bounded pipeline so CPU
           work (in worker threads) overlaps network transfer.

Segments use convergent encryption (see codec.py), so unchanged segments
of a re-stored or modified file are found in the local segment index and
not re-encoded or re-uploaded.  Because segment boundaries follow the
content rather than fixed offsets, that includes the segments after an
insertion or deletion, not just after an in-place change.

Every file gets one *record*: its kind, size, SHA-256, filesystem
metadata, segment keys and share locations, sealed (AES-256-GCM) with a
per-node vault key derived from the node's identity key.  The record is
published to the DHT under sK = H(vault || path || content hash) -- an
opaque key that reveals nothing about the path or content -- cached
locally, and referenced from the manifest (path -> (sK, mtime)).

Retrieval reads the record from the local cache (falling back to the
DHT), then fetches each segment's shares in parallel from k+HEDGE nodes,
verifies every share's content hash, decodes as soon as k valid shares
arrive (cancelling stragglers), authenticates the decrypted segment, and
writes it straight into place.
"""

import asyncio
import contextlib
import hashlib
import itertools
import logging
import os
import random
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from collections import OrderedDict

import msgpack
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from flud import codec
import flud.FludkRouting as FludkRouting
from flud.fencode import fencode, fdecode
from flud.FludConfig import TrustDeltas
from flud.identity import PeerKey
from flud.protocol import FileOpMetrics
from flud.protocol.FileOpMetrics import stage as _stage
from flud.protocol.Publisher import (is_root_pointer, make_root_pointer, next_seq,
        publisher, save_root_pointer, verify_root_pointer)

logger = logging.getLogger("flud.filestore")

FORMAT_VERSION = 3


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


INLINE_MAX = _env_int("FLUD_INLINE_MAX", 4096)
PACK_MAX = _env_int("FLUD_PACK_MAX", 1024 * 1024)
PACK_TARGET = _env_int("FLUD_PACK_TARGET", 4 * 1024 * 1024)
PACK_LINGER_S = _env_int("FLUD_PACK_LINGER_MS", 50) / 1000.0
SEGMENT_SIZE = _env_int("FLUD_SEGMENT_SIZE", codec.SEGMENT_SIZE)
# "cdc" (content-defined, FastCDC) or "fixed" (SEGMENT_SIZE pieces)
CHUNKING = os.environ.get("FLUD_CHUNKING", "cdc")
CODE_K = _env_int("FLUD_CODE_K", codec.DEFAULT_K)
CODE_N = _env_int("FLUD_CODE_N", codec.DEFAULT_N)
STORE_DEPTH = _env_int("FLUD_STORE_DEPTH", 4)        # segments in flight
RETRIEVE_DEPTH = _env_int("FLUD_RETRIEVE_DEPTH", 4)
HEDGE = _env_int("FLUD_RETRIEVE_HEDGE", 2)            # extra shares requested
# a file record is one DHT value (fencode caps those at 64 KiB encoded), and
# each segment descriptor carries its n share locations (~3.6 KB at n=30),
# so segment lists bigger than this are stored by reference (see
# store_seg_list)
SEG_LIST_INLINE_MAX = _env_int("FLUD_SEG_LIST_INLINE_MAX", 16 * 1024)
SHARE_ATTEMPTS = 3
# a storage node unreachable this long, over at least NODE_MIN_MISSES checks,
# is treated as permanently gone (see HolderMonitor.py)
NODE_GRACE_S = _env_int("FLUD_NODE_GRACE_S", 24 * 3600)
NODE_MIN_MISSES = 3
PACK_CACHE_BYTES = 64 * 1024 * 1024
DIR_RETRIEVE_CONCURRENCY = _env_int("FLUD_DIR_RETRIEVE_CONCURRENCY", 16)


# --------------------------------------------------------------------------
# per-node state
# --------------------------------------------------------------------------

def _vault_key(config):
    """Per-node key sealing file records, derived from the node's identity
    key (which must be backed up to recover a node anyway)."""
    return hashlib.sha256(b"flud-vault-v1|" + config.identity.secret_seed()).digest()


def _publish_fresh_s():
    """How recently a value must have reached the metadata quorum for PUTM
    to count on it without publishing it again: by default the republish
    interval, so a snapshot never leans on a confirmation older than what
    the background republish cycle itself guarantees."""
    return _env_int("FLUD_PUBLISH_FRESH_S",
                    _env_int("FLUD_DHT_REPUBLISH_INTERVAL_S", 6 * 3600))


def _value_digest(value):
    return hashlib.sha256(fencode(value).encode("utf-8")).hexdigest()


class PublishLedger:
    """When each DHT value this node publishes last reached the metadata
    write quorum, and a digest of what was published.  Lets PUTM publish
    only what is new or no longer recently confirmed; the background
    republish cycle still publishes everything."""

    def __init__(self, metadir):
        self._db = sqlite3.connect(os.path.join(metadir, "segments.db"),
                check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS publish_ledger ("
                "key TEXT PRIMARY KEY, digest TEXT NOT NULL, at REAL NOT NULL)")
        self._db.execute("DROP TABLE IF EXISTS published_nodes")
        self._lock = threading.Lock()

    def confirm(self, entries, now=None):
        """entries: [(key_int, digest)] that just reached quorum."""
        now = time.time() if now is None else now
        with self._lock, self._db:
            # IMMEDIATE: take the write lock up front (waiting on the busy
            # timeout), not on upgrade, which fails at once if another
            # connection to segments.db committed in between
            self._db.execute("BEGIN IMMEDIATE")
            self._db.executemany("INSERT INTO publish_ledger VALUES (?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET digest=excluded.digest, "
                    "at=excluded.at", [("%x" % k, d, now) for k, d in entries])

    def fresh(self, keys, within, now=None):
        """{key_int: digest} of those keys confirmed within the last
        `within` seconds."""
        now = time.time() if now is None else now
        keys = ["%x" % k for k in keys]
        found = {}
        with self._lock:
            for i in range(0, len(keys), 500):
                part = keys[i:i + 500]
                for key, digest in self._db.execute(
                        "SELECT key, digest FROM publish_ledger WHERE at >= ? AND "
                        "key IN (%s)" % ",".join("?" * len(part)),
                        [now - within] + part):
                    found[int(key, 16)] = digest
        return found

    def forget(self, keys):
        """Drops keys found missing, so the next PUTM publishes them."""
        with self._lock, self._db:
            # IMMEDIATE: take the write lock up front (waiting on the busy
            # timeout), not on upgrade, which fails at once if another
            # connection to segments.db committed in between
            self._db.execute("BEGIN IMMEDIATE")
            self._db.executemany("DELETE FROM publish_ledger WHERE key=?",
                    [("%x" % k,) for k in keys])

    def close(self):
        with self._lock:
            self._db.close()


AUDIT_TOKENS = _env_int("FLUD_AUDIT_TOKENS", 8)


class AuditTokens:
    """Single-use possession challenges for shares this node stored.

    The owner doesn't keep share bytes, so it can't make up a fresh
    challenge on the spot.  Whenever it does hold a share's bytes (just
    downloaded by an audit, or regenerated by repair) it precomputes a few
    tokens: a random secret nonce and SHA-256(nonce + whole share).  An
    audit spends one by asking the holder for that hash (verify_block with
    the nonce), which proves the holder has every byte of the share now,
    as a download would, for about 64 bytes on the wire.  A token is
    deleted when used, so a nonce is never revealed twice."""

    def __init__(self, metadir):
        self._db = sqlite3.connect(os.path.join(metadir, "segments.db"),
                check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS audit_tokens ("
                "share TEXT NOT NULL, nonce BLOB NOT NULL, digest BLOB NOT NULL, "
                "length INTEGER NOT NULL, PRIMARY KEY (share, nonce)) WITHOUT ROWID")
        self._lock = threading.Lock()

    def add(self, share_key, data, count=None):
        """Precomputes tokens for one share (CPU: one full hash per token;
        run off the event loop)."""
        count = AUDIT_TOKENS if count is None else count
        rows = []
        for _ in range(count):
            nonce = os.urandom(16)
            rows.append((share_key, nonce, hashlib.sha256(nonce + data).digest(),
                         len(data)))
        with self._lock, self._db:
            # IMMEDIATE: take the write lock up front (waiting on the busy
            # timeout), not on upgrade, which fails at once if another
            # connection to segments.db committed in between
            self._db.execute("BEGIN IMMEDIATE")
            self._db.executemany("INSERT OR IGNORE INTO audit_tokens VALUES (?,?,?,?)",
                    rows)

    def take(self, share_key):
        """Removes and returns one token (nonce, digest, length), or None."""
        with self._lock, self._db:
            # IMMEDIATE: take the write lock up front (waiting on the busy
            # timeout), not on upgrade, which fails at once if another
            # connection to segments.db committed in between
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("SELECT nonce, digest, length FROM audit_tokens "
                    "WHERE share=? LIMIT 1", (share_key,)).fetchone()
            if row is not None:
                self._db.execute("DELETE FROM audit_tokens WHERE share=? AND nonce=?",
                        (share_key, row[0]))
        return row

    def count(self, share_key):
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM audit_tokens WHERE share=?",
                    (share_key,)).fetchone()[0]

    def close(self):
        with self._lock:
            self._db.close()


class SnapshotIncomplete(RuntimeError, LookupError):
    """A manifest snapshot can't be committed: some of what it references
    could not be loaded or published."""


class RecoveryQueue:
    """File records still to be re-indexed after a disaster recovery (see
    index_record and HolderMonitor.py).  Persistent, so an interrupted
    rebuild resumes."""

    _CHECK = ""     # pseudo-key: recovered segments need a health check

    def __init__(self, metadir):
        self._db = sqlite3.connect(os.path.join(metadir, "segments.db"),
                check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS recovery ("
                "key TEXT PRIMARY KEY, retry_at REAL NOT NULL DEFAULT 0)")
        self._lock = threading.Lock()

    def add(self, keys):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.executemany("INSERT OR REPLACE INTO recovery (key) VALUES (?)",
                    [(k,) for k in keys])
            self._db.execute("COMMIT")

    def due(self, now):
        """Keys of records to (re)try now."""
        with self._lock:
            return [r[0] for r in self._db.execute("SELECT key FROM recovery "
                    "WHERE key<>? AND retry_at<=?", (self._CHECK, now))]

    def retry(self, key, at):
        with self._lock:
            self._db.execute("UPDATE recovery SET retry_at=? WHERE key=?", (at, key))

    def done(self, key):
        with self._lock:
            self._db.execute("DELETE FROM recovery WHERE key=?", (key,))

    def want_check(self):
        self.add([self._CHECK])

    def check_wanted(self):
        with self._lock:
            return self._db.execute("SELECT 1 FROM recovery WHERE key=?",
                    (self._CHECK,)).fetchone() is not None

    def check_done(self):
        self.done(self._CHECK)


class SegmentIndex:
    """Local index of segments this node has stored: SI -> descriptor.
    Lets re-stored/modified files skip segments already on the network.

    Also maps each storage node to the segments it holds shares of, and
    tracks how long each has been unreachable (see HolderMonitor.py).  Both
    sides of that mapping are small integers (segments.rowid, holders.num):
    it has one row per share."""

    def __init__(self, metadir):
        self._db = sqlite3.connect(os.path.join(metadir, "segments.db"),
                check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS segments ("
                "si TEXT PRIMARY KEY, descriptor BLOB NOT NULL, stored_at INTEGER)")
        self._db.execute("CREATE TABLE IF NOT EXISTS holders ("
                "num INTEGER PRIMARY KEY, nid TEXT UNIQUE NOT NULL, "
                "down_since REAL, misses INTEGER NOT NULL DEFAULT 0)")
        self._db.execute("CREATE TABLE IF NOT EXISTS seg_holders ("
                "num INTEGER, seg INTEGER, PRIMARY KEY (num, seg)) WITHOUT ROWID")
        self._lock = threading.Lock()
        if self._db.execute("PRAGMA user_version").fetchone()[0] < 1:
            # index written before the holder tables existed
            with self._transaction():
                for seg, blob in self._db.execute(
                        "SELECT rowid, descriptor FROM segments").fetchall():
                    self._link(seg, msgpack.unpackb(blob, raw=False))
                self._db.execute("PRAGMA user_version = 1")

    @contextlib.contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _link(self, seg, desc):
        nids = [(nid,) for nid in {sh[2] for sh in desc["shares"]}]
        self._db.executemany("INSERT OR IGNORE INTO holders (nid) VALUES (?)", nids)
        self._db.executemany("INSERT OR IGNORE INTO seg_holders "
                "SELECT num, ? FROM holders WHERE nid=?", [(seg, n[0]) for n in nids])

    def _unlink(self, seg, desc):
        self._db.executemany("DELETE FROM seg_holders WHERE seg=? AND "
                "num=(SELECT num FROM holders WHERE nid=?)",
                [(seg, nid) for nid in {sh[2] for sh in desc["shares"]}])

    def holders(self):
        """IDs of every node holding shares; forgets nodes that no longer do."""
        with self._lock:
            self._db.execute("DELETE FROM holders WHERE NOT EXISTS ("
                    "SELECT 1 FROM seg_holders s WHERE s.num = holders.num)")
            return [r[0] for r in self._db.execute("SELECT nid FROM holders")]

    def note_holder(self, nid, up, now):
        """Records the outcome of one reachability check."""
        with self._lock:
            if up:
                self._db.execute("UPDATE holders SET down_since=NULL, misses=0 "
                        "WHERE nid=? AND misses>0", (nid,))
            else:
                self._db.execute("UPDATE holders SET misses=misses+1, "
                        "down_since=COALESCE(down_since, ?) WHERE nid=?", (now, nid))

    def would_be_gone(self, nid, now):
        """Whether one more failed check makes nid count as gone."""
        with self._lock:
            return self._db.execute("SELECT 1 FROM holders WHERE nid=? AND "
                    "misses>=? AND down_since<=?", (nid, NODE_MIN_MISSES - 1,
                    now - NODE_GRACE_S)).fetchone() is not None

    def gone(self, now=None):
        """IDs of holders unreachable for longer than the grace period."""
        now = time.time() if now is None else now
        with self._lock:
            return {r[0] for r in self._db.execute("SELECT nid FROM holders "
                    "WHERE misses>=? AND down_since<=?",
                    (NODE_MIN_MISSES, now - NODE_GRACE_S))}

    def down(self):
        """IDs of holders that failed their latest reachability check."""
        with self._lock:
            return {r[0] for r in self._db.execute(
                    "SELECT nid FROM holders WHERE misses>0")}

    def endangered(self, nids):
        """Segments that, without the shares on these nodes, are below the
        level at which repair doesn't wait for the grace period."""
        found = []
        for si in self.held_by(nids):
            desc = self.get(si)
            left = {sh[0] for sh in desc["shares"] if sh[2] not in nids}
            if len(left) < repair_floor(desc["k"], desc["n"]):
                found.append(si)
        return found

    def held_by(self, nids):
        """Storage indexes of segments with shares on any of these nodes,
        those on the most of them first."""
        marks = ",".join("?" * len(nids))
        with self._lock:
            return [r[0] for r in self._db.execute(
                    "SELECT g.si FROM holders h JOIN seg_holders s ON s.num=h.num "
                    "JOIN segments g ON g.rowid=s.seg WHERE h.nid IN (%s) "
                    "GROUP BY s.seg ORDER BY COUNT(*) DESC" % marks, list(nids))]

    def has_holder(self, si, nids):
        desc = self.get(si)
        return desc is not None and any(sh[2] in nids for sh in desc["shares"])

    def get(self, si):
        with self._lock:
            row = self._db.execute("SELECT descriptor FROM segments WHERE si=?",
                    (si,)).fetchone()
        return msgpack.unpackb(row[0], raw=False) if row else None

    def sample(self, count):
        with self._lock:
            rows = self._db.execute(
                    "SELECT descriptor FROM segments ORDER BY RANDOM() LIMIT ?",
                    (int(count),)).fetchall()
        return [msgpack.unpackb(r[0], raw=False) for r in rows]

    def put(self, desc, replace=True):
        """Returns whether the index changed; with replace=False an existing
        entry is kept (it may be newer than desc)."""
        blob = msgpack.packb({k: v for k, v in desc.items() if k != "key"},
                use_bin_type=True)
        with self._transaction():
            old = self._db.execute("SELECT rowid, descriptor FROM segments "
                    "WHERE si=?", (desc["si"],)).fetchone()
            if old is not None:
                if not replace:
                    return False
                self._unlink(old[0], msgpack.unpackb(old[1], raw=False))
            # an upsert, not REPLACE: the rowid must stay the same
            self._db.execute("INSERT INTO segments VALUES (?,?,?) ON CONFLICT(si) "
                    "DO UPDATE SET descriptor=excluded.descriptor, "
                    "stored_at=excluded.stored_at",
                    (desc["si"], blob, int(time.time())))
            seg = self._db.execute("SELECT rowid FROM segments WHERE si=?",
                    (desc["si"],)).fetchone()[0]
            self._link(seg, desc)
        return True

    def close(self):
        with self._lock:
            self._db.close()


class _LRUBytes:
    def __init__(self, capacity):
        self.capacity = capacity
        self.size = 0
        self._d = OrderedDict()

    def get(self, key):
        val = self._d.get(key)
        if val is not None:
            self._d.move_to_end(key)
        return val

    def put(self, key, val):
        if key in self._d:
            self.size -= len(self._d.pop(key))
        self._d[key] = val
        self.size += len(val)
        while self.size > self.capacity and self._d:
            _, old = self._d.popitem(last=False)
            self.size -= len(old)


class FileStoreState:
    def __init__(self, node):
        config = node.config
        self.node = node
        self.vault = AESGCM(_vault_key(config))
        self.vault_key = _vault_key(config)
        self.secret = codec.convergence_secret(config.groupIDr)
        self.index = SegmentIndex(config.metadir)
        self.publication_lock = asyncio.Lock()
        self.ledger = PublishLedger(config.metadir)
        self.audit = AuditTokens(config.metadir)

        async def _confirmed(entries):
            if entries:
                await asyncio.to_thread(self.ledger.confirm,
                        [(key, _value_digest(val)) for key, val in entries])
        publisher(node).confirm_listeners.append(_confirmed)
        self.recovery = RecoveryQueue(config.metadir)
        self.inflight_segments = {}   # si -> Future(descriptor)
        self.repairing = set()        # si being repaired
        self.pack_cache = _LRUBytes(PACK_CACHE_BYTES)
        self.pack_fetches = {}        # si -> Future(plaintext)
        self.packer = Packer(node, self)

    def seal(self, record):
        nonce = os.urandom(12)
        return nonce + self.vault.encrypt(nonce, msgpack.packb(record, use_bin_type=True),
                b"flud-record-v3")

    def unseal(self, blob):
        return msgpack.unpackb(self.vault.decrypt(blob[:12], blob[12:], b"flud-record-v3"),
                raw=False)


def state(node):
    st = getattr(node, "filestore", None)
    if st is None:
        st = FileStoreState(node)
        node.filestore = st
    return st


# --------------------------------------------------------------------------
# node selection / addressing
# --------------------------------------------------------------------------

def local_node_entry(config, nID):
    """(host, port, id, pubhex) for nID from local state, or None."""
    if isinstance(nID, str):
        nID = int(nID, 16)
    try:
        entry = config.routing.getNode(nID)
    except Exception:
        entry = None
    if entry is not None and int(entry[2]) == nID:
        return tuple(entry)
    rec = config.nodes.get("%064x" % nID)
    if rec:
        return (rec['host'], int(rec['port']), nID, rec['Ku'])
    return None


async def resolve_node(node, nID):
    entry = local_node_entry(node.config, nID)
    if entry is not None:
        return entry
    FileOpMetrics.incr("node_lookups")
    kdata = await node.client.k_find_node(int(nID, 16) if isinstance(nID, str) else nID)
    want = int(nID, 16) if isinstance(nID, str) else nID
    for cand in kdata.get('k', []):
        if int(cand[2]) == want:
            return tuple(cand)
    raise LookupError("couldn't locate node %s" % ("%064x" % want)[:16])


def candidate_nodes(config, n):
    # never place shares on this node itself when there are others: a
    # backup must survive losing this machine, so a local share would
    # silently cost one unit of loss tolerance
    me = int(config.nodeID, 16)
    nodes = [nd for nd in config.getPreferredNodes(n + 9) if nd is not None]
    others = [nd for nd in nodes if int(nd[2]) != me]
    nodes = (others or nodes)[:n + 8]
    random.shuffle(nodes)
    # keep reputation preference but spread load: preferred list is already
    # reputation-ordered; a shuffle within it avoids always hammering the
    # same top-n nodes for every segment
    return nodes


def _rep(config, node_id, delta):
    try:
        config.modifyReputation(int(node_id) if not isinstance(node_id, str)
                else int(node_id, 16), delta)
    except Exception:
        pass


# --------------------------------------------------------------------------
# segment upload / download
# --------------------------------------------------------------------------

async def _put_share(node, entry, key, data):
    from flud.protocol.ClientPrimitives import send_put_bytes
    await send_put_bytes(node, entry[0], entry[1], key, data,
            PeerKey.from_wire(entry[3]))


async def _get_share(node, entry, key):
    from flud.protocol.ClientPrimitives import send_get_bytes
    return await send_get_bytes(node, entry[0], entry[1], key,
            PeerKey.from_wire(entry[3]))


async def store_segment(node, st, plaintext):
    """Encodes and stores one segment; returns its descriptor (including
    the segment key).  Reuses an already-stored or in-flight identical
    segment instead of storing it again."""
    with _stage("hash"):
        seg_key = await asyncio.to_thread(codec.segment_key, st.secret, plaintext)
    si = codec.storage_index(seg_key)
    known = st.index.get(si)
    if known is not None:
        known = await _verified_placement(node, st, known, plaintext)
    if known is not None:
        FileOpMetrics.incr("segments_deduped")
        known["key"] = seg_key
        return known
    inflight = st.inflight_segments.get(si)
    if inflight is not None:
        FileOpMetrics.incr("segments_deduped")
        desc = dict(await asyncio.shield(inflight))
        desc["key"] = seg_key
        return desc
    fut = asyncio.get_running_loop().create_future()
    st.inflight_segments[si] = fut
    try:
        desc = await _store_segment_new(node, st, plaintext, seg_key, si)
    except BaseException as exc:
        if not fut.done():
            fut.set_exception(exc)
            fut.exception()
        raise
    finally:
        st.inflight_segments.pop(si, None)
    if not fut.done():
        fut.set_result(desc)
    st.index.put(desc)
    desc = dict(desc)
    desc["key"] = seg_key
    return desc


def _minimum_holders():
    return max(1, _env_int("FLUD_MIN_INDEPENDENT_HOLDERS",
                          1 if os.environ.get("FLUD_TEST_MODE") == "1" else 2))


async def _verified_placement(node, st, desc, plaintext):
    """An already-stored segment, checked before a new file reuses it.

    Encoding is deterministic, so the segment is re-encoded from the
    plaintext at hand, and every holder is challenged for SHA-256(fresh
    nonce + its whole share) -- which it can't produce without holding
    every byte of the share -- at a fraction of the bandwidth of fetching
    it (the holder still reads the share from its disk).
    Shares that fail (missing, corrupt, or holder unreachable) are
    replaced from the regenerated copies.  Returns the descriptor to use,
    or None if the segment must be stored afresh."""
    from flud.protocol.ClientPrimitives import send_verify
    holders = {share[2] for share in desc["shares"]}
    k, n = desc["k"], desc["n"]
    if (len(desc["shares"]) != n or len(holders) < _minimum_holders()
            or desc["si"] in st.repairing):
        return None
    with _stage("encode"):
        _key, _si, shares, keys = await asyncio.to_thread(
                codec.encode_segment, st.secret, plaintext, k, n)
    if any(keys[sh[0]] != sh[1] for sh in desc["shares"]):
        return None

    async def _challenge(share):
        shnum, key, nid = share
        data = shares[shnum]
        nonce = os.urandom(16)
        expected = hashlib.sha256(nonce + data).hexdigest()
        try:
            entry = await resolve_node(node, nid)
            digest = await send_verify(PeerKey.from_wire(entry[3]), node,
                    entry[0], entry[1], key, 0, len(data), nonce=nonce)
            return share, digest == expected
        except Exception:
            return share, False

    with _stage("dedup_verify"):
        results = await asyncio.gather(*map(_challenge, desc["shares"]))
    FileOpMetrics.incr("shares_challenged", len(results))
    good = [sh for sh, ok in results if ok]
    bad = [sh for sh, ok in results if not ok]
    if not bad:
        return desc
    FileOpMetrics.incr("dedup_shares_replaced", len(bad))
    st.repairing.add(desc["si"])
    try:
        placed = await _place_shares(node, desc, good, {sh[2] for sh in bad},
                [(sh[0], shares[sh[0]]) for sh in bad])
        if len(placed) < len(bad):
            return None
        new_desc = dict(desc, shares=sorted(good + placed))
        st.index.put(new_desc)
    finally:
        st.repairing.discard(desc["si"])
    logger.info("segment %s: replaced %d unverifiable shares before reuse",
            desc["si"][:12], len(bad))
    return new_desc


async def _store_segment_new(node, st, plaintext, seg_key, si):
    config = node.config
    nodes = candidate_nodes(config, CODE_N)
    floor = _minimum_holders()
    if len({entry[2] for entry in nodes}) < floor:
        raise RuntimeError("segment placement has fewer than %d independent holders" % floor)
    k, n = codec.code_params(len(nodes), CODE_K, CODE_N)
    with _stage("encode"):
        _key, _si, shares, keys = await asyncio.to_thread(
                codec.encode_segment, st.secret, plaintext, k, n)
    FileOpMetrics.incr("shares", n)
    # one share per node (round-robin if the network is smaller than n);
    # failed puts fail over to spare nodes
    assigned = [nodes[i % len(nodes)] for i in range(n)]
    spares = nodes[n:]
    placed = [None] * n

    async def _place(i):
        entry = assigned[i]
        for attempt in range(SHARE_ATTEMPTS):
            try:
                await _put_share(node, entry, keys[i], shares[i])
                _rep(config, entry[2], TrustDeltas.PUT_SUCCEED)
                placed[i] = [keys[i], "%064x" % int(entry[2])]
                return
            except Exception as exc:
                _rep(config, entry[2], TrustDeltas.PUT_FAIL)
                logger.info("share %d of %s to %s:%s failed: %s", i, si[:12],
                        entry[0], entry[1], exc)
                if spares:
                    entry = spares.pop(0)
                elif attempt + 1 < SHARE_ATTEMPTS:
                    await asyncio.sleep(0.2 * (attempt + 1))

    with _stage("upload"):
        await asyncio.gather(*(_place(i) for i in range(n)))
    stored = [p for p in placed if p is not None]
    holders = {p[1] for p in stored}
    if len(stored) < n or len(holders) < floor:
        raise RuntimeError("segment %s: %d/%d shares stored on %d holders; need %d holders"
                % (si[:12], len(stored), n, len(holders), floor))
    return {"si": si, "len": len(plaintext), "k": k, "n": n,
            "shares": [[i, p[0], p[1]] for i, p in enumerate(placed) if p is not None]}


async def fetch_segment(node, desc):
    """Retrieves and decrypts one segment.  Requests k+HEDGE shares at
    once (more on failures), verifies each share's content hash, and
    decodes as soon as k valid shares are in hand."""
    config = node.config
    k = desc["k"]
    seg_key = desc["key"]
    candidates = list(desc["shares"])
    # shares re-placed by repair since this record was written are only in
    # the local index (until the record is refreshed and republished)
    st = state(node)
    indexed = st.index.get(desc["si"])
    if indexed is not None:
        have = {(c[0], c[1], c[2]) for c in candidates}
        candidates += [c for c in indexed["shares"] if (c[0], c[1], c[2]) not in have]
    # prefer reputable nodes, randomize among equals
    random.shuffle(candidates)
    candidates.sort(key=lambda s: -config.reputations.get(int(s[2], 16), 0))
    got = {}
    pending = {}

    async def _one(item):
        shnum, key, nid = item
        entry = await resolve_node(node, nid)
        data = await _get_share(node, entry, key)
        if not codec.verify_share(data, key):
            FileOpMetrics.incr("share_hash_mismatch")
            raise codec.CorruptShare("share %s failed content-hash check" % key)
        return shnum, data, nid

    def _launch():
        while candidates and len(pending) + len(got) < k + HEDGE:
            item = candidates.pop(0)
            task = asyncio.ensure_future(_one(item))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            pending[task] = item

    with _stage("fetch_shares"):
        _launch()
        try:
            while len(got) < k:
                if not pending:
                    raise RuntimeError("segment %s: only %d/%d shares retrievable"
                            % (desc["si"][:12], len(got), k))
                done, _ = await asyncio.wait(list(pending),
                        return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    item = pending.pop(task)
                    try:
                        shnum, data, nid = task.result()
                    except Exception as exc:
                        _rep(config, item[2], TrustDeltas.GET_FAIL)
                        logger.info("share %s from %s failed: %s", item[1],
                                item[2][:12], exc)
                        continue
                    _rep(config, nid, TrustDeltas.GET_SUCCEED)
                    got[shnum] = data
                _launch()
        finally:
            for task in pending:
                task.cancel()
    FileOpMetrics.incr("shares_fetched", len(got))
    with _stage("decode"):
        return await asyncio.to_thread(codec.decode_segment, seg_key, desc["si"],
                list(got.values())[:k])


# --------------------------------------------------------------------------
# packs
# --------------------------------------------------------------------------

class Packer:
    """Accumulates small files into packs.  add() returns once the pack
    holding the data has been stored, with (pack descriptor, offset)."""

    def __init__(self, node, st):
        self.node = node
        self.st = st
        self._buf = None
        self._waiters = None
        self._timer = None
        self._size = 0

    async def add(self, data):
        loop = asyncio.get_running_loop()
        if self._buf is None:
            self._buf, self._waiters, self._size = [], [], 0
            self._timer = loop.call_later(PACK_LINGER_S,
                    lambda: loop.create_task(self._seal()))
        offset = self._size
        self._buf.append(data)
        self._size += len(data)
        fut = loop.create_future()
        self._waiters.append(fut)
        if self._size >= PACK_TARGET:
            loop.create_task(self._seal())
        desc = await fut
        return desc, offset

    async def flush(self):
        if self._buf:
            await self._seal()

    async def _seal(self):
        if self._buf is None:
            return
        buf, waiters = self._buf, self._waiters
        self._buf = self._waiters = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        FileOpMetrics.incr("packs_sealed")
        try:
            plaintext = b"".join(buf)
            desc = await store_segment(self.node, self.st, plaintext)
            self.st.pack_cache.put(desc["si"], plaintext)
        except BaseException as exc:
            for w in waiters:
                if not w.done():
                    w.set_exception(exc)
            return
        for w in waiters:
            if not w.done():
                w.set_result(desc)


async def fetch_pack(node, st, desc):
    si = desc["si"]
    cached = st.pack_cache.get(si)
    if cached is not None:
        FileOpMetrics.incr("pack_cache_hits")
        return cached
    inflight = st.pack_fetches.get(si)
    if inflight is not None:
        return await asyncio.shield(inflight)
    fut = asyncio.get_running_loop().create_future()
    st.pack_fetches[si] = fut
    try:
        plaintext = await fetch_segment(node, desc)
        st.pack_cache.put(si, plaintext)
        fut.set_result(plaintext)
        return plaintext
    except BaseException as exc:
        fut.set_exception(exc)
        fut.exception()
        raise
    finally:
        st.pack_fetches.pop(si, None)


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------

def _filemetadata(fname):
    fstat = os.stat(fname)
    return {'path': fname, 'mode': fstat[stat.ST_MODE],
            'uid': fstat[stat.ST_UID], 'gid': fstat[stat.ST_GID],
            'atim': fstat[stat.ST_ATIME], 'mtim': fstat[stat.ST_MTIME],
            'ctim': fstat[stat.ST_CTIME]}


def _pathsplit(fname):
    par, chld = os.path.split(fname)
    if chld == "":
        res = [par]
        return res
    res = _pathsplit(par)
    res.append(fname)
    return res


def _read_chunks(path, size):
    with open(path, "rb") as f:
        while True:
            chunk = f.read(size)
            if not chunk:
                return
            yield chunk


def record_key(st, path, content_hash):
    """sK: opaque, per (owner, path, content)."""
    h = hashlib.sha256(b"flud-sk-v3|" + st.vault_key + b"|"
            + os.fsencode(path) + b"|" + bytes.fromhex(content_hash))
    return int(h.hexdigest(), 16)


async def store_file(node, filename):
    if not os.path.isfile(filename):
        raise ValueError("%s is not a file" % filename)
    st = state(node)
    config = node.config
    fmeta = _filemetadata(filename)
    size = os.path.getsize(filename)
    FileOpMetrics.incr("plaintext_bytes", size)
    record = {"v": FORMAT_VERSION, "meta": fmeta, "size": size}

    if size <= PACK_MAX:
        with _stage("read"):
            data = await asyncio.to_thread(_read_all, filename)
        content_hash = hashlib.sha256(data).hexdigest()
        if len(data) <= INLINE_MAX:
            FileOpMetrics.incr("inline_files")
            record.update(kind="inline", data=data)
        else:
            FileOpMetrics.incr("packed_files")
            with _stage("pack_wait"):
                desc, offset = await st.packer.add(data)
            record.update(kind="pack", pack=desc, off=offset, len=len(data))
    else:
        record["kind"] = "segments"
        content_hash, segs = await _store_segments(node, st, filename, size)
        record.update(await store_seg_list(node, st, segs))
    record["sha256"] = content_hash

    sK = record_key(st, filename, content_hash)
    value = {"v": FORMAT_VERSION, "r": st.seal(record)}
    # published in the background, batched with other records (see
    # protocol/Publisher.py); PUTM flushes before committing the manifest
    key = fencode(sK)
    with _stage("manifest_local"):
        await asyncio.to_thread(_write_file, os.path.join(config.metadir, key),
                fencode(value).encode("utf-8"))
        await config.updateManifest(filename, (sK, int(time.time())))
        for parent in _pathsplit(filename):
            if parent != filename and not await config.getFromManifest(parent):
                await config.updateManifest(parent, _filemetadata(parent))
    publisher(node).enqueue(sK, value)
    return (key, {"kind": record["kind"], "size": size, "publication": "staged"})


def _read_all(path):
    with open(path, "rb") as f:
        return f.read()


_warned_fixed = False


def _cdc_chunker():
    """A FastCDC chunker for the configured segment size, or None to cut
    fixed SEGMENT_SIZE segments: when FLUD_CHUNKING=fixed, when the size is
    outside what FastCDC supports, or when its compiled extension isn't
    available (the pure-Python fallback is far too slow for file data).
    Changing the chunking (or its sizes) only costs dedup against data
    stored before; every segment carries its own length."""
    global _warned_fixed
    if CHUNKING == "fixed":
        return None
    avg, low, high = SEGMENT_SIZE, SEGMENT_SIZE // 4, SEGMENT_SIZE * 2
    try:
        from pyfastcdc.cy import FastCDC
        if not (256 <= avg <= 4 * 1024 * 1024 and 64 <= low <= 1024 * 1024
                and 1024 <= high <= 16 * 1024 * 1024):
            raise ValueError("segment size %d outside FastCDC's range" % avg)
        return FastCDC(avg, min_size=low, max_size=high)
    except (ImportError, ValueError) as exc:
        if not _warned_fixed:
            logger.warning("content-defined chunking unavailable (%s); "
                    "using fixed-size segments", exc)
            _warned_fixed = True
        return None


def _segment_reader(f):
    """A blocking function returning the file's next segment (bytes), or
    b"" at the end."""
    chunker = _cdc_chunker()
    if chunker is None:
        return lambda: f.read(SEGMENT_SIZE)
    chunks = chunker.cut_stream(f)

    def _next():
        chunk = next(chunks, None)
        # a stream chunk's buffer is reused for the next one: copy it
        return b"" if chunk is None else bytes(chunk.data)
    return _next


async def _store_segments(node, st, filename, size):
    """Streams a large file through the segment pipeline: sequential reads
    and content-defined cuts (hashing the whole file on the way), up to
    STORE_DEPTH segments encoding/uploading concurrently."""
    file_hash = hashlib.sha256()
    results = []
    sem = asyncio.Semaphore(STORE_DEPTH)
    tasks = []
    f = open(filename, "rb")
    try:
        read_segment = _segment_reader(f)
        for i in itertools.count():
            await sem.acquire()
            with _stage("read"):
                chunk = await asyncio.to_thread(read_segment)
            if not chunk:
                sem.release()
                break
            results.append(None)
            file_hash.update(chunk)

            async def _one(i=i, chunk=chunk):
                try:
                    desc = await store_segment(node, st, chunk)
                    results[i] = desc
                finally:
                    sem.release()

            tasks.append(asyncio.ensure_future(_one()))
            # surface failures early instead of reading the rest of the file
            for t in tasks:
                if t.done() and t.exception() is not None:
                    raise t.exception()
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        raise
    finally:
        f.close()
    return file_hash.hexdigest(), [r for r in results if r is not None]


# --------------------------------------------------------------------------
# large segment lists
# --------------------------------------------------------------------------

def _seg_list_cache(node, si):
    return os.path.join(node.config.metadir, "seglists", si)


async def store_seg_list(node, st, segs):
    """Record fields for a file's segment list.  Small lists go in the
    record ({"segs": [...]}).  A list too big for one DHT value is itself
    serialized and stored as segments -- erasure coded and convergently
    encrypted like file data, so it is exactly as durable -- and the record
    holds only those descriptors ({"segs_ref": [...], "segs_depth": d});
    this repeats if even the reference list is too big, so record size is
    bounded for any file size.  A sealed local copy of each list chunk is
    kept in metadir so retrieves and republishes don't have to fetch it."""
    cur, depth = segs, 0
    while True:
        blob = msgpack.packb(cur, use_bin_type=True)
        if len(blob) <= SEG_LIST_INLINE_MAX:
            break
        chunks = [blob[i:i + SEGMENT_SIZE] for i in range(0, len(blob), SEGMENT_SIZE)]
        cur = list(await asyncio.gather(*(store_segment(node, st, c) for c in chunks)))
        os.makedirs(os.path.join(node.config.metadir, "seglists"), exist_ok=True)
        for desc, chunk in zip(cur, chunks):
            await asyncio.to_thread(_write_file, _seg_list_cache(node, desc["si"]),
                    st.seal(chunk))
        depth += 1
        FileOpMetrics.incr("seg_list_levels")
    if depth == 0:
        return {"segs": segs}
    return {"segs_ref": cur, "segs_depth": depth}


async def _fetch_seg_list_chunk(node, st, desc):
    try:
        with open(_seg_list_cache(node, desc["si"]), "rb") as f:
            return st.unseal(f.read())
    except Exception:
        pass
    chunk = await fetch_segment(node, desc)
    try:
        os.makedirs(os.path.join(node.config.metadir, "seglists"), exist_ok=True)
        await asyncio.to_thread(_write_file, _seg_list_cache(node, desc["si"]),
                st.seal(chunk))
    except OSError:
        pass
    return chunk


async def record_segments(node, st, record, refs=None):
    """The data segment descriptors of a "segments" record, resolving
    stored-by-reference lists.  Descriptors of the segments holding the
    lists themselves are appended to `refs`, if given."""
    if "segs" in record:
        return record["segs"]
    cur = record["segs_ref"]
    for _ in range(record["segs_depth"]):
        if refs is not None:
            refs.extend(cur)
        parts = await asyncio.gather(*(_fetch_seg_list_chunk(node, st, d) for d in cur))
        cur = msgpack.unpackb(b"".join(parts), raw=False)
    return cur


def _write_file(path, data):
    fd, tmp = tempfile.mkstemp(prefix=".flud-write-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# --------------------------------------------------------------------------
# retrieve
# --------------------------------------------------------------------------

async def _load_record_value(node, sK):
    """The sealed record stored under sK, and whether it was cached."""
    cache = os.path.join(node.config.metadir, fencode(sK))
    value = None
    if os.path.isfile(cache):
        try:
            with open(cache, "rb") as f:
                value = fdecode(f.read())
        except Exception:
            value = None
    cached = value is not None
    if not cached:
        with _stage("dht_lookup"):
            raw = await node.client.k_find_value(sK)
        if raw is None or isinstance(raw, dict) and "k" in raw:
            raise LookupError("couldn't recover metadata for %s" % fencode(sK))
        value = fdecode(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict) or value.get("v") != FORMAT_VERSION:
        raise ValueError("unsupported file record format for %s" % fencode(sK))
    return value, cached


def _open_record(st, key, value):
    record = st.unseal(value["r"])
    if record_key(st, record["meta"]["path"], record["sha256"]) != key:
        raise ValueError("file record does not match its key")
    return record


async def _load_record(node, st, sK):
    value, _cached = await _load_record_value(node, sK)
    return _open_record(st, sK, value)


async def index_record(node, st, sK):
    """Restores what this node knew about one stored file before a disaster
    recovery: the cached record (which is what gets republished) and the
    index entries of its segments (which is what gets monitored and
    repaired).  Returns how many segments were new to the index."""
    value, cached = await _load_record_value(node, sK)
    record = _open_record(st, sK, value)
    descs = []
    if record["kind"] == "pack":
        descs = [record["pack"]]
    elif record["kind"] == "segments":
        descs = list(await record_segments(node, st, record, refs=descs)) + descs
    if not cached:
        await asyncio.to_thread(_write_file,
                os.path.join(node.config.metadir, fencode(sK)),
                fencode(value).encode("utf-8"))
    return await asyncio.to_thread(
            lambda: sum(st.index.put(d, replace=False) for d in descs))


async def retrieve_file(node, key, mkey=None):
    st = state(node)
    sK = fdecode(key) if isinstance(key, str) else key
    record = await _load_record(node, st, sK)
    fmeta = record["meta"]
    path = fmeta["path"]
    if os.path.isfile(path):
        # already present and identical: nothing to fetch
        existing = await asyncio.to_thread(_hash_file, path)
        if existing == record["sha256"]:
            FileOpMetrics.incr("already_present")
            _restore_attrs(path, fmeta)
            return (path,)
    parent = os.path.dirname(path) or "."
    for d in _pathsplit(os.path.dirname(path)) if os.path.dirname(path) else []:
        if not os.path.exists(d):
            os.mkdir(d)
            dirmeta = await node.config.getFromManifest(d)
            if isinstance(dirmeta, dict) and "mode" in dirmeta:
                try:
                    os.chmod(d, dirmeta['mode'])
                except OSError:
                    pass
    fd, tmp = tempfile.mkstemp(prefix=".flud-rtrv-", dir=parent)
    try:
        with _stage("fetch_write"):
            await _write_contents(node, st, record, fd)
        os.close(fd)
        fd = None
        result = [path]
        if os.path.exists(path):
            # a different version is present: keep it, save ours beside it
            dest = path + ".recovered"
            if os.path.exists(dest):
                dest = "%s.recovered.%d" % (path, int(time.time()))
            os.replace(tmp, dest)
            _restore_attrs(dest, fmeta)
            result.insert(0, dest)
            return tuple(result)
        os.replace(tmp, path)
        _restore_attrs(path, fmeta)
        return tuple(result)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _hash_file(path):
    h = hashlib.sha256()
    for chunk in _read_chunks(path, 1 << 20):
        h.update(chunk)
    return h.hexdigest()


def _restore_attrs(path, fmeta):
    try:
        os.chown(path, fmeta['uid'], fmeta['gid'])
    except (PermissionError, OSError, AttributeError):
        pass
    try:
        os.chmod(path, stat.S_IMODE(fmeta['mode']))
        os.utime(path, (fmeta['atim'], fmeta['mtim']))
    except OSError:
        pass


async def _write_contents(node, st, record, fd):
    kind = record["kind"]
    if kind == "inline":
        await asyncio.to_thread(os.write, fd, record["data"])
    elif kind == "pack":
        plaintext = await fetch_pack(node, st, record["pack"])
        data = plaintext[record["off"]:record["off"] + record["len"]]
        await asyncio.to_thread(os.write, fd, data)
    elif kind == "segments":
        segs = await record_segments(node, st, record)
        sem = asyncio.Semaphore(RETRIEVE_DEPTH)
        offsets = []
        off = 0
        for desc in segs:
            offsets.append(off)
            off += desc["len"]

        async def _one(desc, offset):
            async with sem:
                plaintext = await fetch_segment(node, desc)
                await asyncio.to_thread(os.pwrite, fd, plaintext, offset)

        await asyncio.gather(*(_one(d, o) for d, o in zip(segs, offsets)))
    else:
        raise ValueError("unknown record kind %r" % kind)
    h = await asyncio.to_thread(_hash_fd, fd)
    if h != record["sha256"]:
        raise RuntimeError("retrieved content hash mismatch")


def _hash_fd(fd):
    h = hashlib.sha256()
    off = 0
    while True:
        chunk = os.pread(fd, 1 << 20, off)
        if not chunk:
            break
        h.update(chunk)
        off += len(chunk)
    return h.hexdigest()


async def retrieve_many(operations, concurrency=DIR_RETRIEVE_CONCURRENCY):
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _one(coro):
        async with sem:
            return await coro

    return await asyncio.gather(*(_one(c) for c in operations),
            return_exceptions=True)


# --------------------------------------------------------------------------
# manifest publish / recovery
# --------------------------------------------------------------------------

def manifest_node_key(st, node_hash):
    """Opaque DHT key for a sealed manifest tree node."""
    return int(hashlib.sha256(b"flud-mnode-v3|" + st.vault_key + b"|"
            + node_hash.encode("ascii")).hexdigest(), 16)


_MANIFEST_CHUNK_BYTES = 32768
_MAX_MANIFEST_CHUNKS = 1024


def _manifest_chunk_key(st, node_hash, index):
    return manifest_node_key(st, "%s/%d" % (node_hash, index))


def _manifest_node_values(st, node_hash, tree_node):
    """[(key, value)] a manifest tree node is published as (one value, or a
    header plus chunks for a large directory).  The first key is the
    node's own."""
    raw = fencode(tree_node).encode("utf-8")
    count = -(-len(raw) // _MANIFEST_CHUNK_BYTES)
    if count > _MAX_MANIFEST_CHUNKS:
        raise ValueError("manifest directory exceeds the maximum supported size")
    key = manifest_node_key(st, node_hash)
    if count == 1:
        return [(key, lambda: {"v": FORMAT_VERSION,
                               "n": st.seal({"h": node_hash, "node": raw})})]
    values = [(key, lambda: {"v": FORMAT_VERSION,
                             "n": st.seal({"h": node_hash, "chunks": count})})]
    for index in range(count):
        chunk = raw[index * _MANIFEST_CHUNK_BYTES:(index + 1) * _MANIFEST_CHUNK_BYTES]
        values.append((_manifest_chunk_key(st, node_hash, index),
                lambda index=index, chunk=chunk: {"v": FORMAT_VERSION,
                    "n": st.seal({"h": node_hash, "i": index, "data": chunk})}))
    return values


async def _read_manifest_node(node, st, node_hash):
    async def _get(key):
        raw = await node.client.k_find_value(key)
        if not isinstance(raw, str) or not raw:
            raise LookupError("manifest node %s not found" % node_hash)
        value = st.unseal(fdecode(raw)["n"])
        if value.get("h") != node_hash:
            raise ValueError("manifest node %s: wrong content" % node_hash)
        return value

    value = await _get(manifest_node_key(st, node_hash))
    if "node" in value:
        return fdecode(value["node"])
    count = value["chunks"]
    if type(count) is not int or not 1 < count <= _MAX_MANIFEST_CHUNKS:
        raise ValueError("invalid manifest chunk count")
    parts = []
    for start in range(0, count, 16):
        indices = range(start, min(start + 16, count))
        values = await asyncio.gather(*(_get(_manifest_chunk_key(st, node_hash, i))
                                       for i in indices))
        for index, part in zip(indices, values):
            if part["i"] != index:
                raise ValueError("invalid manifest chunk index")
            parts.append(part["data"])
    return fdecode(b"".join(parts))


async def enqueue_snapshot(node, st, root_hash, fresh_within=None):
    """Queues a manifest snapshot -- its tree nodes and the file records
    they reference -- for publication, from the persistent manifest and
    record cache.

    With fresh_within (seconds), values the ledger shows reached the
    metadata quorum that recently (records: with the same content) are
    not published again.  A record that can't be loaded or doesn't match
    its key is skipped and reported rather than stopping the rest.

    Returns (tree node count, keys queued, {key: error} for skipped
    records)."""
    nodes = await node.config.walkManifestReachable(root_hash)
    pub = publisher(node)
    record_keys = {ref[0] for _, tree_node in nodes
                   for ref in tree_node.get("children", {}).values()
                   if isinstance(ref, tuple) and len(ref) == 2}
    tree_values = [_manifest_node_values(st, h, tree_node) for h, tree_node in nodes]
    fresh = {}
    if fresh_within is not None:
        fresh = await asyncio.to_thread(st.ledger.fresh,
                list(record_keys) + [k for vals in tree_values for k, _ in vals],
                fresh_within)
    queued = set()
    problems = {}
    for key in record_keys:
        if key in fresh:
            cached = await asyncio.to_thread(_read_cached_record, node.config, key)
            if cached is not None and hashlib.sha256(cached).hexdigest() == fresh[key]:
                continue
        try:
            value, _ = await _load_record_value(node, key)
            _open_record(st, key, value)
            value, changed = await refresh_record_value(node, st, value)
            if changed:
                await asyncio.to_thread(_write_file,
                        os.path.join(node.config.metadir, fencode(key)),
                        fencode(value).encode("utf-8"))
        except Exception as exc:
            problems[key] = exc
            continue
        pub.enqueue(key, value)
        queued.add(key)
    for values in tree_values:
        # tree nodes are content addressed: a fresh key is the same content
        if all(key in fresh for key, _ in values):
            continue
        for key, make in values:
            pub.enqueue(key, make())
            queued.add(key)
    if problems:
        await asyncio.to_thread(st.ledger.forget, list(problems))
        FileOpMetrics.incr("snapshot_records_unloadable", len(problems))
        logger.warning("snapshot %s: %d file records could not be loaded "
                "(first: %s: %s)", root_hash[:12], len(problems),
                fencode(next(iter(problems)))[:16], next(iter(problems.values())))
    return len(nodes), queued, problems


def _read_cached_record(config, key):
    try:
        with open(os.path.join(config.metadir, fencode(key)), "rb") as f:
            return f.read()
    except OSError:
        return None


async def publish_manifest(node):
    """PUTM: publishes the current manifest snapshot and then advances the
    signed root pointer to it.  Every value the snapshot needs has either
    just reached the metadata quorum or did so within the freshness window
    (see _publish_fresh_s); otherwise the root is not advanced."""
    st = state(node)
    config = node.config
    async with st.publication_lock:
        root_hash = await config.snapshotManifestRoot()
        if root_hash is None:
            return None
        count, keys, problems = await enqueue_snapshot(node, st, root_hash,
                fresh_within=_publish_fresh_s())
        failed = await publisher(node).flush(keys)
        if problems or failed:
            raise SnapshotIncomplete("manifest not committed: %d file records could not "
                    "be loaded, %d snapshot values could not be published"
                    % (len(problems), len(failed)))
        previous = getattr(config, "manifest_cas", None)
        pointer = make_root_pointer(config.identity,
                next_seq(config.metadir, floor=previous["seq"] if previous else 0),
                st.seal({"root": root_hash}))
        await publish_root_pointer(node, pointer)
        save_root_pointer(config.metadir, pointer)
        config.manifest_cas = pointer
        return {"fmt": 3, "root": root_hash, "published_nodes": count,
                "published_values": len(keys)}


async def publish_root_pointer(node, pointer):
    key = int(node.config.nodeID, 16)
    pub = publisher(node)
    pub.enqueue(key, pointer)
    if await pub.flush({key}):
        raise RuntimeError("manifest root did not reach metadata quorum")


async def _fetch_root_pointer(node):
    """Asks the nodes closest to our ID for our root pointer and keeps the
    valid one with the highest sequence number (a lagging replica can't
    roll the manifest back)."""
    from flud.protocol.ClientDHTPrimitives import send_k_find_value
    from flud.protocol.Membership import closest_known
    key = int(node.config.nodeID, 16)
    best = getattr(node.config, "manifest_cas", None)
    targets = closest_known(node, key, FludkRouting.k)

    async def _ask(t):
        try:
            return await asyncio.wait_for(
                    send_k_find_value(node, t[0], t[1], key,
                        expected_key=t[3] if len(t) > 3 else None), 15)
        except Exception:
            return None

    answers = await asyncio.gather(*(_ask(t) for t in targets))
    answers.append(await node.client.k_find_value(key))
    for raw in answers:
        if not isinstance(raw, str) or not raw:
            continue
        try:
            value = fdecode(raw)
        except Exception:
            continue
        if is_root_pointer(value) and verify_root_pointer(key, value):
            if best is None or value["seq"] > best["seq"]:
                best = value
    return best


async def retrieve_manifest(node, snapshot=None):
    async with state(node).publication_lock:
        return await _retrieve_manifest(node, snapshot)


async def _retrieve_manifest(node, snapshot):
    """GETM / disaster recovery: rebuilds the local manifest tree from the
    network, one tree level at a time (all nodes of a level in parallel).
    The files' records are then re-indexed in the background, so that their
    segments are monitored and repaired again (see HolderMonitor.py)."""
    st = state(node)
    config = node.config
    with _stage("fetch_root"):
        pointer = await _fetch_root_pointer(node) if snapshot is None else snapshot
        if snapshot is not None and not (
                is_root_pointer(snapshot) and verify_root_pointer(
                    int(config.nodeID, 16), snapshot)):
            raise ValueError("invalid archived manifest pointer")
    if pointer is None:
        raise LookupError("no manifest published for this node")
    root_hash = st.unseal(pointer["root"])["root"]
    level = [root_hash]
    seen = set()
    records = set()
    fetched = 0
    while level:
        level = [h for h in dict.fromkeys(level) if h not in seen]
        seen.update(level)

        async def _get(h):
            local = await config.getManifestNode(h)
            if local is not None:
                return h, local
            tree_node = await _read_manifest_node(node, st, h)
            stored = await config.putManifestNode(tree_node)
            if stored != h:
                raise ValueError("manifest node %s failed hash check" % h)
            return h, tree_node

        with _stage("fetch_tree"):
            results = await asyncio.gather(*(_get(h) for h in level))
        fetched += len(results)
        level = []
        for _h, tree_node in results:
            for ref in tree_node.get("children", {}).values():
                if isinstance(ref, dict) and "hash" in ref:
                    level.append(ref["hash"])
                elif isinstance(ref, tuple) and len(ref) == 2:
                    records.add(fencode(ref[0]))
    await asyncio.to_thread(st.recovery.add, records)
    # Keep the verified pointer and its sequence available after restart.
    if snapshot is None:
        save_root_pointer(config.metadir, pointer)
        config.manifest_cas = pointer
    await config.setManifestRoot(root_hash)
    node.check_holders_soon()
    return {"fmt": 3, "root": root_hash, "nodes_recovered": fetched}


# --------------------------------------------------------------------------
# repair
# --------------------------------------------------------------------------

def repair_floor(k, n):
    """With fewer good shares than this, half of a segment's loss tolerance
    is used up, and it is repaired without waiting for the grace period."""
    return k + (n - k + 1) // 2


async def _place_shares(node, desc, good, failed, items):
    """Stores regenerated shares [(shnum, data)] of a segment.  Prefers
    nodes holding nothing of this segment; on a small network falls back to
    nodes holding its good shares, and only then to `failed` ones (a node
    that lost a share is suspect).  Returns [[shnum, key, nid]] placed."""
    holders = {sh[2] for sh in good}
    failed = set(failed) - holders
    # ask for enough that holders and failed nodes can't crowd out the rest
    candidates = candidate_nodes(node.config, 2 * desc["n"] + len(failed))
    ids = lambda nd: "%064x" % int(nd[2])
    fresh = ([nd for nd in candidates if ids(nd) not in holders | failed]
             or [nd for nd in candidates if ids(nd) not in failed]
             or candidates)
    placed = []
    if not fresh:
        return placed
    used = set()
    for i, (shnum, data) in enumerate(items):
        key = codec.share_key(data)
        rotated = fresh[i % len(fresh):] + fresh[:i % len(fresh)]
        for entry in sorted(rotated, key=lambda nd: ids(nd) in used):
            try:
                await _put_share(node, entry, key, data)
                placed.append([shnum, key, ids(entry)])
                used.add(ids(entry))
                break
            except Exception:
                continue
    return placed


async def repair_segment(node, desc):
    """Audits one segment's shares and regenerates any that are missing,
    corrupt, or on a node that is gone onto other nodes.  No keys needed: k
    good shares are decoded to ciphertext and re-encoded, reproducing
    exactly the lost share numbers.

    Shares on a node that is unreachable but still within its grace period
    are left alone (it is probably rebooting), unless half of the segment's
    loss tolerance is already used up.  Returns (lost, repaired)."""
    st = state(node)
    si = desc["si"]
    if si in st.repairing:
        return 0, 0
    st.repairing.add(si)
    try:
        # the caller's copy may predate another repair
        return await _repair_segment(node, st, st.index.get(si) or desc)
    finally:
        st.repairing.discard(si)


async def _audit_share(node, st, entry, key):
    """Whether the holder at `entry` has share `key`, intact, now.  Spends a
    precomputed challenge token if one is left; otherwise downloads the
    share, checks it against its content address, and makes new tokens
    from the downloaded bytes."""
    from flud.protocol.ClientPrimitives import send_verify
    token = await asyncio.to_thread(st.audit.take, key)
    if token is not None:
        nonce, digest, length = token
        FileOpMetrics.incr("shares_audited_by_token")
        answer = await send_verify(PeerKey.from_wire(entry[3]), node, entry[0],
                entry[1], key, 0, length, nonce=nonce)
        return answer == digest.hex()
    FileOpMetrics.incr("shares_audited_by_download")
    data = await _get_share(node, entry, key)
    if not codec.verify_share(data, key):
        return False
    await asyncio.to_thread(st.audit.add, key, data)
    return True


async def _repair_segment(node, st, desc):
    from flud.protocol.FludCommUtil import BadRequestException, NotFoundException
    config = node.config
    gone = st.index.gone()
    k, n = desc["k"], desc["n"]

    async def _check(share):
        shnum, key, nid = share
        if nid in gone:
            return share, "lost"
        try:
            entry = await resolve_node(node, nid)
            FileOpMetrics.incr("shares_audited")
            ok = await _audit_share(node, st, entry, key)
            if ok:
                FileOpMetrics.incr("shares_audit_verified")
            return share, "ok" if ok else "lost"
        except (NotFoundException, BadRequestException):
            return share, "lost"
        except Exception:
            return share, "unreachable"

    with _stage("audit"):
        results = await asyncio.gather(*(_check(sh) for sh in desc["shares"]))
    good = [sh for sh, status in results if status == "ok"]
    good_nums = {sh[0] for sh in good}
    missing = [i for i in range(n) if i not in good_nums]
    if len(good_nums) >= repair_floor(k, n):
        waiting = {sh[0] for sh, status in results if status == "unreachable"}
        missing = [i for i in missing if i not in waiting]
    if not missing:
        return 0, 0
    FileOpMetrics.incr("shares_lost", len(missing))
    if len(good_nums) < k:
        logger.error("segment %s: only %d/%d shares left, can't repair",
                desc["si"][:12], len(good_nums), k)
        return len(missing), 0
    # fetch k good shares and rebuild the ciphertext
    async def _fetch(share):
        try:
            data = await _get_share(node, await resolve_node(node, share[2]), share[1])
            return data if codec.verify_share(data, share[1]) else None
        except Exception:
            return None

    shares = []
    sources = list(good)
    while len(shares) < k and sources:
        want = k - len(shares)
        batch, sources = sources[:want], sources[want:]
        shares += [d for d in await asyncio.gather(*map(_fetch, batch)) if d is not None]
    if len(shares) < k:
        return len(missing), 0
    ciphertext = await asyncio.to_thread(codec.erasure_decode, shares)
    regenerated = await asyncio.to_thread(codec.erasure_encode, ciphertext, k, n)
    # prefer nodes holding nothing of this segment; on a small network fall
    # back to nodes that passed the audit, and only then to the ones that
    # just failed it (a node that lost a share is suspect)
    failed = {sh[2] for sh, status in results if status != "ok"} | gone
    placed = await _place_shares(node, desc, good, failed,
            [(shnum, regenerated[shnum]) for shnum in missing])
    for shnum, key, _nid in placed:
        await asyncio.to_thread(st.audit.add, key, regenerated[shnum])
    if placed:
        # shares still waited for, or not placed anywhere this time, keep
        # their old location
        have = good_nums | {sh[0] for sh in placed}
        kept = [sh for sh in desc["shares"] if sh[0] not in have]
        new_desc = dict(desc)
        new_desc["shares"] = sorted(good + placed + kept)
        st.index.put(new_desc)
    FileOpMetrics.incr("shares_repaired", len(placed))
    logger.info("segment %s: %d shares lost, %d repaired", desc["si"][:12],
            len(missing), len(placed))
    return len(missing), len(placed)


async def repair_once(node, sample=32):
    st = state(node)
    lost = repaired = 0
    for desc in st.index.sample(sample):
        try:
            l, r = await repair_segment(node, desc)
        except Exception:
            logger.exception("repair of %s failed", desc.get("si", "?")[:12])
            continue
        lost += l
        repaired += r
    return {"lost": lost, "repaired": repaired}


async def refresh_record_value(node, st, value):
    """Re-seals a cached record with segment locations updated from the
    local index (after repairs), so the republished record is current.
    A stored-by-reference segment list is re-stored when any of its
    descriptors changed (its chunks are content addressed)."""
    record = st.unseal(value["r"])
    changed = False

    def _fresh(desc):
        nonlocal changed
        idx = st.index.get(desc["si"])
        if idx is not None and idx["shares"] != desc["shares"]:
            changed = True
            return dict(desc, shares=idx["shares"])
        return desc

    if record.get("kind") == "segments" and "segs" in record:
        record["segs"] = [_fresh(d) for d in record["segs"]]
    elif record.get("kind") == "segments":
        refs = []
        segs = [_fresh(d) for d in await record_segments(node, st, record, refs=refs)]
        if changed or any(_fresh(d) != d for d in refs[len(record["segs_ref"]):]):
            record.pop("segs_ref")
            record.pop("segs_depth")
            record.update(await store_seg_list(node, st, segs))
        else:
            record["segs_ref"] = [_fresh(d) for d in record["segs_ref"]]
    elif record.get("kind") == "pack":
        record["pack"] = _fresh(record["pack"])
    if not changed:
        return value, False
    return {"v": FORMAT_VERSION, "r": st.seal(record)}, True
