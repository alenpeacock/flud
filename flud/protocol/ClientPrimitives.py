"""
ClientPrimitives.py (c) 2003-2006 Alen Peacock.  This program is distributed
under the terms of the GNU General Public License (the GPL), version 3.

Primitive client storage protocol: single requests to a single peer over
the node's RPC transport (flud/protocol/rpc.py).

Every primitive runs on the node's async runtime (where its PeerPool's
connections live), reuses the persistent authenticated connection to the
peer, and pins the peer's key when the caller knows it (nKu).  There is no
per-request challenge/response and no double upload: a STORE streams the
block once.

Small-block aggregation (client-side tarballs flushed on a 2s debounce,
server-side tarball merging) is gone: on a warm multiplexed connection a
small block costs one frame round trip, so batching no longer pays for its
latency and quadratic tar handling.
"""

import asyncio
import logging
import os
import socket
from io import BytesIO, StringIO

from flud.async_runtime import maybe_await
from flud.identity import PeerKey

from .FludCommUtil import *
from .PeerStats import (PRIMITIVE_MAX_ATTEMPTS, RpcTimer, SOCK_IDLE_S,
        primitive_timeout, retry_delay, transfer_timeout)
from .rpc import (FileBody, RpcBadRequest, RpcConflict, RpcConnectionError,
        RpcNotFound)


logger = logging.getLogger("flud.client.op")
loggerid = logging.getLogger("flud.client.op.id")
loggerstor = logging.getLogger("flud.client.op.stor")
loggerrtrv = logging.getLogger("flud.client.op.rtrv")
loggerdele = logging.getLogger("flud.client.op.dele")
loggervrfy = logging.getLogger("flud.client.op.vrfy")

MAXAUTHRETRY = 4      # kept for API compatibility


def _normalize_headers(headers):
    # retained for callers that still build HTTP-style header dicts
    return {str(k): str(v) for k, v in headers.items()}


async def _run_on_node_runtime(node, coro):
    return await maybe_await(node.async_runtime.submit(coro))


def _expected(nKu):
    if nKu is None:
        return None
    if isinstance(nKu, PeerKey):
        return nKu.wire()
    return PeerKey.from_wire(nKu).wire()


