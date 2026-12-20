"""Tests for noticing disappeared storage nodes and repairing what they held
(flud/HolderMonitor.py, SegmentIndex holder tracking, repair_segment)."""

import asyncio
import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from flud import FileStore, HolderMonitor
from flud.async_runtime import maybe_await


def _on(node, coro):
    async def _go():
        return await maybe_await(node.async_runtime.submit(coro))
    return asyncio.run(_go())


def _desc(si, nids):
    return {"si": si, "len": 10, "k": 1, "n": len(nids),
            "shares": [[i, "key%d" % i, nid] for i, nid in enumerate(nids)]}


# --------------------------------------------------------------------------
# index
# --------------------------------------------------------------------------

def test_index_maps_holders_to_segments(tmp_path):
    index = FileStore.SegmentIndex(str(tmp_path))
    index.put(_desc("s1", ["a", "b"]))
    index.put(_desc("s2", ["b", "c"]))
    assert sorted(index.holders()) == ["a", "b", "c"]
    assert set(index.held_by({"b"})) == {"s1", "s2"}
    # most endangered first
    assert index.held_by({"b", "c"}) == ["s2", "s1"]
    # moving a share updates the mapping, and empty holders are forgotten
    index.put(_desc("s2", ["b", "d"]))
    assert index.held_by({"c"}) == []
    assert sorted(index.holders()) == ["a", "b", "d"]
    assert index.get("s2")["shares"][1][2] == "d"


def test_gone_needs_grace_period_and_repeated_misses(tmp_path):
    index = FileStore.SegmentIndex(str(tmp_path))
    index.put(_desc("s1", ["a", "b"]))
    grace = FileStore.NODE_GRACE_S
    # many misses, but not for long enough
    for t in range(10):
        index.note_holder("a", False, 1000 + t)
    assert index.gone(1000 + grace - 1) == set()
    # long enough, but too few checks (e.g. we were offline in between)
    index.note_holder("b", False, 1000)
    index.note_holder("b", False, 1000 + grace)
    assert index.gone(1000 + grace) == {"a"}
    assert index.would_be_gone("b", 1000 + grace)
    # the clock survives a restart, and one success resets it
    index.close()
    index = FileStore.SegmentIndex(str(tmp_path))
    assert index.gone(1000 + grace) == {"a"}
    index.note_holder("a", True, 1000 + grace)
    index.note_holder("a", False, 1001 + grace)
    assert index.gone(1001 + grace) == set()


def test_index_without_holder_tables_is_backfilled(tmp_path):
    index = FileStore.SegmentIndex(str(tmp_path))
    index.put(_desc("s1", ["a", "b"]))
    index.close()
    db = sqlite3.connect(tmp_path / "segments.db")
    db.executescript("DROP TABLE holders; DROP TABLE seg_holders; PRAGMA user_version=0;")
    db.close()
    index = FileStore.SegmentIndex(str(tmp_path))
    assert index.held_by({"a"}) == ["s1"]


# --------------------------------------------------------------------------
# cluster
# --------------------------------------------------------------------------

@pytest.fixture
def stored(fresh_cluster, tmp_path, monkeypatch):
    """A file of several 2-of-4 segments, and a holder of some of them."""
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 64 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    monkeypatch.setattr(FileStore, "CODE_K", 2)
    monkeypatch.setattr(FileStore, "CODE_N", 4)
    node = fresh_cluster.client
    path = tmp_path / "f.bin"
    path.write_bytes(os.urandom(12 * 64 * 1024))
    key, _ = _on(node, FileStore.store_file(node, str(path)))
    index = FileStore.state(node).index
    victim = next(nd for nd in fresh_cluster.nodes[1:-1]
            if index.held_by({nd.config.nodeID}))
    return fresh_cluster, node, index, victim, path, key


def _stop(cluster, victim):
    victim.stop()
    cluster.nodes.remove(victim)


def _shares(index, sis):
    return {si: index.get(si)["shares"] for si in sis}


@pytest.mark.integration
def test_disappeared_node_is_repaired_only_after_grace(stored, monkeypatch):
    cluster, node, index, victim, path, key = stored
    vid = victim.config.nodeID
    affected = index.held_by({vid})
    original = _shares(index, affected)
    _stop(cluster, victim)

    for _ in range(3):
        assert _on(node, HolderMonitor.check_holders(node)) == set()
    # within the grace period the random audit leaves its shares alone too
    assert _on(node, FileStore.repair_once(node, sample=100))["repaired"] == 0
    assert _shares(index, affected) == original

    monkeypatch.setattr(FileStore, "NODE_GRACE_S", 0)
    assert _on(node, HolderMonitor.check_holders(node)) == {vid}
    stats = _on(node, HolderMonitor.repair_gone(node, {vid}))
    assert stats == {"repaired": len(affected), "remaining": 0}
    assert index.held_by({vid}) == []
    for si in affected:
        nids = [sh[2] for sh in index.get(si)["shares"]]
        # full redundancy, on distinct live nodes
        assert len(nids) == 4 and len(set(nids)) == 4 and vid not in nids
    path.unlink()
    _on(node, FileStore.retrieve_file(node, key))
    assert path.stat().st_size == 12 * 64 * 1024


