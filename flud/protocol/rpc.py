"""
rpc.py -- flud's node-to-node transport.

Replaces the HTTP/aiohttp transport, which cost (per request): a new TCP
connection (force_close + `Connection: close`), a 401 challenge round trip
with an RSA private-key operation, the whole STORE body uploaded twice
(the server buffered it before checking auth), the full RSA modulus in
every URL, and eval()-parsed responses.

Design:
  * One persistent, mutually-authenticated connection per peer (PeerPool),
    TLS 1.3 over TCP via the stdlib ssl module (C-speed AEAD).
  * Server authenticity: the client pins the TLS certificate's Ed25519 key
    to the node ID it expects (node ID = SHA-256(pubkey)).
  * Client authenticity: right after TLS, the server sends a fresh nonce;
    the client signs (server pubkey, nonce, client pubkey, advertised port)
    with its node key and proves group membership.  Done once per
    connection, not once per request.
  * Framing: 4-byte big-endian length + msgpack array.  Every request has a
    request ID, so many RPCs multiplex over one connection concurrently.
    Request/response bodies stream as DATA frames (CHUNK bytes each) and an
    END frame, interleaved with other traffic and subject to TCP
    backpressure via writer.drain().

Frames:
  [REQ,  rid, method, args]        args: dict (args["_body"]=True if a body follows)
  [RESP, rid, result]              result: dict (result["_body"]=True if a body follows)
  [ERR,  rid, code, message]
  [DATA, rid, bytes]               body chunk for request/response rid
  [END,  rid]                      end of body for rid

Only the dialing side issues requests on a connection; the accepting side
only serves them, so request IDs never collide.
"""

import asyncio
import itertools
import logging
import os
import socket
import struct
import time

import msgpack

from flud.identity import (NodeIdentity, PeerKey, auth_message, group_proof,
        peer_key_from_ssl)
from flud.protocol.FileOpMetrics import TransportCounters
from flud.protocol.NetSim import NetSim

logger = logging.getLogger("flud.rpc")

PROTOCOL = 2
REQ, RESP, ERR, DATA, END = range(5)
CHUNK = 256 * 1024
MAX_FRAME = 4 * 1024 * 1024
MAX_BODY = 64 * 1024 * 1024
MAX_BUFFERED_BODY = 8 * 1024 * 1024
MAX_PEER_REQUESTS = 128
REQUEST_DEADLINE = 120
HANDSHAKE_TIMEOUT = 10.0
DIAL_TIMEOUT = 5.0
IDLE_CLOSE_S = 300.0

_LEN = struct.Struct(">I")


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------

class RpcError(Exception):
    code = "error"

    def __init__(self, message="", code=None):
        super().__init__(message)
        if code is not None:
            self.code = code


class RpcNotFound(RpcError):
    code = "not_found"


class RpcBadRequest(RpcError):
    code = "bad_request"


class RpcConflict(RpcError):
    code = "conflict"


class RpcForbidden(RpcError):
    code = "forbidden"


class RpcConnectionError(ConnectionError):
    """Transport-level failure (connect, handshake, connection lost)."""


class RpcUnreachable(RpcConnectionError):
    """Couldn't connect to the peer at all."""


class PeerKeyMismatch(RpcConnectionError):
    pass


_ERRORS = {cls.code: cls for cls in (RpcError, RpcNotFound, RpcBadRequest,
        RpcConflict, RpcForbidden)}


def _error_from(code, message):
    return _ERRORS.get(code, RpcError)(message, code)


# --------------------------------------------------------------------------
# framing
# --------------------------------------------------------------------------

def _pack(frame):
    payload = msgpack.packb(frame, use_bin_type=True)
    if len(payload) > MAX_FRAME:
        raise RpcBadRequest("frame too large")
    return _LEN.pack(len(payload)) + payload


