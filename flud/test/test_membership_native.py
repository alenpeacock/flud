"""Tests for membership (address book + gossip), one-hop DHT routing and
batched publishing (flud/protocol/Membership.py, Publisher.py)."""

import asyncio
import os

import pytest

from flud.async_runtime import maybe_await
from flud.protocol import Membership
from flud.protocol.DHTMetrics import DHTMetricsCollector
from flud.protocol.Publisher import publisher

pytestmark = pytest.mark.integration


def _run(coro):
    return asyncio.run(coro)


async def _on(node, coro):
    return await maybe_await(node.async_runtime.submit(coro))


def _gossip_rounds(cluster, rounds=4):
    for _ in range(rounds):
        for nd in cluster.nodes:
            _run(_on(nd, Membership.gossip_once(nd)))


def test_gossip_converges_on_full_membership(fresh_cluster):
    _gossip_rounds(fresh_cluster)
    ids = {nd.config.nodeID for nd in fresh_cluster.nodes}
    for nd in fresh_cluster.nodes:
        known = set(nd.address_book.entries)
        assert ids <= known, (nd.config.port, len(ids - known))


def test_one_hop_lookup_finds_value_in_one_round(fresh_cluster, monkeypatch):
    monkeypatch.setenv("FLUD_ONEHOP_MIN_VIEW", "4")
    _gossip_rounds(fresh_cluster)
    writer = fresh_cluster.nodes[1]
    reader = fresh_cluster.nodes[-1]
    key = int.from_bytes(os.urandom(32), "big")
    _run(writer.client.k_store(key, {"hello": "world"}))
    reader.dht_cache._store.clear()
    metrics = DHTMetricsCollector()
    value = _run(reader.client.k_find_value(key, metrics=metrics))
    assert value is not None
    op = metrics.operations[-1]
    # one-hop: the k closest known nodes are asked at once; a value comes
    # back from the first round instead of after ~log N sequential rounds
    assert op.round_count <= 2, op.round_count


def test_publisher_batches_one_rpc_per_target_node(fresh_cluster, monkeypatch):
    monkeypatch.setenv("FLUD_ONEHOP_MIN_VIEW", "4")
    _gossip_rounds(fresh_cluster)
    node = fresh_cluster.client
    keys = [int.from_bytes(os.urandom(32), "big") for _ in range(60)]
    before = node.counters.snapshot()

    async def _publish():
        pub = publisher(node)
        for i, key in enumerate(keys):
            pub.enqueue(key, {"i": i})
        return await pub.flush()

    failed = _run(_on(node, _publish()))
    assert failed == {}
    after = node.counters.snapshot()
    batches = after.get("req store_value_many", 0) - before.get("req store_value_many", 0)
    # 60 values x k replicas, but at most one batch RPC per storage node
    assert 0 < batches <= len(fresh_cluster.nodes)
    # and every value is readable from another node
    other = fresh_cluster.nodes[2]
    for i in (0, 17, 59):
        other.dht_cache._store.clear()
        got = _run(other.client.k_find_value(keys[i]))
        assert got is not None


def test_address_book_survives_restart(tmp_path, monkeypatch):
    from flud.test._standalone import start_test_node
    from flud.test.conftest import _start_cluster, _stop_nodes

    (tmp_path / "c").mkdir()
    cluster = _start_cluster(tmp_path / "c", 5, 18300)
    try:
        _gossip_rounds(cluster, rounds=2)
        victim = cluster.nodes[2]
        home = victim.config.fludhome
        port = victim.config.port
        known_before = set(victim.address_book.entries)
        victim.stop()
        cluster.nodes.remove(victim)
        monkeypatch.setenv("FLUDHOME", home)
        revived = start_test_node(port)
        cluster.nodes.append(revived)
        # routable immediately, without contacting a gateway
        known_after = set(revived.address_book.entries)
        assert known_before <= known_after
        assert len(revived.config.routing.knownExternalNodes()) >= 3
    finally:
        _stop_nodes(cluster.nodes)


def test_publisher_splits_batches_by_wire_size(flud_node):
    from flud.protocol.rpc import MAX_FRAME

    node = flud_node
    keys = list(range(256))
    payload = b"x" * (MAX_FRAME // len(keys))
    before = node.counters.snapshot().get("req store_value_many", 0)

    async def publish():
        pub = publisher(node)
        for key in keys:
            pub.enqueue(key, {"payload": payload})
        return await pub.flush()

    assert _run(_on(node, publish())) == {}
    after = node.counters.snapshot()["req store_value_many"]
    assert after - before > 1
    assert all(node.rpc_handlers.values.get(key) is not None for key in keys)


def test_private_network_bootstrap_and_commit_require_pinned_peer(tmp_path, monkeypatch):
    from flud import FludFileOperations
    from flud.test._standalone import start_test_node

    monkeypatch.delenv("FLUD_TEST_MODE")
    monkeypatch.delenv("FLUD_GATEWAY_KEY", raising=False)
    monkeypatch.setenv("FLUD_GROUP_SECRET", "test-private-network-secret-7368d9eb")
    monkeypatch.setenv("FLUDHOME", str(tmp_path / "gateway"))
    gateway = start_test_node(18420)
    try:
        monkeypatch.setenv("FLUDHOME", str(tmp_path / "client"))
        client = start_test_node(18421)
        try:
            with pytest.raises(ValueError, match="FLUD_GATEWAY_KEY"):
                _run(_on(client, client._async_connectViaGateway("127.0.0.1", 18420)))
            source = tmp_path / "payload.txt"
            source.write_bytes(b"inline file on a private network")
            _run(FludFileOperations.store_file(client, str(source)))
            with pytest.raises(RuntimeError, match="snapshot values"):
                _run(FludFileOperations.update_manifest(client))
            assert client.config.manifest_cas is None

            monkeypatch.setenv("FLUD_GATEWAY_KEY", gateway.config.identity.peer_key.wire())
            _run(_on(client, client._async_connectViaGateway("127.0.0.1", 18420)))
            published = _run(FludFileOperations.update_manifest(client))
            assert published["root"] == _run(FludFileOperations.retrieve_manifest(client))["root"]
        finally:
            client.stop()
    finally:
        gateway.stop()