@pytest.mark.integration
def test_segment_close_to_loss_is_repaired_without_waiting(stored):
    cluster, node, index, victim, _path, _key = stored
    si = index.held_by({victim.config.nodeID})[0]
    desc = index.get(si)
    # one holder unreachable, another lost its share: only k are left
    other = next(sh for sh in desc["shares"] if sh[2] != victim.config.nodeID)
    for nd in cluster.nodes:
        share = Path(nd.config.storedir) / other[1]
        if share.exists():
            share.unlink()
    _stop(cluster, victim)
    assert _on(node, FileStore.repair_segment(node, desc)) == (2, 2)


@pytest.mark.integration
def test_own_outage_is_not_mistaken_for_node_loss(stored, monkeypatch):
    _cluster, node, index, _victim, _path, _key = stored

    async def _down(node, entry):
        return False
    monkeypatch.setattr(HolderMonitor, "_ping", _down)
    for i in range(5):
        assert _on(node, HolderMonitor.check_holders(
                node, now=1000 + i * FileStore.NODE_GRACE_S)) is None
    assert index.gone() == set()


@pytest.mark.integration
def test_unrepairable_segments_are_not_retried_every_round(stored, monkeypatch):
    _cluster, node, index, victim, _path, _key = stored
    calls = []

    async def _cannot(node, desc):
        calls.append(desc["si"])
        return 1, 0
    monkeypatch.setattr(FileStore, "repair_segment", _cannot)
    gone = {victim.config.nodeID}
    count = len(index.held_by(gone))
    now = time.time()
    _on(node, HolderMonitor.repair_gone(node, gone, now=now))
    _on(node, HolderMonitor.repair_gone(node, gone, now=now + 1))
    assert len(calls) == count
    _on(node, HolderMonitor.repair_gone(node, gone, now=now + HolderMonitor.RETRY_S))
    assert len(calls) == 2 * count


@pytest.mark.integration
def test_loop_repairs_and_republishes_new_locations(stored, monkeypatch):
    """The background loop end to end: node dies, shares move, and the
    record in the DHT names the new holders."""
    cluster, node, index, victim, _path, key = stored
    vid = victim.config.nodeID
    monkeypatch.setattr(FileStore, "NODE_GRACE_S", 1)
    monkeypatch.setattr(HolderMonitor, "CHECK_INTERVAL_S", 0.3)
    _stop(cluster, victim)
    node._async_tasks.append(node.async_runtime.submit(HolderMonitor.holder_loop(node)))

    sK = FileStore.fdecode(key)
    st = FileStore.state(node)

    async def _published():
        node.dht_cache._store.clear()
        value = await node.client.k_find_value(sK)
        if isinstance(value, str):
            value = FileStore.fdecode(value)
        if not value or "r" not in value:
            return None
        return await FileStore.record_segments(node, st, st.unseal(value["r"]))

    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        segs = _on(node, _published())
        if segs and all(sh[2] != vid for d in segs for sh in d["shares"]):
            break
        time.sleep(0.2)
    else:
        pytest.fail("published record still names the dead node")
    assert index.held_by({vid}) == []


# --------------------------------------------------------------------------
# after a disaster recovery
# --------------------------------------------------------------------------

def _descriptors(index):
    return {d["si"]: d for d in index.sample(10000)}


