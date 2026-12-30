"""Unit tests for the flud RPC transport (flud/protocol/rpc.py)."""

import asyncio
import os

import pytest

from flud.identity import NodeIdentity, PeerKey, group_proof
from flud.protocol import rpc


def _run(coro):
    return asyncio.run(coro)


async def _start_server(tmp_path, handlers, group="g1"):
    ident = NodeIdentity.generate()
    server = rpc.RpcServer(ident, group, str(tmp_path / "tls"), handlers)
    await server.start("127.0.0.1", 0)
    port = server._server.sockets[0].getsockname()[1]
    return ident, server, port


def _handlers():
    async def echo(conn, args, body):
        return {"echo": args.get("x"), "peer": conn.peer_key.id(),
                "port": conn.advertised_port}

    async def upload(conn, args, body):
        data = await body.read_all()
        return {"n": len(data), "sum": sum(data[:1000])}

    async def download(conn, args, body):
        n = args["n"]
        return {"n": n}, os.urandom(n)

    async def slow(conn, args, body):
        await asyncio.sleep(args.get("s", 0.2))
        return {"slept": True}

    async def notfound(conn, args, body):
        raise rpc.RpcNotFound("nope")

    return {"echo": echo, "upload": upload, "download": download,
            "slow": slow, "notfound": notfound}


def test_identity_roundtrip(tmp_path):
    path = str(tmp_path / "id.key")
    a = NodeIdentity.load_or_create(path)
    b = NodeIdentity.load_or_create(path)
    assert a.node_id == b.node_id
    assert a.peer_key.id() == a.node_id
    sig = a.sign(b"msg")
    assert PeerKey.from_wire(a.peer_key.wire()).verify(sig, b"msg")
    assert not a.peer_key.verify(sig, b"other")


def test_rpc_call_stream_and_errors(tmp_path):
    async def scenario():
        sident, server, port = await _start_server(tmp_path, _handlers())
        cident = NodeIdentity.generate()
        pool = rpc.PeerPool(cident, "g1", 4242)
        try:
            res = await pool.call("127.0.0.1", port, "echo", {"x": 7},
                    expected_key=sident.peer_key.wire())
            assert res == {"echo": 7, "peer": cident.node_id, "port": 4242}

            payload = os.urandom(3 * rpc.CHUNK + 123)
            res = await pool.call("127.0.0.1", port, "upload", body=payload)
            assert res == {"n": len(payload), "sum": sum(payload[:1000])}

            res, stream = await pool.request("127.0.0.1", port, "download",
                    {"n": 2 * rpc.CHUNK + 5})
            data = await stream.read_all()
            assert len(data) == 2 * rpc.CHUNK + 5 == res["n"]

            with pytest.raises(rpc.RpcNotFound):
                await pool.call("127.0.0.1", port, "notfound")
            with pytest.raises(rpc.RpcBadRequest):
                await pool.call("127.0.0.1", port, "nosuchmethod")
            # all of the above reused one connection
            assert pool.counters.snapshot()["tcp_connects"] == 1
        finally:
            await pool.close()
            await server.stop()

    _run(scenario())


def test_rpc_multiplexes_concurrent_requests(tmp_path):
    async def scenario():
        _, server, port = await _start_server(tmp_path, _handlers())
        pool = rpc.PeerPool(NodeIdentity.generate(), "g1", 1)
        try:
            t0 = asyncio.get_running_loop().time()
            results = await asyncio.gather(*[
                pool.call("127.0.0.1", port, "slow", {"s": 0.3}) for _ in range(20)])
            elapsed = asyncio.get_running_loop().time() - t0
            assert all(r == {"slept": True} for r in results)
            # concurrent on one connection, not serialized (20 x 0.3s)
            assert elapsed < 1.5
            assert pool.counters.snapshot()["tcp_connects"] == 1
        finally:
            await pool.close()
            await server.stop()

    _run(scenario())


