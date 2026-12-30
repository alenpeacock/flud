"""
BlockStore.py -- server-side storage for erasure-coded shares ("blocks")
and DHT values.

Blocks are content-addressed: a block's key is fencode(SHA-256(content)).
Each block is stored once as a plain file under storedir/<key>; who stores
it ("owners") and the small per-owner metadata blobs attached to it live in
a SQLite index (storedir/.state/blocks.db).

This replaces BlockFile (a per-block header + accounting trailer that was
rewritten in place on every owner change) and the per-requester tarball
aggregation (whole-tarball gunzip/append/re-gzip on every small STORE,
VERIFY or metadata attach).  Incoming bodies are hashed while streaming to
a temp file in storedir and renamed into place: one write, no re-read.
"""

import asyncio
import hashlib
import os
import sqlite3
import threading
import time
from contextlib import closing

from flud.fencode import fencode, fdecode

_SCHEMA = """
CREATE TABLE IF NOT EXISTS owners (
    block   TEXT NOT NULL,
    owner   TEXT NOT NULL,
    metakey TEXT NOT NULL,
    meta    BLOB,
    PRIMARY KEY (block, owner, metakey)
);
CREATE INDEX IF NOT EXISTS owners_by_block ON owners(block);
CREATE INDEX IF NOT EXISTS owners_by_owner ON owners(owner, block);
CREATE TABLE IF NOT EXISTS block_sizes (
    block TEXT PRIMARY KEY,
    size INTEGER NOT NULL
);
"""


class BadKey(ValueError):
    pass


class NotCAS(ValueError):
    """Content doesn't hash to the key it was stored under."""


class QuotaExceeded(ValueError):
    pass


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_key(key):
    try:
        digest = fdecode(key) if isinstance(key, str) and len(key) <= 45 else None
        if type(digest) is int and 0 <= digest < 2**256 and fencode(digest) == key:
            return key
    except (ValueError, TypeError, IndexError):
        pass
    raise BadKey("illegal block key")


