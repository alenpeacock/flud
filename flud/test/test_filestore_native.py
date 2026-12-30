"""Tests for the v3 file storage pipeline (flud/FileStore.py, flud/codec.py)."""

import asyncio
import os
import random
import shutil
from pathlib import Path

import pytest

from flud import FileStore, codec
from flud.async_runtime import maybe_await
from flud.protocol.FileOpMetrics import FileOpMetrics


def _run(coro):
    return asyncio.run(coro)


async def _on_node(node, coro):
    return await maybe_await(node.async_runtime.submit(coro))


def _measured(node, coro_factory):
    """Runs a file op on the node runtime with FileOpMetrics bound;
    returns (result, metrics)."""
    metrics = FileOpMetrics("test")

    async def _go():
        with metrics.bind():
            return await _on_node(node, coro_factory())

    return _run(_go()), metrics


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return str(path)


def _roundtrip(node, path):
    data = Path(path).read_bytes()
    key, _ = _run(_on_node(node, FileStore.store_file(node, path)))
    os.remove(path)
    restored = _run(_on_node(node, FileStore.retrieve_file(node, key)))
    assert restored[0] == path
    assert Path(path).read_bytes() == data
    return key


# --------------------------------------------------------------------------
# codec
# --------------------------------------------------------------------------

def test_codec_roundtrip_with_any_k_shares():
    secret = codec.convergence_secret("g")
    plaintext = os.urandom(100_003)
    seg_key, si, shares, keys = codec.encode_segment(secret, plaintext, 4, 7)
    assert len(shares) == 7 and len(set(keys)) == 7
    for subset in ([0, 1, 2, 3], [3, 4, 5, 6], [0, 2, 4, 6]):
        assert codec.decode_segment(seg_key, si, [shares[i] for i in subset]) == plaintext
    with pytest.raises(codec.CorruptShare):
        codec.decode_segment(seg_key, si, shares[:3])


def test_codec_is_convergent_and_authenticated():
    secret = codec.convergence_secret("g")
    plaintext = b"same content" * 1000
    a = codec.encode_segment(secret, plaintext, 3, 5)
    b = codec.encode_segment(secret, plaintext, 3, 5)
    assert a[1] == b[1] and a[3] == b[3]          # same SI and share keys
    other = codec.encode_segment(codec.convergence_secret("h"), plaintext, 3, 5)
    assert other[1] != a[1]                         # secret scopes dedup
    seg_key, si, shares, keys = a
    assert all(codec.verify_share(s, k) for s, k in zip(shares, keys))
    bad = bytearray(shares[0])
    bad[-1] ^= 1
    assert not codec.verify_share(bytes(bad), keys[0])
    # a share that passes header parsing but has tampered content is caught
    # by the GCM tag on decrypt
    with pytest.raises(codec.CorruptSegment):
        codec.decode_segment(seg_key, si, [bytes(bad)] + shares[1:3])


def test_code_params_adapt_to_network_size():
    assert codec.code_params(50) == (15, 30)
    assert codec.code_params(30) == (15, 30)
    # smaller networks keep the 1/2 rate: half the shares may be lost
    assert codec.code_params(24) == (12, 24)
    assert codec.code_params(8) == (4, 8)
    assert codec.code_params(3) == (2, 3)
    assert codec.code_params(1) == (1, 2)
    # explicit parameters keep their own rate
    assert codec.code_params(8, 10, 16) == (5, 8)


# --------------------------------------------------------------------------
# size classes
# --------------------------------------------------------------------------

@pytest.mark.integration
@pytest.mark.parametrize("size", [0, 1, 4096, 4097, 300_000,
                                  FileStore.PACK_MAX, FileStore.PACK_MAX + 1])
def test_roundtrip_across_size_class_boundaries(flud_cluster, tmp_path, size):
    node = flud_cluster.client
    path = _write(tmp_path / ("f-%d" % size), os.urandom(size))
    _roundtrip(node, path)


@pytest.mark.integration
def test_multi_segment_roundtrip_and_partial_last_segment(flud_cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 256 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 64 * 1024)
    node = flud_cluster.client
    for size in (256 * 1024 * 3, 256 * 1024 * 3 + 17):
        path = _write(tmp_path / ("seg-%d" % size), os.urandom(size))
        _roundtrip(node, path)