@pytest.fixture
def lost_client(stored, tmp_path, monkeypatch):
    """The storing node published its manifest and then lost its disk.
    Yields the cluster, its old index, and a function starting a
    replacement from the identity key alone."""
    from flud.test._standalone import start_test_node
    cluster, node, index, _victim, path, key = stored
    # a second large file whose segment list is stored by reference, plus a
    # packed and an inline file
    monkeypatch.setattr(FileStore, "SEG_LIST_INLINE_MAX", 1024)
    files = {path: key}
    for name, size in (("g.bin", 12 * 64 * 1024), ("p.bin", 8000), ("i.bin", 100)):
        p = tmp_path / name
        p.write_bytes(os.urandom(size))
        files[p], _ = _on(node, FileStore.store_file(node, str(p)))
    _on(node, FileStore.publish_manifest(node))
    before = _descriptors(index)
    _stop(cluster, node)

    def _replace():
        home = tmp_path / ".replacement"
        home.mkdir()
        shutil.copy(Path(node.config.fludhome) / "identity.key", home / "identity.key")
        monkeypatch.setenv("FLUDHOME", str(home))
        fresh = start_test_node(18200 + 20)
        cluster.nodes.append(fresh)
        _on(fresh, fresh._async_connectViaGateway(cluster.host, cluster.port))
        assert fresh.config.nodeID == node.config.nodeID
        return fresh
    return cluster, before, files, _replace


@pytest.mark.integration
def test_recovery_rebuilds_index_and_records(lost_client):
    cluster, before, files, replace = lost_client
    node = replace()
    st = FileStore.state(node)
    # keep the background loop out of it
    node.check_holders_soon = lambda: None
    _on(node, FileStore.retrieve_manifest(node))
    assert _descriptors(st.index) == {}
    stats = _on(node, HolderMonitor.index_recovered(node))
    assert (stats["failed"], stats["remaining"]) == (0, 0)
    assert stats["indexed"] == len(before)
    # including the segments holding the by-reference list
    assert _descriptors(st.index) == before
    assert st.recovery.due(time.time()) == []
    # what republishing needs is back too
    for key in files.values():
        assert (Path(node.config.metadir) / key).exists()
    assert node.config.manifest_cas is not None


@pytest.mark.integration
def test_interrupted_index_rebuild_resumes(lost_client, monkeypatch):
    cluster, before, files, replace = lost_client
    node = replace()
    node.check_holders_soon = lambda: None
    _on(node, FileStore.retrieve_manifest(node))
    real = FileStore.index_record

    async def _broken(node, st, sK):
        raise LookupError("not found")
    monkeypatch.setattr(FileStore, "index_record", _broken)
    now = time.time()
    assert _on(node, HolderMonitor.index_recovered(node, now=now))["failed"] == len(files)
    monkeypatch.setattr(FileStore, "index_record", real)
    # the queue is on disk, and failures wait their turn
    queue = FileStore.RecoveryQueue(node.config.metadir)
    assert queue.due(now + 1) == []
    later = now + HolderMonitor.RETRY_S
    assert len(queue.due(later)) == len(files)
    assert queue.check_wanted()
    _on(node, HolderMonitor.index_recovered(node, now=later))
    assert _descriptors(FileStore.state(node).index) == before
    assert queue.due(later) == []


@pytest.mark.integration
def test_recovery_triggers_repair_of_endangered_segments(lost_client):
    """End to end, with default timings: GETM alone starts it.  Segments
    with two of four shares on dead nodes are repaired at once, those with
    one wait for the grace period."""
    cluster, before, files, replace = lost_client
    victims = cluster.nodes[1:3]
    dead = {nd.config.nodeID for nd in victims}
    lost = {si: sum(sh[2] in dead for sh in d["shares"]) for si, d in before.items()}
    assert {1, 2} <= set(lost.values())
    for victim in victims:
        _stop(cluster, victim)

    node = replace()
    st = FileStore.state(node)
    _on(node, FileStore.retrieve_manifest(node))
    deadline = time.monotonic() + 60
    while st.recovery.check_wanted() or st.recovery.due(time.time()):
        if time.monotonic() > deadline:
            pytest.fail("recovered segments were not repaired")
        # each round is a whole check interval after the last
        node.async_runtime.loop.call_soon_threadsafe(node.check_holders_soon)
        time.sleep(0.2)
    after = _descriptors(st.index)
    assert set(before) <= set(after)
    for si, count in lost.items():
        nids = [sh[2] for sh in after[si]["shares"]]
        if count >= 2:
            assert len(set(nids)) == 4 and not dead & set(nids)
        else:
            assert after[si]["shares"] == before[si]["shares"]
    for path, key in files.items():
        data = path.read_bytes()
        path.unlink()
        _on(node, FileStore.retrieve_file(node, key))
        assert path.read_bytes() == data


@pytest.mark.integration
def test_holder_with_unknown_address_is_looked_up(stored, monkeypatch):
    _cluster, node, index, victim, _path, _key = stored
    vid = victim.config.nodeID
    real = FileStore.local_node_entry
    monkeypatch.setattr(FileStore, "local_node_entry",
            lambda config, nid: None if nid == vid else real(config, nid))
    _on(node, HolderMonitor.check_holders(node))
    assert index.down() == set()
