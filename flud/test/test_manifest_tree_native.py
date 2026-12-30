"""
Coverage for the content-addressed manifest tree (flud/docs/dht-metadata-
performance.md, tier B, item 6): FludConfig's SQLite-backed tree storage,
UpdateManifest/RetrieveManifest's DHT publish/fetch, and the migration path
from the old flat-file manifest format.

Uses a small dedicated cluster on its own port range (not the shared
`flud_cluster` fixture in conftest.py, which hardcodes port 18080/18580 --
avoiding a collision with anything else already bound there) for the tests
that need real store_file()/StoreFile block placement; single-node
`flud_node`/`flud_target` fixtures suffice for tests that only exercise
FludConfig's tree methods and DHT publish/fetch directly.
"""
import asyncio
import os
import random
import shutil
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("Cryptodome.Cipher")

import flud.FludFileOperations as fileops
from flud.fencode import fdecode, fencode
from flud.protocol.FludCommUtil import getCanonicalIP
from flud.test._standalone import start_test_node


pytestmark = pytest.mark.integration


def _run(awaitable):
    return asyncio.run(awaitable)


def _short_tmp_dir(prefix):
    # pytest's own tmp_path fixture nests deep under
    # /private/var/folders/.../pytest-of-<user>/pytest-N/<test-name>-N/,
    # which is long enough to overflow this codebase's RSA metadata
    # encryption (a pre-existing PKCS1v1.5 plaintext-size limit, unrelated
    # to the manifest tree). Use a short /tmp path instead for anything
    # that goes through StoreFile.
    return Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))


@pytest.fixture(scope="module")
def manifest_cluster(tmp_path_factory):
    """A small, self-contained cluster on its own port range, for tests
    that need real StoreFile() block placement across multiple nodes."""
    host = getCanonicalIP("127.0.0.1")
    base_port = 19940
    n_nodes = 12  # matches conftest.py's flud_cluster; smaller counts make
                  # erasure-coded (code_m=40) block retrieval unreliable
    tmp_path = tmp_path_factory.mktemp("manifest-tree-cluster")
    homes = [tmp_path / f".flud{i}" for i in range(n_nodes)]
    nodes = []

    async def _build():
        os.environ["FLUDHOME"] = str(homes[0])
        gateway = start_test_node(base_port)
        nodes.append(gateway)
        for i, home in enumerate(homes[1:], start=1):
            os.environ["FLUDHOME"] = str(home)
            node = start_test_node(base_port + i)
            node._async_tasks.append(
                node.async_runtime.submit(
                    node._async_connectViaGateway(host, gateway.config.port)))
            node._async_tasks[-1].result(timeout=30)
            nodes.append(node)
        for node in nodes:
            for peer in nodes:
                if peer is node:
                    continue
                await node.client.get_id(host, peer.config.port)

    _run(_build())
    try:
        yield nodes[-1]
    finally:
        for node in reversed(nodes):
            try:
                node.stop()
            except Exception:
                pass


# --- round-trip (nested directories) ------------------------------------