async def _read_frame(reader):
    header = await reader.readexactly(4)
    (length,) = _LEN.unpack(header)
    if length > MAX_FRAME:
        raise RpcConnectionError("frame too large (%d bytes)" % length)
    payload = await reader.readexactly(length)
    return msgpack.unpackb(payload, raw=False)


class BodyStream:
    """Async iterator over a streamed request/response body."""

    def __init__(self, idle_timeout=None):
        self._queue = asyncio.Queue()
        self._idle_timeout = idle_timeout
        self._done = False
        self.received = 0
        self._buffered = 0
        self._total = 0

    def _feed(self, chunk):
        if not isinstance(chunk, bytes) or not chunk or len(chunk) > CHUNK:
            raise RpcConnectionError("invalid body chunk")
        self._buffered += len(chunk)
        self._total += len(chunk)
        if (self._total > MAX_BODY or self._buffered > MAX_BUFFERED_BODY
                or self._queue.qsize() >= 256):
            raise RpcConnectionError("body limit exceeded")
        self._queue.put_nowait(chunk)

    def _end(self, exc=None):
        self._queue.put_nowait(exc if exc is not None else None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._done:
            raise StopAsyncIteration
        if self._idle_timeout:
            item = await asyncio.wait_for(self._queue.get(), self._idle_timeout)
        else:
            item = await self._queue.get()
        if item is None:
            self._done = True
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            self._done = True
            raise item
        self._buffered -= len(item)
        self.received += len(item)
        return item

    async def read_all(self):
        parts = []
        async for chunk in self:
            parts.append(chunk)
        return b"".join(parts)


async def _iter_body(body):
    """Normalizes a body source (bytes, file path wrapper, async/sync
    iterable of bytes) into an async iterator of <= CHUNK byte pieces."""
    if body is None:
        return
    if isinstance(body, (bytes, bytearray, memoryview)):
        view = memoryview(body)
        for off in range(0, len(view), CHUNK):
            yield bytes(view[off:off + CHUNK])
        return
    if isinstance(body, FileBody):
        with open(body.path, "rb") as f:
            if body.offset:
                f.seek(body.offset)
            remaining = body.length
            while remaining is None or remaining > 0:
                n = CHUNK if remaining is None else min(CHUNK, remaining)
                chunk = f.read(n)
                if not chunk:
                    break
                if remaining is not None:
                    remaining -= len(chunk)
                yield chunk
        return
    if hasattr(body, "__aiter__"):
        async for chunk in body:
            for off in range(0, len(chunk), CHUNK):
                yield chunk[off:off + CHUNK]
        return
    for chunk in body:
        for off in range(0, len(chunk), CHUNK):
            yield chunk[off:off + CHUNK]


class FileBody:
    """A body streamed from a file without reading it all into memory."""

    def __init__(self, path, offset=0, length=None):
        self.path = path
        self.offset = offset
        self.length = length


# --------------------------------------------------------------------------
# connection
# --------------------------------------------------------------------------

class RpcConnection:
    def __init__(self, reader, writer, peer_key, peer_addr, *, server=None,
            counters=None, netsim=None, advertised_port=None):
        self.reader = reader
        self.writer = writer
        self.peer_key = peer_key
        self.peer_addr = peer_addr              # (host, port) as dialed / observed
        self.advertised_port = advertised_port  # inbound peer's listen port
        self._server = server                   # RpcServer if accepting side
        self._counters = counters
        self._netsim = netsim
        self._wlock = asyncio.Lock()
        self._rids = itertools.count(1)
        self._pending = {}
        self._streams = {}
        self._tasks = set()
        self._closed = False
        self._close_exc = None
        self.last_used = time.monotonic()
        self.inflight = 0
        self._reader_task = asyncio.get_running_loop().create_task(self._read_loop())

    @property
    def closed(self):
        return self._closed

    def _count(self, key, amount=1):
        if self._counters is not None:
            self._counters.add(key, amount)

    async def _send(self, frame):
        data = _pack(frame)
        async with self._wlock:
            if self._closed:
                raise RpcConnectionError("connection closed")
            self.writer.write(data)
            await self.writer.drain()
        self._count("bytes_sent", len(data))

    async def _send_body(self, rid, body):
        async for chunk in _iter_body(body):
            if self._server is not None and self._netsim is not None:
                await self._netsim.transmit(len(chunk))
            await self._send([DATA, rid, chunk])
        await self._send([END, rid])

    # -- client side ---------------------------------------------------------
    async def request(self, method, args=None, body=None, timeout=None,
            body_idle_timeout=30.0):
        """Sends a request; returns (result, BodyStream|None)."""
        if self._closed:
            raise RpcConnectionError(str(self._close_exc or "connection closed"))
        rid = next(self._rids)
        args = dict(args or {})
        if body is not None:
            args["_body"] = True
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        self._count("requests")
        self._count("req " + method)
        self.inflight += 1
        self.last_used = time.monotonic()
        try:
            await self._send([REQ, rid, method, args])
            if body is not None:
                await self._send_body(rid, body)
            if timeout is not None:
                result = await asyncio.wait_for(asyncio.shield(fut), timeout)
            else:
                result = await fut
        except BaseException:
            self._pending.pop(rid, None)
            self._streams.pop(rid, None)
            raise
        finally:
            self.inflight -= 1
            self.last_used = time.monotonic()
        result, stream = result
        if stream is not None:
            stream._idle_timeout = body_idle_timeout
        return result, stream

    async def call(self, method, args=None, body=None, timeout=None):
        """request() for calls without a response body."""
        result, stream = await self.request(method, args, body, timeout)
        if stream is not None:
            await stream.read_all()
        return result

    # -- read loop -----------------------------------------------------------
    async def _read_loop(self):
        try:
            while True:
                frame = await _read_frame(self.reader)
                kind = frame[0]
                rid = frame[1]
                if kind == DATA:
                    chunk = frame[2]
                    self._count("bytes_received", len(chunk) + 16)
                    if self._server is not None and self._netsim is not None:
                        # emulated access-link capacity for inbound bodies
                        await self._netsim.transmit(len(chunk))
                    stream = self._streams.get(rid)
                    if stream is not None:
                        stream._feed(chunk)
                elif kind == END:
                    stream = self._streams.pop(rid, None)
                    if stream is not None:
                        stream._end()
                elif kind == RESP:
                    self._count("bytes_received", 64)
                    result = frame[2]
                    stream = None
                    if isinstance(result, dict) and result.pop("_body", False):
                        # the stream object travels with the result: DATA
                        # and END frames may all be processed before the
                        # requesting task gets to run
                        stream = BodyStream()
                        self._streams[rid] = stream
                    fut = self._pending.pop(rid, None)
                    if fut is not None and not fut.done():
                        fut.set_result((result, stream))
                    # (if the requester gave up, any body is buffered and
                    # dropped at END)
                elif kind == ERR:
                    fut = self._pending.pop(rid, None)
                    if fut is not None and not fut.done():
                        fut.set_exception(_error_from(frame[2], frame[3]))
                elif kind == REQ:
                    if self._server is None:
                        raise RpcConnectionError("unexpected request from server side")
                    if len(self._tasks) >= MAX_PEER_REQUESTS or rid in self._streams:
                        raise RpcConnectionError("request limit exceeded")
                    method, args = frame[2], frame[3] or {}
                    body = None
                    if args.pop("_body", False):
                        body = BodyStream(idle_timeout=60.0)
                        self._streams[rid] = body
                    task = asyncio.get_running_loop().create_task(
                            self._serve_with_deadline(rid, method, args, body))
                    self._tasks.add(task)
                    task.add_done_callback(self._request_done)
                else:
                    raise RpcConnectionError("unknown frame type %r" % kind)
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            self._shutdown(RpcConnectionError("connection lost: %s" % (exc or exc.__class__.__name__)))
        except asyncio.CancelledError:
            self._shutdown(RpcConnectionError("connection closed"))
            raise
        except Exception as exc:  # protocol violation
            logger.warning("rpc protocol error from %s: %s", self.peer_addr, exc)
            self._shutdown(RpcConnectionError("protocol error: %s" % exc))

    def _request_done(self, task):
        self._tasks.discard(task)
        if not task.cancelled() and isinstance(task.exception(), TimeoutError):
            self._shutdown(RpcConnectionError("request deadline exceeded"))

    # -- server side ---------------------------------------------------------
    async def _serve_with_deadline(self, rid, method, args, body):
        async with asyncio.timeout(REQUEST_DEADLINE):
            await self._serve(rid, method, args, body)

    async def _serve(self, rid, method, args, body):
        server = self._server
        try:
            handler = server.handlers.get(method)
            if handler is None:
                raise RpcBadRequest("unknown method %r" % method)
            if self._netsim is not None:
                await self._netsim.request_delay(method in server.dht_methods)
            outcome = await handler(self, args, body)
            if body is not None and not body._done:
                # drain any unread request body
                async for _ in body:
                    pass
            resp_body = None
            if isinstance(outcome, tuple):
                outcome, resp_body = outcome
            if outcome is None:
                outcome = {}
            if resp_body is not None:
                outcome["_body"] = True
            await self._send([RESP, rid, outcome])
            if resp_body is not None:
                await self._send_body(rid, resp_body)
        except RpcError as exc:
            await self._send_quiet([ERR, rid, exc.code, str(exc)])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("rpc handler %s failed", method)
            await self._send_quiet([ERR, rid, "error", "%s: %s" % (exc.__class__.__name__, exc)])
        finally:
            self._streams.pop(rid, None)

    async def _send_quiet(self, frame):
        try:
            await self._send(frame)
        except Exception:
            pass

    # -- teardown ------------------------------------------------------------
    def _shutdown(self, exc):
        if self._closed:
            return
        self._closed = True
        self._close_exc = exc
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()
        for task in tuple(self._tasks):
            task.cancel()
        for stream in self._streams.values():
            stream._end(exc)
        self._streams.clear()
        try:
            self.writer.close()
        except Exception:
            pass

    async def close(self):
        self._shutdown(RpcConnectionError("connection closed"))
        if self._reader_task is not asyncio.current_task():
            self._reader_task.cancel()
        for task in list(self._tasks):
            task.cancel()
        try:
            await self.writer.wait_closed()
        except Exception:
            pass


# --------------------------------------------------------------------------
# handshake
# --------------------------------------------------------------------------

async def _client_handshake(reader, writer, identity, listen_port, group_secret,
        expected_key=None):
    ssl_object = writer.get_extra_info("ssl_object")
    peer_key = peer_key_from_ssl(ssl_object)
    if expected_key is not None and PeerKey.from_wire(expected_key) != peer_key:
        raise PeerKeyMismatch("peer key mismatch: expected %s, got %s"
                % (PeerKey.from_wire(expected_key).id()[:16], peer_key.id()[:16]))
    hello = await _read_frame(reader)
    if not (isinstance(hello, dict) and hello.get("t") == "hello"):
        raise RpcConnectionError("bad handshake hello")
    if hello.get("v") != PROTOCOL:
        raise RpcConnectionError("protocol version mismatch (%r)" % hello.get("v"))
    nonce = hello["nonce"]
    sig = identity.sign(auth_message(peer_key.pub, nonce, identity.pub, listen_port))
    writer.write(_pack({
        "t": "auth", "pub": identity.pub, "port": int(listen_port),
        "group": group_proof(identity.pub.hex(), group_secret), "sig": sig,
    }))
    await writer.drain()
    ok = await _read_frame(reader)
    if not (isinstance(ok, dict) and ok.get("t") == "ok"):
        reason = ok.get("reason") if isinstance(ok, dict) else ok
        raise RpcConnectionError("handshake rejected: %s" % reason)
    return peer_key


async def _server_handshake(reader, writer, identity, group_secret):
    nonce = os.urandom(32)
    writer.write(_pack({"t": "hello", "v": PROTOCOL, "nonce": nonce}))
    await writer.drain()
    auth = await _read_frame(reader)
    if not (isinstance(auth, dict) and auth.get("t") == "auth"):
        raise RpcConnectionError("bad handshake auth")
    peer = PeerKey(auth["pub"])
    port = int(auth["port"])
    reason = None
    if not peer.verify(auth["sig"], auth_message(identity.pub, nonce, peer.pub, port)):
        reason = "bad signature"
    elif auth.get("group") != group_proof(peer.pub.hex(), group_secret):
        reason = "group challenge failed"
    if reason:
        writer.write(_pack({"t": "err", "reason": reason}))
        await writer.drain()
        raise RpcConnectionError("handshake rejected (%s)" % reason)
    writer.write(_pack({"t": "ok"}))
    await writer.drain()
    return peer, port


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------

class RpcServer:
    def __init__(self, identity, group_secret, tls_dir, handlers, *,
            dht_methods=(), on_connect=None, counters=None, netsim=None):
        self.identity = identity
        self.group_secret = group_secret
        self.handlers = dict(handlers)
        self.dht_methods = frozenset(dht_methods)
        self.on_connect = on_connect
        self.counters = counters
        self.netsim = netsim
        self._ssl = identity.server_ssl_context(tls_dir)
        self._server = None
        self._conns = set()

    async def start(self, host, port):
        self._server = await asyncio.start_server(
                self._accept, host, port, ssl=self._ssl,
                ssl_handshake_timeout=HANDSHAKE_TIMEOUT, limit=MAX_FRAME * 2)
        return self

    async def _accept(self, reader, writer):
        addr = writer.get_extra_info("peername") or ("0.0.0.0", 0)
        try:
            peer, port = await asyncio.wait_for(
                    _server_handshake(reader, writer, self.identity, self.group_secret),
                    HANDSHAKE_TIMEOUT)
        except Exception as exc:
            logger.info("inbound handshake from %s failed: %s", addr, exc)
            writer.close()
            return
        if sum(conn.peer_key == peer for conn in self._conns) >= 4:
            writer.close()
            return
        conn = RpcConnection(reader, writer, peer, (addr[0], addr[1]),
                server=self, counters=self.counters, netsim=self.netsim,
                advertised_port=port)
        self._conns.add(conn)
        conn._reader_task.add_done_callback(lambda _t: self._conns.discard(conn))
        if self.on_connect is not None:
            try:
                self.on_connect(conn)
            except Exception:
                logger.exception("on_connect hook failed")

    async def stop(self):
        if self._server is not None:
            self._server.close()
        for conn in list(self._conns):
            await conn.close()
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 5)
            except Exception:
                pass


