"""
BlockStore.py -- server-side storage for erasure-coded shares ("blocks")
and DHT values.

Blocks are content-addressed: a block's key is fencode(SHA-256(content)).
Each block is stored once as a plain file under storedir/<key>; who stores
it ("owners") and the small per-owner metadata blobs attached to it live in
a SQLite index (storedir/blocks.db).

This replaces BlockFile (a per-block header + accounting trailer that was
rewritten in place on every owner change) and the per-requester tarball
aggregation (whole-tarball gunzip/append/re-gzip on every small STORE,
VERIFY or metadata attach).  Incoming bodies are hashed while streaming to
a temp file in storedir and renamed into place: one write, no re-read.
"""

import hashlib
import os
import sqlite3
import threading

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
"""


class BadKey(ValueError):
    pass


class NotCAS(ValueError):
    """Content doesn't hash to the key it was stored under."""


def check_key(key):
    if not key or "/" in key or "\\" in key or key in (".", "..") \
            or key.startswith("."):
        raise BadKey("illegal block key %r" % key)
    return key


class BlockStore:
    def __init__(self, storedir):
        self.dir = storedir
        os.makedirs(storedir, exist_ok=True)
        self._db = sqlite3.connect(os.path.join(storedir, "blocks.db"),
                check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()

    def close(self):
        with self._lock:
            self._db.close()

    def path(self, key):
        return os.path.join(self.dir, check_key(key))

    def exists(self, key):
        return os.path.isfile(self.path(key))

    def size(self, key):
        return os.path.getsize(self.path(key))

    # -- writes ----------------------------------------------------------------
    async def put_stream(self, key, chunks, owner, metakey=None, meta=None,
            fsync=False):
        """Stores a block from an async iterator of bytes, verifying its
        content hash against `key`.  Returns True if newly written, False if
        the block already existed (ownership/metadata is still recorded)."""
        dest = self.path(key)
        if os.path.exists(dest):
            async for _ in chunks:
                pass
            self.add_owner(key, owner, metakey, meta)
            return False
        tmp = "%s.tmp-%s" % (dest, os.urandom(6).hex())
        h = hashlib.sha256()
        try:
            with open(tmp, "wb") as f:
                async for chunk in chunks:
                    h.update(chunk)
                    f.write(chunk)
                if fsync:
                    f.flush()
                    os.fsync(f.fileno())
            if fencode(int(h.hexdigest(), 16)) != key:
                raise NotCAS("content hash %s does not match key %s"
                        % (fencode(int(h.hexdigest(), 16)), key))
            os.replace(tmp, dest)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        self.add_owner(key, owner, metakey, meta)
        return True

    def add_owner(self, key, owner, metakey=None, meta=None):
        with self._lock:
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

    def hash_range(self, key, offset, length):
        size = self.size(key)
        if offset < 0 or length < 0 or offset > size or offset + length > size:
            raise BadKey("bad offset/length for %s" % key)
        with open(self.path(key), "rb") as f:
            f.seek(offset)
            data = f.read(length)
        return hashlib.sha256(data).hexdigest()

    # -- deletes ---------------------------------------------------------------
    def delete(self, key, owner, metakey=None):
        """Drops `owner`'s claim on a block (one metakey, or all of them);
        removes the block file once no owner remains.  Returns True if the
        block file was removed."""
        with self._lock:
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
        if remaining == 0:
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

    def _path(self, key_int):
        return os.path.join(self.dir, fencode(key_int))

    def put(self, key_int, val_encoded):
        # validate it decodes, then store canonical form
        md = fdecode(val_encoded)
        tmp = self._path(key_int) + ".tmp-" + os.urandom(4).hex()
        with open(tmp, "wb") as f:
            f.write(fencode(md).encode("utf-8"))
        os.replace(tmp, self._path(key_int))

    def get(self, key_int):
        path = self._path(key_int)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as f:
            return f.read()