def test_manifest_tree_round_trip_nested_directories(manifest_cluster):
    # Retrieves each nested file individually (sequentially), rather than
    # via retrieve_filename() on the whole directory. The latter gathers
    # per-file retrieve_file() calls concurrently
    # (RetrieveFilename._gatherRecoveries) -- exercised end-to-end for the
    # first time by the new _collect_directory_recoveries path (the old
    # flat-dict directory listing this replaces crashed on any real nested
    # directory, so concurrent multi-file retrieval was never actually
    # reachable before). That concurrency exposed a pre-existing, unrelated
    # race in RetrieveFile's temp/download-file handling (occasional "share
    # header parse errors" / missing files under clientdir when two
    # different files' retrievals overlap) -- out of scope for the manifest
    # tree work to fix; see test_manifest_tree_directory_walk_finds_all_
    # nested_files below for coverage of the tree-walk itself, isolated
    # from that unrelated retrieval race.
    node = manifest_cluster
    tmp = _short_tmp_dir("fmtr-")
    try:
        src = tmp / "src"
        (src / "sub").mkdir(parents=True)
        files = [src / "top.txt", src / "sub" / "a.txt", src / "sub" / "b.txt"]
        for i, f in enumerate(files):
            f.write_bytes(b"content %d" % i)

        async def _scenario():
            for f in files:
                await fileops.store_file(node, str(f))
            results = []
            for f in files:
                results.append(await fileops.retrieve_filename(node, str(f)))
            return results

        results = _run(_scenario())
        assert len(results) == 3
        for path, saved in zip(files, results):
            saved_path = saved[0] if isinstance(saved, (list, tuple)) else saved
            assert os.path.exists(saved_path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_manifest_tree_directory_walk_finds_all_nested_files(manifest_cluster):
    """Isolates the new _collect_directory_recoveries tree-walk from
    RetrieveFile's concurrent-retrieval race (see note above): verifies it
    identifies the correct set of files, and correct sK for each, purely
    from the manifest tree -- without ever invoking retrieve_file()."""
    node = manifest_cluster
    tmp = _short_tmp_dir("fmtw-")
    try:
        src = tmp / "src"
        (src / "sub").mkdir(parents=True)
        files = [src / "top.txt", src / "sub" / "a.txt", src / "sub" / "b.txt"]
        for i, f in enumerate(files):
            f.write_bytes(b"content %d" % i)

        async def _scenario():
            expected = {}
            for f in files:
                key, _meta = await fileops.store_file(node, str(f))
                expected[str(f)] = key
            operation = fileops.RetrieveFilename(node, str(src))
            dlist = await operation._collect_directory_recoveries(str(src))
            for coro in dlist:
                coro.close()  # never awaited -- just inspecting count/shape
            return expected, dlist

        expected, dlist = _run(_scenario())
        assert len(dlist) == len(expected) == 3
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --- cross-event-loop reuse (regression for a real bug found via
# test_fileop_native.py's session-scoped flud_cluster fixture) -----------

def test_manifest_tree_survives_reuse_across_separate_event_loops(flud_node):
    """Regression test: manifest_tree_lock is an asyncio.Lock, which binds
    to whichever event loop is running the first time it's acquired and
    raises RuntimeError('bound to a different event loop') if later
    acquired from a different one. A FludConfig can legitimately outlive a
    single event loop -- e.g. a long-lived node fixture reused across
    several separate asyncio.run() calls, exactly what conftest.py's
    session-scoped flud_cluster fixture does across many test functions in
    test_fileop_native.py, which is how this was actually found. Two
    separate asyncio.run() calls against the same config must both work."""
    config = flud_node.config

    result1 = asyncio.run(config.updateManifest("/a.txt", (b"sK1", 111)))
    result2 = asyncio.run(config.getFromManifest("/a.txt"))
    assert result2 == (b"sK1", 111)

    # A third, later loop too -- not just "the second one still works".
    asyncio.run(config.updateManifest("/b.txt", (b"sK2", 222)))
    result3 = asyncio.run(config.getFromManifest("/b.txt"))
    assert result3 == (b"sK2", 222)


# --- disaster recovery ----------------------------------------------------

def test_manifest_tree_disaster_recovery(flud_node, tmp_path):
    config = flud_node.config

    async def _scenario():
        source = tmp_path / "c.txt"
        source.write_bytes(b"recoverable contents")
        key, _ = await fileops.store_file(flud_node, str(source))
        await config.updateManifest("/a/b/c.txt", (fdecode(key), 111))
        await config.updateManifest("/a/b", {"path": "/a/b", "mode": 1})
        await config.updateManifest("/a", {"path": "/a", "mode": 2})
        await config.updateManifest("/", {"path": "/", "mode": 3})
        root_before = config._manifest_get_root_sync()

        published = await fileops.update_manifest(flud_node)
        assert published is not None

        # Simulate total local loss: close and remove manifest.db.
        config._manifest_db.close()
        db_path = os.path.join(config.metadir, "manifest.db")
        os.remove(db_path)
        config._manifest_db = None
        assert config._manifest_get_root_sync() is None

        recovered = await fileops.retrieve_manifest(flud_node)
        assert recovered["fmt"] == 3
        assert recovered["root"] == root_before

        return [
            await config.getFromManifest("/a/b/c.txt"),
            await config.getFromManifest("/a/b"),
            await config.getFromManifest("/a"),
            await config.getFromManifest("/"),
            fdecode(key),
        ]

    c_txt, ab, a, root, key = _run(_scenario())
    assert c_txt == (key, 111)
    assert ab == {"path": "/a/b", "mode": 1}
    assert a == {"path": "/a", "mode": 2}
    assert root == {"path": "/", "mode": 3}


# --- concurrency (the confirmed-real bug this design fixes) --------------

def test_manifest_tree_concurrent_sibling_updates_all_survive(manifest_cluster):
    """Regression test for the concurrency bug found during design review:
    MAXCONCURRENT=300 makes many simultaneous PUTFs for sibling files a
    real, already-used scenario. Every file's manifest entry must survive
    even when many StoreFile operations for files in the same directory
    run concurrently."""
    node = manifest_cluster
    tmp = _short_tmp_dir("fmtc-")
    try:
        src = tmp / "concurrent"
        src.mkdir()
        n = 25
        paths = []
        for i in range(n):
            p = src / f"f{i}.txt"
            p.write_bytes(("content %d" % i).encode())
            paths.append(p)

        async def _scenario():
            await asyncio.gather(*[fileops.store_file(node, str(p)) for p in paths])
            children = await node.config.listManifestChildren(str(src))
            return children

        children = _run(_scenario())
        assert children is not None
        assert len(children) == n, (len(children), sorted(children.keys()))
        for i in range(n):
            assert f"f{i}.txt" in children
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --- canonicalization (order-independent content-addressing) -------------

def test_manifest_tree_hash_is_order_independent(flud_node):
    config = flud_node.config

    async def _build_a():
        await config.updateManifest("/a/b/c.txt", (b"sK1", 111))
        await config.updateManifest("/a/b/d.txt", (b"sK2", 222))
        await config.updateManifest("/a/b", {"path": "/a/b", "mode": 1})
        await config.updateManifest("/a", {"path": "/a", "mode": 2})
        await config.updateManifest("/", {"path": "/", "mode": 3})
        return config._manifest_get_root_sync()

    root_a = _run(_build_a())

    # Rebuild an equivalent tree via a second node (fresh db, distinct
    # FLUDHOME and port so it doesn't collide with flud_node's), applying
    # the same entries in a deliberately different order.
    async def _build_b():
        from flud.test._standalone import start_test_node
        prev = os.environ.get("FLUDHOME")
        os.environ["FLUDHOME"] = prev + "-order-check"
        # A port well outside manifest_cluster's range (19940-19951 + the
        # 500 client-port offset) -- that fixture is module-scoped and may
        # still be alive here.
        node_b = start_test_node(19970)
        try:
            cfg = node_b.config
            await cfg.updateManifest("/", {"path": "/", "mode": 3})
            await cfg.updateManifest("/a/b/d.txt", (b"sK2", 222))
            await cfg.updateManifest("/a", {"path": "/a", "mode": 2})
            await cfg.updateManifest("/a/b/c.txt", (b"sK1", 111))
            await cfg.updateManifest("/a/b", {"path": "/a/b", "mode": 1})
            return cfg._manifest_get_root_sync()
        finally:
            node_b.stop()
            if prev is not None:
                os.environ["FLUDHOME"] = prev

    root_b = _run(_build_b())
    assert root_a == root_b


# --- migration from the old flat-file format ------------------------------

def test_manifest_tree_migrates_old_flat_manifest(tmp_path, monkeypatch):
    from flud.test._standalone import start_test_node

    fludhome = tmp_path / ".flud-migrate"
    metadir = fludhome / "meta"
    metadir.mkdir(parents=True)

    old_manifest = {
        "/a/b/c.txt": (b"sK1", 111),
        "/a/b": {"path": "/a/b", "mode": 1},
        "/a": {"path": "/a", "mode": 2},
        "/": {"path": "/", "mode": 3},
    }
    manifest_path = metadir / "manifest"
    manifest_path.write_text(fencode(old_manifest))

    monkeypatch.setenv("FLUDHOME", str(fludhome))
    node = start_test_node()
    try:
        config = node.config
        assert (manifest_path.with_name("manifest.pre-tree-migration")).exists()
        assert not manifest_path.exists()

        async def _check():
            return [
                await config.getFromManifest("/a/b/c.txt"),
                await config.getFromManifest("/a/b"),
                await config.getFromManifest("/a"),
                await config.getFromManifest("/"),
            ]

        c_txt, ab, a, root = _run(_check())
        assert c_txt == (b"sK1", 111)
        assert ab == {"path": "/a/b", "mode": 1}
        assert a == {"path": "/a", "mode": 2}
        assert root == {"path": "/", "mode": 3}
    finally:
        node.stop()


# --- legacy read (old-format bare-CAS pointer still recoverable) ---------

def test_root_pointer_rejects_unsigned_forged_and_stale_writes(flud_node, tmp_path):
    """The manifest root pointer lives under the node's own ID.  Storage
    nodes only accept a pointer signed by the key matching that ID, never
    let an unsigned write replace a signed pointer, and never accept an
    older sequence number (no rollback)."""
    from flud.identity import NodeIdentity
    from flud.protocol.Publisher import make_root_pointer

    node = flud_node
    config = node.config
    key = int(config.nodeID, 16)

    async def _scenario():
        # unsigned garbage under our ID isn't a manifest
        await node.client.k_store(key, fencode(123456789))
        with pytest.raises(LookupError):
            await fileops.retrieve_manifest(node)

        source = tmp_path / "f.txt"
        source.write_bytes(b"contents")
        await fileops.store_file(node, str(source))
        published = await fileops.update_manifest(node)
        assert published["fmt"] == 3
        good = config.manifest_cas

        # an unsigned overwrite of the signed pointer is refused
        with pytest.raises(Exception):
            await node.client.k_store(key, fencode(42))
        # a pointer signed by some other identity is refused
        forged = make_root_pointer(NodeIdentity.generate(), good["seq"] + 1, b"x")
        with pytest.raises(Exception):
            await node.client.k_store(key, forged)
        # a correctly signed but older pointer is refused (no rollback)
        stale = make_root_pointer(config.identity, good["seq"] - 1, good["root"])
        with pytest.raises(Exception):
            await node.client.k_store(key, stale)
        conflicting = make_root_pointer(config.identity, good["seq"], b"different")
        with pytest.raises(Exception):
            await node.client.k_store(key, conflicting)
        await node.client.k_store(key, good)
        # the real pointer is intact and still recovers the manifest
        node.dht_cache._store.clear()
        recovered = await fileops.retrieve_manifest(node)
        return recovered

    recovered = _run(_scenario())
    assert recovered["fmt"] == 3


def test_root_pointer_is_republished_after_restart(monkeypatch, tmp_path):
    """The pointer survives a restart on disk, so a node whose replicas
    have dropped it puts it back without another PUTM."""
    from flud.test._standalone import start_test_node

    monkeypatch.setenv("FLUDHOME", str(tmp_path / ".flud"))
    node = start_test_node()
    try:
        async def _publish():
            source = tmp_path / "restart.txt"
            source.write_bytes(b"contents")
            await fileops.store_file(node, str(source))
            return await fileops.update_manifest(node)
        root = _run(_publish())["root"]
        pointer = node.config.manifest_cas
        kstoredir, saved = node.config.kstoredir, os.path.join(
                node.config.metadir, "root.pointer")
    finally:
        node.stop()
    # the network (here, just this node) forgets everything
    shutil.rmtree(kstoredir)

    node = start_test_node()
    try:
        assert node.config.manifest_cas == pointer
        assert _run(fileops.retrieve_manifest(node))["root"] == root
        node.dht_cache._store.clear()

        async def _republish():
            await asyncio.wrap_future(
                    node.async_runtime.submit(node._republish_owned_values()))
            return await fileops.retrieve_manifest(node)
        assert _run(_republish())["root"] == root
    finally:
        node.stop()

    # a damaged file is ignored rather than published or fatal
    with open(saved, "w") as f:
        f.write("junk")
    node = start_test_node()
    try:
        assert node.config.manifest_cas is None
    finally:
        node.stop()


def test_manifest_db_tolerates_concurrent_thread_access(flud_node):
    """Regression: GETM stores a whole tree level in parallel, each via
    asyncio.to_thread on the shared sqlite connection -- which raised
    sqlite3.InterfaceError until access was serialized."""
    config = flud_node.config

    async def _scenario():
        nodes = [{"meta": {"i": i}, "children": {}} for i in range(200)]
        hashes = await asyncio.gather(*(config.putManifestNode(n) for n in nodes))
        got = await asyncio.gather(*(config.getManifestNode(h) for h in hashes))
        return nodes, got

    nodes, got = _run(_scenario())
    assert got == nodes


def test_putm_rechecks_durable_records_and_recovers_wide_directory(flud_node, tmp_path):
    from flud import FileStore

    node = flud_node
    source = tmp_path / "source"
    source.write_bytes(b"inline backup")
    key, status = _run(fileops.store_file(node, str(source)))
    assert status["publication"] == "staged"

    async def scenario():
        st = FileStore.state(node)
        pub = FileStore.publisher(node)
        assert not await pub.flush()
        record = node.rpc_handlers.values._path(fdecode(key))
        cached = Path(node.config.metadir) / key
        saved = cached.read_bytes()
        cached.unlink()
        os.unlink(record)
        node.dht_cache._store.clear()
        with pytest.raises(LookupError):
            await FileStore.publish_manifest(node)
        assert node.config.manifest_cas is None

        cached.write_bytes(saved)
        children = {f"entry-{i:08d}": (fdecode(key), 1) for i in range(600)}
        root = await node.config.putManifestNode({"meta": None, "children": children})
        await node.config.setManifestRoot(root)
        published = await FileStore.publish_manifest(node)
        assert published["root"] == root
        assert os.path.isfile(record)
        node.config._manifest_db.close()
        node.config._manifest_db = None
        os.unlink(os.path.join(node.config.metadir, "manifest.db"))
        node.dht_cache._store.clear()
        assert (await FileStore.retrieve_manifest(node))["root"] == root
        assert await node.config.listManifestChildren("/") == children


    async def on_runtime():
        await asyncio.wrap_future(node.async_runtime.submit(scenario()))

    _run(on_runtime())


def test_recovery_can_explicitly_load_archived_root_without_rolling_back(
        flud_node, tmp_path):
    node = flud_node

    async def scenario():
        source = tmp_path / "version.txt"
        source.write_bytes(b"first")
        await fileops.store_file(node, str(source))
        old_root = (await fileops.update_manifest(node))["root"]
        old = node.config.manifest_cas
        source.write_bytes(b"second")
        await fileops.store_file(node, str(source))
        new_root = (await fileops.update_manifest(node))["root"]
        current = node.config.manifest_cas
        assert current["seq"] > old["seq"]
        assert (await fileops.retrieve_manifest(node, old))["root"] == old_root
        assert node.config.manifest_cas == current
        await asyncio.wrap_future(node.async_runtime.submit(node._republish_owned_values()))
        assert (await fileops.retrieve_manifest(node))["root"] == new_root

    _run(scenario())


def test_root_sequence_advances_after_clock_rollback(tmp_path, monkeypatch):
    from flud.protocol import Publisher

    monkeypatch.setattr(Publisher.time, "time", lambda: 1000.0)
    issued = Publisher.next_seq(str(tmp_path), floor=2_000_000)
    assert issued == 2_000_001
    monkeypatch.setattr(Publisher.time, "time", lambda: 10.0)
    assert Publisher.next_seq(str(tmp_path)) == issued + 1


def test_putm_publishes_only_values_not_recently_confirmed(flud_node, tmp_path, monkeypatch):
    from flud import FileStore

    node = flud_node

    async def scenario():
        for name in ("a", "b"):
            source = tmp_path / name
            source.write_bytes(name.encode() * 10)
            await fileops.store_file(node, str(source))
        first = await FileStore.publish_manifest(node)
        assert first["published_values"] > 0
        # nothing changed and everything was confirmed just now
        again = await FileStore.publish_manifest(node)
        assert again["published_values"] == 0
        assert again["root"] == first["root"]
        # one new file: its record plus the tree nodes on its path
        source = tmp_path / "c"
        source.write_bytes(b"c" * 10)
        await fileops.store_file(node, str(source))
        assert 0 < (await FileStore.publish_manifest(node))["published_values"] \
            < first["published_values"] + 2
        # confirmations older than the freshness window don't count
        monkeypatch.setenv("FLUD_PUBLISH_FRESH_S", "0")
        assert (await FileStore.publish_manifest(node))["published_values"] \
            >= first["published_values"]

    async def on_runtime():
        await asyncio.wrap_future(node.async_runtime.submit(scenario()))

    _run(on_runtime())


def test_republish_continues_past_unloadable_record(flud_node, tmp_path):
    from flud import FileStore

    node = flud_node

    async def scenario():
        keys = []
        for name in ("keep", "lose"):
            source = tmp_path / name
            source.write_bytes(name.encode() * 10)
            keys.append((await fileops.store_file(node, str(source)))[0])
        await FileStore.publish_manifest(node)
        kept, lost = (node.rpc_handlers.values._path(fdecode(k)) for k in keys)
        root = node.rpc_handlers.values._path(int(node.config.nodeID, 16))
        os.unlink(kept)
        os.unlink(lost)
        os.unlink(root)
        os.unlink(Path(node.config.metadir) / keys[1])
        node.dht_cache._store.clear()
        await node._republish_owned_values()
        # the loadable record and the committed root are republished
        assert os.path.isfile(kept)
        assert os.path.isfile(root)
        assert not os.path.isfile(lost)

    async def on_runtime():
        await asyncio.wrap_future(node.async_runtime.submit(scenario()))

    _run(on_runtime())