async def _with_retries(node, host, port, op_name, fn):
    """Runs fn() (one attempt of a primitive), retrying transport failures
    per the PeerStats policy.  Application errors propagate immediately."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return await fn()
        except (RpcConnectionError, asyncio.TimeoutError) as exc:
            delay = retry_delay(exc, attempt, PRIMITIVE_MAX_ATTEMPTS)
            if delay is None:
                book = getattr(node, "address_book", None)
                if book is not None and isinstance(exc, RpcConnectionError):
                    book.failed_addr(host, port)
                raise socket.error("%s to %s:%s failed: %s"
                        % (op_name, host, port, exc or exc.__class__.__name__))
            logger.info("retrying %s to %s:%s [#%d]: %s", op_name, host, port,
                    attempt, exc)
            await asyncio.sleep(delay)


def _translate(exc, what):
    if isinstance(exc, RpcNotFound):
        return NotFoundException("Not found: %s (%s)" % (what, exc))
    if isinstance(exc, RpcBadRequest):
        return BadRequestException("Bad request for %s: %s" % (what, exc))
    if isinstance(exc, RpcConflict):
        return BadCASKeyException(str(exc))
    return exc


def _meta_bytes(metafile):
    if metafile is None:
        return None
    if isinstance(metafile, (bytes, bytearray)):
        return bytes(metafile)
    if isinstance(metafile, str):
        with open(metafile, "rb") as f:
            return f.read()
    if isinstance(metafile, StringIO):
        return metafile.getvalue().encode("utf-8")
    if isinstance(metafile, BytesIO):
        return metafile.getvalue()
    if hasattr(metafile, "read"):
        try:
            metafile.seek(0)
        except Exception:
            pass
        data = metafile.read()
        return data.encode("utf-8") if isinstance(data, str) else data
    raise TypeError("unsupported metadata object %r" % type(metafile))


# --------------------------------------------------------------------------
# ID
# --------------------------------------------------------------------------

async def send_get_id(node, host, port):
    return await _run_on_node_runtime(node, _send_get_id(node, host, port))


async def _send_get_id(node, host, port):
    host = getCanonicalIP(host)

    async def attempt():
        with RpcTimer(node, host, port):
            conn = await node.peers.get(host, port)
            await conn.call("ping", timeout=primitive_timeout(node, host, port))
        return conn.peer_key

    nKu = await _with_retries(node, host, port, "GETID", attempt)
    updateNode(node.client, node.config, host, port, nKu)
    loggerid.info("GETID PASSED to %s:%d", host, port)
    return nKu


# --------------------------------------------------------------------------
# STORE
# --------------------------------------------------------------------------

async def send_store_request(nKu, node, host, port, datafile, metadata=None):
    return await _run_on_node_runtime(
            node, _send_store_request(nKu, node, host, port, datafile, metadata))


async def _send_store_request(nKu, node, host, port, datafile, metadata=None):
    host = getCanonicalIP(host)
    filekey = os.path.basename(datafile)
    fsize = os.path.getsize(datafile)
    args = {"key": filekey, "size": fsize}
    if metadata:
        args["metakey"] = str(metadata[0])
        args["meta"] = _meta_bytes(metadata[1])

    async def attempt():
        try:
            return await node.peers.call(host, port, "put_block", args,
                    body=FileBody(datafile), timeout=transfer_timeout(fsize),
                    expected_key=_expected(nKu))
        except (RpcNotFound, RpcBadRequest, RpcConflict) as exc:
            raise _translate(exc, filekey)

    await _with_retries(node, host, port, "STORE", attempt)
    updateNode(node.client, node.config, host, port, nKu)
    loggerstor.info("STORE %s to %s:%d done", filekey, host, port)
    return b"Successful STORE"


# --------------------------------------------------------------------------
# RETRIEVE
# --------------------------------------------------------------------------

async def send_retrieve(nKu, node, host, port, filekey, metakey=True,
        target_dir=None):
    return await _run_on_node_runtime(
            node, _send_retrieve(nKu, node, host, port, filekey, metakey,
                target_dir))


async def _send_retrieve(nKu, node, host, port, filekey, metakey=True,
        target_dir=None):
    host = getCanonicalIP(host)
    target_dir = target_dir or node.config.clientdir
    args = {"key": filekey}
    if metakey is not True and metakey is not None:
        args["metakey"] = str(metakey)

    async def attempt():
        try:
            result, stream = await node.peers.request(host, port, "get_block",
                    args, timeout=primitive_timeout(node, host, port),
                    expected_key=_expected(nKu), body_idle_timeout=SOCK_IDLE_S)
        except (RpcNotFound, RpcBadRequest, RpcConflict) as exc:
            raise _translate(exc, filekey)
        saved = []
        for mk, meta in (result.get("metas") or {}).items():
            mpath = os.path.join(target_dir, "%s.%s.meta" % (filekey, mk))
            with open(mpath, "wb") as f:
                f.write(meta)
            saved.append(mpath)
        path = os.path.join(target_dir, filekey)
        tmp = path + ".part-" + os.urandom(4).hex()
        try:
            with open(tmp, "wb") as f:
                if stream is not None:
                    async for chunk in stream:
                        f.write(chunk)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        saved.append(path)
        return saved

    saved = await _with_retries(node, host, port, "RETRIEVE", attempt)
    updateNode(node.client, node.config, host, port, nKu)
    return saved


# --------------------------------------------------------------------------
# DELETE
# --------------------------------------------------------------------------

async def send_delete(nKu, node, host, port, filekey, metakey):
    return await _run_on_node_runtime(
            node, _send_delete(nKu, node, host, port, filekey, metakey))


async def _send_delete(nKu, node, host, port, filekey, metakey):
    host = getCanonicalIP(host)
    args = {"key": filekey}
    if metakey is not None and metakey is not True:
        args["metakey"] = str(metakey)

    async def attempt():
        try:
            with RpcTimer(node, host, port):
                return await node.peers.call(host, port, "delete_block", args,
                        timeout=primitive_timeout(node, host, port),
                        expected_key=_expected(nKu))
        except (RpcNotFound, RpcBadRequest, RpcConflict) as exc:
            raise _translate(exc, filekey)

    await _with_retries(node, host, port, "DELETE", attempt)
    updateNode(node.client, node.config, host, port, nKu)
    return ""


# --------------------------------------------------------------------------
# VERIFY
# --------------------------------------------------------------------------

async def send_verify(nKu, node, host, port, filename, offset, length,
        meta=None, nonce=None):
    return await _run_on_node_runtime(
            node,
            _send_verify(nKu, node, host, port, filename, offset, length, meta,
                nonce))


async def _send_verify(nKu, node, host, port, filename, offset, length,
        meta=None, nonce=None):
    host = getCanonicalIP(host)
    filekey = os.path.basename(filename)
    args = {"key": filekey, "offset": int(offset), "length": int(length)}
    if nonce:
        args["nonce"] = bytes(nonce)
    if meta:
        args["metakey"] = str(meta[0])
        args["meta"] = _meta_bytes(meta[1])

    async def attempt():
        try:
            with RpcTimer(node, host, port):
                return await node.peers.call(host, port, "verify_block", args,
                        timeout=primitive_timeout(node, host, port),
                        expected_key=_expected(nKu))
        except (RpcNotFound, RpcBadRequest, RpcConflict) as exc:
            raise _translate(exc, filekey)

    result = await _with_retries(node, host, port, "VERIFY", attempt)
    updateNode(node.client, node.config, host, port, nKu)
    return result["hash"]


# --------------------------------------------------------------------------
# in-memory share transfer (used by the FileStore segment pipeline)
# --------------------------------------------------------------------------

async def send_put_bytes(node, host, port, key, data, nKu=None):
    return await _run_on_node_runtime(
            node, _send_put_bytes(node, host, port, key, data, nKu))


async def _send_put_bytes(node, host, port, key, data, nKu=None):
    host = getCanonicalIP(host)

    async def attempt():
        try:
            return await node.peers.call(host, port, "put_block",
                    {"key": key, "size": len(data)}, body=data,
                    timeout=transfer_timeout(len(data)),
                    expected_key=_expected(nKu))
        except (RpcNotFound, RpcBadRequest, RpcConflict) as exc:
            raise _translate(exc, key)

    return await _with_retries(node, host, port, "PUT", attempt)


async def send_get_bytes(node, host, port, key, nKu=None):
    return await _run_on_node_runtime(
            node, _send_get_bytes(node, host, port, key, nKu))


async def _send_get_bytes(node, host, port, key, nKu=None):
    host = getCanonicalIP(host)

    async def attempt():
        try:
            result, stream = await node.peers.request(host, port, "get_block",
                    {"key": key}, timeout=primitive_timeout(node, host, port),
                    expected_key=_expected(nKu), body_idle_timeout=SOCK_IDLE_S)
        except (RpcNotFound, RpcBadRequest, RpcConflict) as exc:
            raise _translate(exc, key)
        return await stream.read_all() if stream is not None else b""

    return await _with_retries(node, host, port, "GET", attempt)