class BlockStore:
    def __init__(self, storedir, owner_quota=None):
        self.dir = storedir
        self.owner_quota = (int(os.environ.get("FLUD_PEER_BLOCK_QUOTA", 10 * 1024**3))
                            if owner_quota is None else owner_quota)
        os.makedirs(storedir, exist_ok=True)
        state_dir = os.path.join(storedir, ".state")
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        db_path = os.path.join(state_dir, "blocks.db")
        legacy_path = os.path.join(storedir, "blocks.db")
        if os.path.isfile(legacy_path) and not os.path.exists(db_path):
            temporary = db_path + ".migration"
            try:
                with closing(sqlite3.connect(legacy_path)) as legacy:
                    with closing(sqlite3.connect(temporary)) as dest:
                        legacy.backup(dest)
                os.replace(temporary, db_path)
            finally:
                if os.path.exists(temporary):
                    os.remove(temporary)
        self._db = sqlite3.connect(db_path,
                check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()
        self._staged = {}
        self._reserved = {}     # owner -> bytes being committed, not yet indexed
        self._committing = {}   # block -> commits in progress
        for (key,) in self._db.execute(
                "SELECT DISTINCT block FROM owners WHERE block NOT IN "
                "(SELECT block FROM block_sizes)").fetchall():
            if self.valid_key(key) and os.path.isfile(self.path(key)):
                self._db.execute("INSERT INTO block_sizes VALUES (?,?)",
                                 (key, self.size(key)))

    def close(self):
        with self._lock:
            self._db.close()

    def path(self, key):
        return os.path.join(self.dir, check_key(key))

    @staticmethod
    def valid_key(key):
        try:
            check_key(key)
        except BadKey:
            return False
        return True

    def exists(self, key):
        return os.path.isfile(self.path(key))

    def size(self, key):
        return os.path.getsize(self.path(key))

    # -- writes ----------------------------------------------------------------
    async def put_stream(self, key, chunks, owner, metakey=None, meta=None,
            fsync=True):
        """Stores a block from an async iterator of bytes, verifying its
        content hash against `key`.  Returns True if newly written, False if
        the block already existed (ownership/metadata is still recorded)."""
        dest = self.path(key)
        tmp = "%s.tmp-%s" % (dest, os.urandom(6).hex())
        h = hashlib.sha256()
        staged = 0
        try:
            with open(tmp, "wb") as f:
                async for chunk in chunks:
                    with self._lock:
                        total = self._staged.get(owner, 0) + len(chunk)
                        if total > min(self.owner_quota, 128 * 1024**2):
                            raise QuotaExceeded("peer staging quota exceeded")
                        self._staged[owner] = total
                        staged += len(chunk)
                    h.update(chunk)
                    f.write(chunk)
            if fencode(int(h.hexdigest(), 16)) != key:
                raise NotCAS("content hash %s does not match key %s"
                        % (fencode(int(h.hexdigest(), 16)), key))
            # fsyncs and the index commit block, so they run off the event loop
            created = await asyncio.to_thread(self._commit_block, key, tmp, dest,
                    owner, staged, metakey, meta, fsync)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        finally:
            if staged:
                with self._lock:
                    remaining = self._staged[owner] - staged
                    if remaining:
                        self._staged[owner] = remaining
                    else:
                        del self._staged[owner]
        return created

    def _commit_block(self, key, tmp, dest, owner, size, metakey, meta, fsync):
        """Makes a verified temp file the stored block: durable on disk
        before its ownership is recorded, which is before the put is
        acknowledged.  The lock is held only for the quota check (which
        reserves the space) and the index update, so commits of different
        blocks fsync concurrently; a delete leaves alone a block file that
        a commit is installing."""
        if fsync:
            with open(tmp, "rb+") as f:
                os.fsync(f.fileno())
        with self._lock:
            self._check_quota(key, owner, size, metakey, meta)
            self._reserved[owner] = self._reserved.get(owner, 0) + size
            self._committing[key] = self._committing.get(key, 0) + 1
        try:
            created = not os.path.exists(dest)
            os.replace(tmp, dest)
            if fsync:
                _fsync_dir(self.dir)
            with self._lock:
                self._add_owner(key, owner, metakey, meta)
        finally:
            with self._lock:
                self._reserved[owner] -= size
                if not self._reserved[owner]:
                    del self._reserved[owner]
                self._committing[key] -= 1
                if not self._committing[key]:
                    del self._committing[key]
        return created

    def _check_quota(self, key, owner, size, metakey, meta):
        if meta is not None and (not isinstance(meta, bytes) or len(meta) > 65536):
            raise QuotaExceeded("invalid block metadata")
        if metakey is not None and len(str(metakey)) > 256:
            raise QuotaExceeded("block metadata key exceeds size limit")
        used, owns_block = self._db.execute(
                "SELECT COALESCE(SUM(size), 0), COALESCE(MAX(block=?), 0) "
                "FROM block_sizes WHERE block IN "
                "(SELECT block FROM owners WHERE owner=?)", (key, owner)).fetchone()
        used += self._reserved.get(owner, 0)
        if not owns_block and used + size > self.owner_quota:
            raise QuotaExceeded("peer block quota exceeded")

    def add_owner(self, key, owner, metakey=None, meta=None):
        with self._lock:
            self._check_quota(key, owner, self.size(key), metakey, meta)
            self._add_owner(key, owner, metakey, meta)

    def _add_owner(self, key, owner, metakey, meta):
        # one transaction: one WAL sync instead of two, and atomic
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute("INSERT OR IGNORE INTO block_sizes VALUES (?,?)",
                             (key, self.size(key)))
            self._db.execute(
                    "INSERT INTO owners(block, owner, metakey, meta) VALUES (?,?,?,?) "
                    "ON CONFLICT(block, owner, metakey) DO UPDATE SET meta=excluded.meta",
                    (key, owner, "" if metakey is None else str(metakey), meta))

    # -- reads -----------------------------------------------------------------
    def metas(self, key, owner, metakey=None):
        with self._lock:
            if metakey is None:
                rows = self._db.execute(
                        "SELECT metakey, meta FROM owners WHERE block=? AND owner=? "
                        "AND metakey != ''", (key, owner)).fetchall()
            else:
                rows = self._db.execute(
                        "SELECT metakey, meta FROM owners WHERE block=? AND owner=? "
                        "AND metakey=?", (key, owner, str(metakey))).fetchall()
        return {mk: meta for mk, meta in rows if meta is not None}

    def owners(self, key):
        with self._lock:
            rows = self._db.execute(
                    "SELECT DISTINCT owner FROM owners WHERE block=?", (key,)).fetchall()
        return [r[0] for r in rows]

    def hash_range(self, key, offset, length, nonce=b""):
        """SHA-256 of nonce + the block's bytes [offset, offset+length).  A
        fresh nonce makes the answer impossible to precompute: only a node
        holding those bytes can produce it."""
        size = self.size(key)
        if length > 64 * 1024 * 1024:
            raise BadKey("verification range exceeds the block size limit")
        if offset < 0 or length < 0 or offset > size or offset + length > size:
            raise BadKey("bad offset/length for %s" % key)
        digest = hashlib.sha256(nonce)
        with open(self.path(key), "rb") as f:
            f.seek(offset)
            while length:
                data = f.read(min(length, 256 * 1024))
                if not data:
                    raise BadKey("block changed during verification")
                digest.update(data)
                length -= len(data)
        return digest.hexdigest()

    # -- deletes ---------------------------------------------------------------
    def delete(self, key, owner, metakey=None):
        """Drops `owner`'s claim on a block (one metakey, or all of them);
        removes the block file once no owner remains.  Returns True if the
        block file was removed."""
        check_key(key)
        with self._lock:
            owned = self._db.execute(
                    "SELECT 1 FROM owners WHERE block=? AND owner=? "
                    "AND (? IS NULL OR metakey=?)",
                    (key, owner, metakey, str(metakey))).fetchone()
            if not owned:
                return False
            if metakey is None:
                self._db.execute("DELETE FROM owners WHERE block=? AND owner=?",
                        (key, owner))
            else:
                self._db.execute(
                        "DELETE FROM owners WHERE block=? AND owner=? AND metakey=?",
                        (key, owner, str(metakey)))
                # the owner's bare ownership row goes too once it has no
                # metadata left
                left = self._db.execute(
                        "SELECT COUNT(*) FROM owners WHERE block=? AND owner=? "
                        "AND metakey != ''", (key, owner)).fetchone()[0]
                if not left:
                    self._db.execute(
                            "DELETE FROM owners WHERE block=? AND owner=?",
                            (key, owner))
            remaining = self._db.execute(
                    "SELECT COUNT(*) FROM owners WHERE block=?", (key,)).fetchone()[0]
            if remaining == 0 and key not in self._committing:
                self._db.execute("DELETE FROM block_sizes WHERE block=?", (key,))
                try:
                    os.remove(self.path(key))
                    return True
                except FileNotFoundError:
                    pass
        return False


class ValueStore:
    """DHT key/value records, one file per key under kstoredir (values are
    fencoded python structures, as the DHT layer has always used)."""

    def __init__(self, kstoredir):
        self.dir = kstoredir
        os.makedirs(kstoredir, exist_ok=True)
        self.disk_limit = int(os.environ.get("FLUD_DHT_DISK_LIMIT", 4 * 1024**3))
        self.peer_write_limit = int(os.environ.get("FLUD_DHT_PEER_WRITE_LIMIT", 256 * 1024**2))
        self._written = {}
        self._write_hour = int(time.monotonic() // 3600)
        self._lock = threading.Lock()
        with os.scandir(kstoredir) as entries:
            self._size = sum(entry.stat().st_size for entry in entries
                             if entry.is_file() and BlockStore.valid_key(entry.name))

    def _path(self, key_int):
        return os.path.join(self.dir, fencode(key_int))

    def put(self, key_int, val_encoded, owner, check=None):
        """Stores one value durably; raises QuotaExceeded, or ValueError
        with the reason `check` refused it."""
        reason = self.put_many([(key_int, val_encoded)], owner, check)[0]
        if reason is not None:
            raise (QuotaExceeded if reason.startswith("DHT storage") else ValueError)(reason)

    def put_many(self, items, owner, check=None):
        """Durably stores [(key_int, val_encoded)], blocking (call it off the
        event loop).  Each value's data is fsynced before it replaces the
        current one; `check(key_int, old_bytes)` is re-run against the
        current value under the store's lock (so concurrent writers can't
        roll back a signed root pointer), and the directory is fsynced once
        for the whole batch before this returns.  Returns one refusal reason
        (or None for success) per item."""
        staged = []
        reasons = [None] * len(items)
        try:
            for i, (key_int, val_encoded) in enumerate(items):
                data = val_encoded.encode("utf-8")
                path = self._path(key_int)
                tmp = path + ".tmp-" + os.urandom(4).hex()
                with open(tmp, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                staged.append((i, key_int, path, tmp, len(data)))
            committed = False
            with self._lock:
                hour = int(time.monotonic() // 3600)
                if hour != self._write_hour:
                    self._written.clear()
                    self._write_hour = hour
                for i, key_int, path, tmp, length in staged:
                    if check is not None:
                        reasons[i] = check(key_int, self.get(key_int))
                        if reasons[i]:
                            continue
                    try:
                        previous_size = os.path.getsize(path)
                    except FileNotFoundError:
                        previous_size = 0
                    growth = length - previous_size
                    used = self._written.get(owner, 0)
                    if (self._size + growth > self.disk_limit
                            or used + length > self.peer_write_limit):
                        reasons[i] = "DHT storage budget exceeded"
                        continue
                    os.replace(tmp, path)
                    self._size += growth
                    self._written[owner] = used + length
                    committed = True
            if committed:
                _fsync_dir(self.dir)
        finally:
            for _i, _key, _path, tmp, _length in staged:
                if os.path.exists(tmp):
                    os.remove(tmp)
        return reasons

    def get(self, key_int):
        path = self._path(key_int)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as f:
            return f.read()