@pytest.mark.integration
def test_small_files_share_packs(flud_cluster, tmp_path):
    node = flud_cluster.client
    paths = [_write(tmp_path / "pk" / ("p%02d" % i), os.urandom(10_000 + i))
             for i in range(20)]
    contents = {p: Path(p).read_bytes() for p in paths}

    async def _store_all():
        return await asyncio.gather(*(FileStore.store_file(node, p) for p in paths))

    metrics = FileOpMetrics("bulk")

    async def _go():
        with metrics.bind():
            return await _on_node(node, _store_all())

    results = _run(_go())
    # 20 concurrent small files land in far fewer packs than files
    assert metrics.counters["packed_files"] == 20
    assert metrics.counters["packs_sealed"] <= 3
    for p in paths:
        os.remove(p)

    async def _retrieve_all():
        return await asyncio.gather(*(FileStore.retrieve_file(node, key)
                                      for key, _ in results))

    _run(_on_node(node, _retrieve_all()))
    for p in paths:
        assert Path(p).read_bytes() == contents[p]


# --------------------------------------------------------------------------
# dedup
# --------------------------------------------------------------------------

def _segment_count(node, key):
    st = FileStore.state(node)
    record = _run(_on_node(node, FileStore._load_record(node, st, FileStore.fdecode(key))))
    return len(_run(_on_node(node, FileStore.record_segments(node, st, record))))


@pytest.mark.integration
def test_modified_file_only_uploads_changed_segments(flud_cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 128 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    node = flud_cluster.client
    data = bytearray(os.urandom(128 * 1024 * 8))
    path = _write(tmp_path / "big.bin", bytes(data))
    (key, _), first = _measured(node, lambda: FileStore.store_file(node, path))
    assert first.counters.get("segments_deduped", 0) == 0
    total = _segment_count(node, key)
    assert total >= 4

    # unchanged re-store: every segment found locally, nothing uploaded
    _, again = _measured(node, lambda: FileStore.store_file(node, path))
    assert again.counters["segments_deduped"] == total
    assert again.counters.get("shares", 0) == 0

    # modify one byte in place: only the segment holding it changes (a cut
    # point moving can split it in two)
    data[128 * 1024 * 5 + 10] ^= 0xFF
    Path(path).write_bytes(bytes(data))
    (key, _), changed = _measured(node, lambda: FileStore.store_file(node, path))
    assert changed.counters["segments_deduped"] >= _segment_count(node, key) - 2
    os.remove(path)
    _run(_on_node(node, FileStore.retrieve_file(node, key)))
    assert Path(path).read_bytes() == bytes(data)


@pytest.mark.integration
def test_insertion_only_uploads_segments_around_it(flud_cluster, tmp_path, monkeypatch):
    """Content-defined segment boundaries follow the data, so bytes
    inserted near the start of a file don't shift every later segment
    (with fixed-size segments none of them would dedup)."""
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 128 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    node = flud_cluster.client
    data = os.urandom(128 * 1024 * 12)
    path = _write(tmp_path / "insert.bin", data)
    _run(_on_node(node, FileStore.store_file(node, path)))
    edited = data[:5000] + os.urandom(777) + data[5000:]
    Path(path).write_bytes(edited)
    (key, _), metrics = _measured(node, lambda: FileStore.store_file(node, path))
    total = _segment_count(node, key)
    assert total >= 6
    assert metrics.counters["segments_deduped"] >= total - 2
    os.remove(path)
    _run(_on_node(node, FileStore.retrieve_file(node, key)))
    assert Path(path).read_bytes() == edited


def test_fixed_chunking_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 64 * 1024)
    data = os.urandom(64 * 1024 * 3 + 5)
    path = _write(tmp_path / "f.bin", data)
    monkeypatch.setattr(FileStore, "CHUNKING", "fixed")
    with open(path, "rb") as f:
        read = FileStore._segment_reader(f)
        sizes = [len(c) for c in iter(read, b"")]
    assert sizes == [64 * 1024] * 3 + [5]
    monkeypatch.setattr(FileStore, "CHUNKING", "cdc")
    with open(path, "rb") as f:
        read = FileStore._segment_reader(f)
        chunks = list(iter(read, b""))
    assert b"".join(chunks) == data
    assert all(16 * 1024 <= len(c) <= 128 * 1024 for c in chunks[:-1])