def test_rpc_rejects_wrong_group_and_pins_peer_key(tmp_path):
    async def scenario():
        sident, server, port = await _start_server(tmp_path, _handlers(), group="g1")
        try:
            outsider = rpc.PeerPool(NodeIdentity.generate(), "other-group", 1)
            with pytest.raises(rpc.RpcConnectionError):
                await outsider.call("127.0.0.1", port, "echo")
            await outsider.close()

            member = rpc.PeerPool(NodeIdentity.generate(), "g1", 1)
            with pytest.raises(rpc.PeerKeyMismatch):
                await member.call("127.0.0.1", port, "echo",
                        expected_key=NodeIdentity.generate().peer_key.wire())
            await member.close()
        finally:
            await server.stop()

    _run(scenario())


def test_rpc_timeout_and_connection_loss(tmp_path):
    async def scenario():
        _, server, port = await _start_server(tmp_path, _handlers())
        pool = rpc.PeerPool(NodeIdentity.generate(), "g1", 1)
        try:
            with pytest.raises(asyncio.TimeoutError):
                await pool.call("127.0.0.1", port, "slow", {"s": 2}, timeout=0.2)
            # connection still usable after a timed-out request
            assert (await pool.call("127.0.0.1", port, "echo", {"x": 1}))["echo"] == 1
            pending = asyncio.ensure_future(
                    pool.call("127.0.0.1", port, "slow", {"s": 5}))
            await asyncio.sleep(0.1)
            await server.stop()
            with pytest.raises(rpc.RpcConnectionError):
                await pending
        finally:
            await pool.close()

    _run(scenario())


def test_rpc_small_response_bodies_are_never_lost(tmp_path):
    """Regression: a small response body's DATA and END frames can be read
    before the requesting task resumes; the body must still be delivered."""
    async def scenario():
        _, server, port = await _start_server(tmp_path, _handlers())
        pool = rpc.PeerPool(NodeIdentity.generate(), "g1", 1)
        try:
            async def one(n):
                res, stream = await pool.request("127.0.0.1", port, "download", {"n": n})
                return len(await stream.read_all())
            sizes = [1, 7, 100, 1000, 5000] * 20
            got = await asyncio.gather(*[one(n) for n in sizes])
            assert got == sizes
        finally:
            await pool.close()
            await server.stop()

    _run(scenario())


def test_block_namespace_and_ownership(tmp_path):
    from flud.codec import share_key
    from flud.protocol.BlockStore import BadKey, BlockStore, QuotaExceeded

    store = BlockStore(str(tmp_path), owner_quota=7)
    try:
        for filename in ("blocks.db", "blocks.db-wal", ".state", "blocks.db-shm"):
            with pytest.raises(BadKey):
                store.exists(filename)
            with pytest.raises(BadKey):
                store.delete(filename, "other")
        assert (tmp_path / ".state" / "blocks.db").is_file()

        async def chunks():
            yield b"payload"

        key = share_key(b"payload")
        assert _run(store.put_stream(key, chunks(), "owner"))
        assert not store.delete(key, "other")

        async def extra():
            yield b"x"

        with pytest.raises(QuotaExceeded):
            _run(store.put_stream(share_key(b"x"), extra(), "owner"))
        assert not store.exists(share_key(b"x"))
        assert store.exists(key)
        assert store.delete(key, "owner")
    finally:
        store.close()


def test_rpc_body_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(rpc, "MAX_BODY", rpc.CHUNK)

    async def scenario():
        identity, server, port = await _start_server(tmp_path, _handlers())
        pool = rpc.PeerPool(NodeIdentity.generate(), "g1", 4242)
        try:
            with pytest.raises(rpc.RpcConnectionError):
                await pool.call("127.0.0.1", port, "upload",
                        body=b"x" * (rpc.CHUNK + 1), timeout=2,
                        expected_key=identity.peer_key)
        finally:
            await pool.close()
            await server.stop()

    _run(scenario())