# --------------------------------------------------------------------------
# client connection pool
# --------------------------------------------------------------------------

class PeerPool:
    """One persistent connection per peer address, dialed lazily and shared
    by every concurrent request to that peer."""

    def __init__(self, identity, group_secret, listen_port, *, counters=None,
            netsim=None, known_key=None, require_pin=False):
        self.identity = identity
        self.group_secret = group_secret
        self.listen_port = listen_port
        self.counters = counters if counters is not None else TransportCounters()
        self.netsim = netsim if netsim is not None else NetSim()
        self._ssl = NodeIdentity.client_ssl_context()
        self._known_key = known_key
        self._require_pin = require_pin
        self._conns = {}
        self._dialing = {}
        self._reaper = None

    def _key(self, host, port):
        return (host, int(port))

    async def get(self, host, port, expected_key=None):
        key = self._key(host, port)
        conn = self._conns.get(key)
        if expected_key is None and conn is not None and not conn.closed:
            # an open connection was pinned when it was dialed
            return conn
        if expected_key is None and self._known_key is not None:
            expected_key = self._known_key(host, port)
        if expected_key is None and self._require_pin:
            raise PeerKeyMismatch("no trusted peer key for %s:%s" % (host, port))
        if conn is not None and not conn.closed:
            if expected_key is not None and PeerKey.from_wire(expected_key) != conn.peer_key:
                raise PeerKeyMismatch("peer at %s:%s now has key %s"
                        % (host, port, conn.peer_key.id()[:16]))
            return conn
        dialing = self._dialing.get(key)
        if dialing is None:
            dialing = asyncio.get_running_loop().create_task(
                    self._dial(host, int(port), expected_key))
            self._dialing[key] = dialing
            dialing.add_done_callback(lambda _t, k=key: self._dialing.pop(k, None))
        conn = await asyncio.shield(dialing)
        if expected_key is not None and PeerKey.from_wire(expected_key) != conn.peer_key:
            raise PeerKeyMismatch("peer at %s:%s has key %s"
                    % (host, port, conn.peer_key.id()[:16]))
        return conn

    async def _dial(self, host, port, expected_key):
        self.counters.add("tcp_connects")
        try:
            # emulated WAN: TCP handshake + TLS 1.3 + signed auth ~= 3 RTTs
            for _ in range(3):
                await self.netsim.connect_delay()
            reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port, ssl=self._ssl,
                        ssl_handshake_timeout=HANDSHAKE_TIMEOUT,
                        limit=MAX_FRAME * 2),
                    DIAL_TIMEOUT)
        except (OSError, asyncio.TimeoutError, ConnectionError) as exc:
            raise RpcUnreachable("connect to %s:%d failed: %s"
                    % (host, port, exc or exc.__class__.__name__)) from exc
        try:
            peer_key = await asyncio.wait_for(
                    _client_handshake(reader, writer, self.identity,
                        self.listen_port, self.group_secret, expected_key),
                    HANDSHAKE_TIMEOUT)
        except PeerKeyMismatch:
            writer.close()
            raise
        except Exception as exc:
            writer.close()
            raise RpcConnectionError("handshake with %s:%d failed: %s"
                    % (host, port, exc or exc.__class__.__name__)) from exc
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        conn = RpcConnection(reader, writer, peer_key, (host, port),
                counters=self.counters)
        self._conns[self._key(host, port)] = conn
        self._ensure_reaper()
        return conn

    async def request(self, host, port, method, args=None, *, body=None,
            timeout=None, expected_key=None, body_idle_timeout=30.0):
        conn = await self.get(host, port, expected_key)
        try:
            return await conn.request(method, args, body=body, timeout=timeout,
                    body_idle_timeout=body_idle_timeout)
        except RpcConnectionError:
            self._drop(conn)
            raise

    async def call(self, host, port, method, args=None, *, body=None,
            timeout=None, expected_key=None):
        result, stream = await self.request(host, port, method, args, body=body,
                timeout=timeout, expected_key=expected_key)
        if stream is not None:
            await stream.read_all()
        return result

    def _drop_addr(self, host, port):
        conn = self._conns.get(self._key(host, port))
        if conn is not None and conn.closed:
            self._conns.pop(self._key(host, port), None)

    def _drop(self, conn):
        key = self._key(*conn.peer_addr)
        if self._conns.get(key) is conn:
            self._conns.pop(key, None)

    def _ensure_reaper(self):
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.get_running_loop().create_task(self._reap())

    async def _reap(self):
        while self._conns:
            await asyncio.sleep(IDLE_CLOSE_S / 4)
            now = time.monotonic()
            for key, conn in list(self._conns.items()):
                if conn.closed or (conn.inflight == 0
                        and now - conn.last_used > IDLE_CLOSE_S):
                    self._conns.pop(key, None)
                    await conn.close()

    def connection_count(self):
        return sum(1 for c in self._conns.values() if not c.closed)

    async def close(self):
        if self._reaper is not None:
            self._reaper.cancel()
        for conn in list(self._conns.values()):
            await conn.close()
        self._conns.clear()