# --------------------------------------------------------------------------
# failures
# --------------------------------------------------------------------------

def _share_holders(cluster, key):
    """Storage nodes holding a given share key."""
    holders = []
    for n in cluster.nodes:
        if os.path.exists(os.path.join(n.config.storedir, key)):
            holders.append(n)
    return holders


@pytest.mark.integration
def test_corrupt_share_is_rejected_and_replaced(fresh_cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 256 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    node = fresh_cluster.client
    path = _write(tmp_path / "c.bin", os.urandom(200_000))
    data = Path(path).read_bytes()
    key, _ = _run(_on_node(node, FileStore.store_file(node, path)))
    record = _run(_on_node(node, FileStore._load_record(
        node, FileStore.state(node), FileStore.fdecode(key))))
    # corrupt n-k of the segment's shares: any k+HEDGE requests must hit
    # some of them, and the remaining k good ones still decode
    desc = record["segs"][0]
    for _shnum, skey, _nid in desc["shares"][:desc["n"] - desc["k"]]:
        for holder in _share_holders(fresh_cluster, skey):
            p = os.path.join(holder.config.storedir, skey)
            raw = bytearray(Path(p).read_bytes())
            raw[-1] ^= 0xFF
            Path(p).write_bytes(bytes(raw))
    os.remove(path)
    (restored,), metrics = _measured(node, lambda: FileStore.retrieve_file(node, key))
    assert Path(path).read_bytes() == data
    assert metrics.counters.get("share_hash_mismatch", 0) >= 1


@pytest.mark.integration
def test_retrieve_survives_storage_nodes_going_down(fresh_cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 256 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    node = fresh_cluster.client
    path = _write(tmp_path / "d.bin", os.urandom(700_000))
    data = Path(path).read_bytes()
    key, _ = _run(_on_node(node, FileStore.store_file(node, path)))
    record = _run(_on_node(node, FileStore._load_record(
        node, FileStore.state(node), FileStore.fdecode(key))))
    k, n = record["segs"][0]["k"], record["segs"][0]["n"]
    # stop as many storage nodes (never the client) as the code tolerates
    holders = [nd for nd in fresh_cluster.nodes if nd is not node]
    random.Random(3).shuffle(holders)
    tolerable = n - k
    # with fewer nodes than shares a node may hold several shares, so stop
    # nodes one at a time until another stop could exceed the tolerance
    stopped = []
    lost = 0
    by_node = {}
    for _shnum, _skey, nid in record["segs"][0]["shares"]:
        by_node[nid] = by_node.get(nid, 0) + 1
    for nd in holders:
        cost = by_node.get(nd.config.nodeID, 0)
        if lost + cost > tolerable:
            continue
        nd.stop()
        stopped.append(nd)
        lost += cost
    assert stopped, "test needs at least one node it can stop"
    os.remove(path)
    _run(_on_node(node, FileStore.retrieve_file(node, key)))
    assert Path(path).read_bytes() == data
    for nd in stopped:
        fresh_cluster.nodes.remove(nd)


@pytest.mark.integration
def test_repair_regenerates_lost_shares(fresh_cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 256 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    node = fresh_cluster.client
    st = FileStore.state(node)
    path = _write(tmp_path / "r.bin", os.urandom(180_000))
    data = Path(path).read_bytes()
    key, _ = _run(_on_node(node, FileStore.store_file(node, path)))
    sK = FileStore.fdecode(key)
    record = _run(_on_node(node, FileStore._load_record(node, st, sK)))
    desc = record["segs"][0]
    k, n = desc["k"], desc["n"]

    def _lose(shares):
        for _shnum, skey, _nid in shares:
            for holder in _share_holders(fresh_cluster, skey):
                os.remove(os.path.join(holder.config.storedir, skey))

    # lose the maximum the code tolerates, then repair
    _lose(desc["shares"][:n - k])
    stats = _run(_on_node(node, FileStore.repair_once(node, sample=10)))
    assert stats == {"lost": n - k, "repaired": n - k}
    assert _run(_on_node(node, FileStore.repair_once(node, sample=10)))["lost"] == 0

    # lose n-k *more* of the original shares: unrecoverable without the
    # repair above (only k-(n-k) originals would remain), fine with it
    _lose(desc["shares"][n - k:2 * (n - k)])
    os.remove(path)
    _run(_on_node(node, FileStore.retrieve_file(node, key)))
    assert Path(path).read_bytes() == data

    # the cached record can be refreshed with the repaired locations
    with open(os.path.join(node.config.metadir, key), "rb") as f:
        value = FileStore.fdecode(f.read())
    refreshed, changed = _run(_on_node(node, FileStore.refresh_record_value(node, st, value)))
    assert changed
    new_desc = st.unseal(refreshed["r"])["segs"][0]
    assert new_desc["shares"] != desc["shares"]


@pytest.mark.integration
def test_large_segment_list_is_stored_by_reference(fresh_cluster, tmp_path, monkeypatch):
    """A segment list too big for one DHT value is stored as erasure-coded
    segments itself; the record stays small and the file still round-trips,
    including after local metadata loss and after repairs."""
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 64 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    monkeypatch.setattr(FileStore, "SEG_LIST_INLINE_MAX", 2048)
    # leave spare nodes in the 8-node cluster so repairs move shares
    monkeypatch.setattr(FileStore, "CODE_K", 2)
    monkeypatch.setattr(FileStore, "CODE_N", 4)
    node = fresh_cluster.client
    st = FileStore.state(node)
    data = os.urandom(40 * 64 * 1024 + 123)
    path = _write(tmp_path / "big.bin", data)
    key, _ = _run(_on_node(node, FileStore.store_file(node, path)))
    sK = FileStore.fdecode(key)
    record = _run(_on_node(node, FileStore._load_record(node, st, sK)))
    assert "segs" not in record and record["segs_depth"] >= 1
    segs = _run(_on_node(node, FileStore.record_segments(node, st, record)))
    assert sum(d["len"] for d in segs) == len(data)
    assert len(segs) >= 20 and segs[0]["n"] == 4
    # no share is kept on the storing node itself: it must survive losing it
    me = "%064x" % int(node.config.nodeID, 16)
    assert all(nid != me for d in segs for _s, _k, nid in d["shares"])

    # retrieve without any local metadata: the record comes from the DHT
    # and the segment list from its shares
    from flud.protocol.Publisher import publisher
    assert _run(_on_node(node, publisher(node).flush())) == {}
    with open(os.path.join(node.config.metadir, key), "rb") as f:
        value = FileStore.fdecode(f.read())
    shutil.rmtree(os.path.join(node.config.metadir, "seglists"))
    os.remove(os.path.join(node.config.metadir, key))
    node.dht_cache._store.clear()
    os.remove(path)
    _run(_on_node(node, FileStore.retrieve_file(node, key)))
    assert Path(path).read_bytes() == data

    # repair a data segment, then refresh: the list is re-stored with the
    # new locations and still resolves
    desc = segs[3]
    for _shnum, skey, _nid in desc["shares"][:desc["n"] - desc["k"]]:
        for holder in _share_holders(fresh_cluster, skey):
            os.remove(os.path.join(holder.config.storedir, skey))
    _run(_on_node(node, FileStore.repair_segment(node, st.index.get(desc["si"]))))
    refreshed, changed = _run(_on_node(node, FileStore.refresh_record_value(node, st, value)))
    assert changed
    new_segs = _run(_on_node(node, FileStore.record_segments(
            node, st, st.unseal(refreshed["r"]))))
    assert new_segs[3]["shares"] != desc["shares"]
    assert [d["si"] for d in new_segs] == [d["si"] for d in segs]


@pytest.mark.integration
def test_rebackup_rebuilds_when_indexed_shares_are_unrecoverable(
        fresh_cluster, tmp_path, monkeypatch):
    monkeypatch.setattr(FileStore, "PACK_MAX", 4096)
    node = fresh_cluster.client
    payload = os.urandom(8192)
    path = _write(tmp_path / "rebackup.bin", payload)

    async def scenario():
        key, _ = await FileStore.store_file(node, path)
        st = FileStore.state(node)
        record = await FileStore._load_record(node, st, FileStore.fdecode(key))
        desc = record["segs"][0]
        for _, share_key, _ in desc["shares"][:desc["n"] - desc["k"] + 1]:
            for holder in _share_holders(fresh_cluster, share_key):
                share = Path(holder.config.storedir) / share_key
                share.write_bytes(b"corrupt")
        await FileStore.store_file(node, path)
        Path(path).unlink()
        await FileStore.retrieve_file(node, key)
        assert Path(path).read_bytes() == payload

    _run(_on_node(node, scenario()))


def test_rebackup_replaces_only_unverifiable_shares(fresh_cluster, tmp_path, monkeypatch):
    """A re-backup that reuses a stored segment challenges every holder for
    a nonce-keyed hash of its whole share; a share corrupted in a single
    byte is replaced from the locally regenerated copy instead of
    re-uploading the whole segment."""
    monkeypatch.setattr(FileStore, "PACK_MAX", 4096)
    node = fresh_cluster.client
    payload = os.urandom(8192)
    path = _write(tmp_path / "challenge.bin", payload)

    async def scenario():
        key, _ = await FileStore.store_file(node, path)
        st = FileStore.state(node)
        record = await FileStore._load_record(node, st, FileStore.fdecode(key))
        before = record["segs"][0]
        _, bad_key, _ = before["shares"][0]
        for holder in _share_holders(fresh_cluster, bad_key):
            share = Path(holder.config.storedir) / bad_key
            data = bytearray(share.read_bytes())
            data[0] ^= 1   # bit rot at the very start of the share
            share.write_bytes(bytes(data))
        metrics = FileOpMetrics("test")
        with metrics.bind():
            await FileStore.store_file(node, path)
        assert metrics.counters["dedup_shares_replaced"] == 1
        assert metrics.counters["shares_challenged"] == before["n"]
        assert metrics.counters["segments_deduped"] >= 1
        after = st.index.get(before["si"])
        changed = [a for a, b in zip(after["shares"], before["shares"]) if a != b]
        assert len(changed) == 1 and changed[0][0] == before["shares"][0][0]
        assert changed[0][1] == bad_key   # same content, new holder
        assert changed[0][2] != before["shares"][0][2]
        Path(path).unlink()
        await FileStore.retrieve_file(node, key)
        assert Path(path).read_bytes() == payload

    _run(_on_node(node, scenario()))


@pytest.mark.integration
def test_audit_spends_challenge_tokens_instead_of_downloading(
        fresh_cluster, tmp_path, monkeypatch):
    """The first audit of a share downloads it and precomputes single-use
    nonce challenges; later audits spend those (about 64 bytes on the
    wire) and still catch a share corrupted in a single byte."""
    monkeypatch.setattr(FileStore, "SEGMENT_SIZE", 256 * 1024)
    monkeypatch.setattr(FileStore, "PACK_MAX", 16 * 1024)
    monkeypatch.setattr(FileStore, "AUDIT_TOKENS", 2)
    node = fresh_cluster.client
    st = FileStore.state(node)
    path = _write(tmp_path / "t.bin", os.urandom(180_000))
    key, _ = _run(_on_node(node, FileStore.store_file(node, path)))
    desc = _run(_on_node(node, FileStore._load_record(
        node, st, FileStore.fdecode(key))))["segs"][0]
    n = desc["n"]

    def audit():
        metrics = FileOpMetrics("test")

        async def go():
            with metrics.bind():
                return await FileStore.repair_segment(node, desc)

        result = _run(_on_node(node, go()))
        return result, metrics.counters

    (lost, _), c = audit()
    assert lost == 0 and c["shares_audited_by_download"] == n
    assert all(st.audit.count(sh[1]) == 2 for sh in desc["shares"])

    before = node.counters.snapshot()
    (lost, _), c = audit()
    received = node.counters.diff(node.counters.snapshot(), before).get("bytes_received", 0)
    assert lost == 0 and c["shares_audited_by_token"] == n
    assert not c.get("shares_audited_by_download")
    assert received < 1024 * n

    # a single flipped byte fails a token challenge, and the share is repaired
    _, bad_key, _ = desc["shares"][0]
    for holder in _share_holders(fresh_cluster, bad_key):
        share = Path(holder.config.storedir) / bad_key
        raw = bytearray(share.read_bytes())
        raw[len(raw) // 2] ^= 1
        share.write_bytes(bytes(raw))
    (lost, repaired), c = audit()
    assert c["shares_audited_by_token"] == n
    assert (lost, repaired) == (1, 1)
    # tokens used up: the next audit downloads and makes new ones
    (lost, _), c = audit()
    assert lost == 0 and c["shares_audited_by_download"] >= n - 1