def test_recovery_credentials_are_authenticated(tmp_path):
    from cryptography.exceptions import InvalidTag
    from flud.FludCrypto import generateKeys
    from flud.RecoveryCredentials import (decrypt_credentials, encrypt_credentials,
                                          export_credentials, restore_credentials)
    from flud.fencode import fdecode, fencode

    identity = NodeIdentity.generate()
    old = tmp_path / "original"
    identity.save(old)
    _, rsa = generateKeys()
    credentials = rsa.exportPrivateKey()
    credentials.update(id=old.read_text(), g="a private group secret for recovery")
    bundle = encrypt_credentials(credentials, "a test recovery passphrase")
    home = tmp_path / "recovered"
    assert restore_credentials(home, bundle, "a test recovery passphrase") == identity.node_id
    assert NodeIdentity.load_or_create(home / "identity.key").node_id == identity.node_id
    offline = tmp_path / "bundle"
    export_credentials(home, offline, "a second recovery passphrase")
    assert restore_credentials(tmp_path / "second", offline.read_text(),
                               "a second recovery passphrase") == identity.node_id
    with pytest.raises(FileExistsError):
        restore_credentials(home, bundle, "a test recovery passphrase")

    raw = bytearray(fdecode(bundle))
    raw[-1] ^= 1
    with pytest.raises(InvalidTag):
        decrypt_credentials(fencode(bytes(raw)), "a test recovery passphrase")


def test_required_peer_pin_is_checked_before_dial(tmp_path):
    async def scenario():
        identity, server, port = await _start_server(tmp_path, _handlers())
        pool = rpc.PeerPool(NodeIdentity.generate(), "g1", 4242, require_pin=True)
        try:
            with pytest.raises(rpc.PeerKeyMismatch):
                await pool.get("127.0.0.1", port)
            assert not server._conns
            conn = await pool.get("127.0.0.1", port, expected_key=identity.peer_key)
            assert conn.peer_key == identity.peer_key
        finally:
            await pool.close()
            await server.stop()

    _run(scenario())


def test_pinned_pool_reuses_open_connection_without_lookup(tmp_path):
    async def scenario():
        identity, server, port = await _start_server(tmp_path, _handlers())
        lookups = []

        def known(host, p):
            lookups.append((host, p))
            return None

        pool = rpc.PeerPool(NodeIdentity.generate(), "g1", 4242,
                known_key=known, require_pin=True)
        try:
            conn = await pool.get("127.0.0.1", port, expected_key=identity.peer_key)
            # the connection was pinned when dialed: no key needed to reuse it
            assert await pool.get("127.0.0.1", port) is conn
            assert lookups == []
        finally:
            await pool.close()
            await server.stop()

    _run(scenario())


def test_value_store_batch_rechecks_admission_against_current_value(tmp_path):
    from flud.protocol.BlockStore import ValueStore

    store = ValueStore(str(tmp_path / "dht"))
    seen = []

    def check(key, old):
        seen.append((key, old))
        return "stale" if old == b"v2" else None

    assert store.put_many([(1, "v1"), (2, "v2")], "peer", check) == [None, None]
    assert store.get(1) == b"v1" and store.get(2) == b"v2"
    # a value is re-checked against what is stored when it is committed
    assert store.put_many([(1, "v3"), (2, "v3")], "peer", check) == [None, "stale"]
    assert store.get(1) == b"v3" and store.get(2) == b"v2"
    assert (2, b"v2") in seen
    assert not [p for p in os.listdir(store.dir) if ".tmp-" in p]


def test_concurrent_block_commits_respect_quota_and_survive_delete(tmp_path):
    """Block commits fsync outside the store lock: the quota check reserves
    space so concurrent commits can't overshoot it, and a delete that drops
    the last owner leaves alone a block file a commit is installing."""
    from flud.codec import share_key
    from flud.protocol.BlockStore import BlockStore, QuotaExceeded

    store = BlockStore(str(tmp_path / "blocks"), owner_quota=10 * 100)
    try:
        payloads = [os.urandom(100) for _ in range(16)]

        async def put(data):
            async def chunks():
                yield data
            try:
                return await store.put_stream(share_key(data), chunks(), "peer")
            except QuotaExceeded:
                return None

        async def all_puts():
            return await asyncio.gather(*map(put, payloads))

        results = _run(all_puts())
        stored = [d for d, r in zip(payloads, results) if r is not None]
        assert len(stored) == 10
        assert all(store.exists(share_key(d)) for d in stored)
        assert not store._reserved and not store._committing

        # last owner deleted while another commit of the block is in flight
        key = share_key(stored[0])
        store._committing[key] = 1
        assert not store.delete(key, "peer")
        assert store.exists(key)
        del store._committing[key]
    finally:
        store.close()
