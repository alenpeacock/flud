#!/usr/bin/env python3
"""
End-to-end file-operation benchmark for flud.

Measures store / re-store (dedup) / retrieve / degraded-retrieve across a
matrix of file sizes and bulk workloads, reporting wall time, throughput,
per-stage time breakdowns (FileOpMetrics), transport counters (requests,
TCP connects, auth challenges, bytes on the wire), CPU time, peak RSS and
storage amplification.

By default storage nodes run as separate OS processes (one per node) so that
results aren't distorted by every node sharing one interpreter/GIL; the
benchmarking client is an in-process node (so its stages and transport can
be instrumented directly).  `--in-process` runs everything in one process
for quick iterations.

Network emulation (see flud/protocol/NetSim.py) is applied to every node:
  --net-latency-ms 20-150   RTT added per request + per new TCP connection
  --net-jitter-ms 15
  --bw-mbps 50              per-node FIFO link capacity

Examples:
  poetry run python3 flud/test/fileop_benchmark.py --workloads small,normal
  poetry run python3 flud/test/fileop_benchmark.py --net-latency-ms 20-150 \\
      --bw-mbps 50 --nodes 24
"""

import argparse
import asyncio
import json
import os
import platform
import random
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from zlib import crc32

import flud.FludFileOperations as fileops
from flud.async_runtime import maybe_await
from flud.fencode import fencode
from flud.protocol.FileOpMetrics import FileOpMetrics, TransportCounters
from flud.protocol.FludCommUtil import getCanonicalIP
from flud.test._standalone import start_test_node
from flud.test.dht_benchmark import (
    _fludhome,
    _git_commit,
    _series_summary,
    _wait_for_routing_population,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FLUDNODE_BIN = REPO_ROOT / "flud" / "bin" / "fludnode"

KB = 1024
MB = 1024 * 1024


# --------------------------------------------------------------------------
# workloads
# --------------------------------------------------------------------------

@dataclass
class Workload:
    name: str
    sizes: list           # list of file sizes (bytes), one entry per file
    concurrency: int
    description: str = ""
    modify_fraction: float = 0.0   # for the "modify" re-store workload

    @property
    def total_bytes(self):
        return sum(self.sizes)


def _build_workloads(args):
    w = {}
    w["tiny"] = Workload("tiny", [1 * KB] * args.single_count, 1,
            "single 1 KB files, sequential")
    w["small"] = Workload("small", [64 * KB] * args.single_count, 1,
            "single 64 KB files, sequential")
    w["normal"] = Workload("normal", [1 * MB] * args.single_count, 1,
            "single 1 MB files, sequential")
    w["normal10"] = Workload("normal10", [10 * MB] * max(1, args.single_count // 2), 1,
            "single 10 MB files, sequential")
    w["large"] = Workload("large", [args.large_mb * MB], 1,
            "one large file")
    w["bulk-small"] = Workload("bulk-small", [4 * KB] * args.bulk_small_count,
            args.bulk_concurrency, "many 4 KB files, concurrent")
    w["bulk-1mb"] = Workload("bulk-1mb", [1 * MB] * args.bulk_mb_count,
            args.bulk_concurrency, "many 1 MB files, concurrent")
    rng = random.Random(args.seed)
    mixed = []
    for _ in range(args.bulk_mixed_count):
        r = rng.random()
        if r < 0.70:
            mixed.append(rng.randint(100, 16 * KB))
        elif r < 0.95:
            mixed.append(rng.randint(16 * KB, 2 * MB))
        else:
            mixed.append(rng.randint(2 * MB, 20 * MB))
    w["bulk-mixed"] = Workload("bulk-mixed", mixed, args.bulk_concurrency,
            "mixed-size tree (70% <16K, 25% <2M, 5% <20M)")
    w["modify"] = Workload("modify", [args.large_mb * MB], 1,
            "re-store a large file after modifying 1% of it",
            modify_fraction=0.01)
    groups = {
        "single": ["tiny", "small", "normal", "normal10"],
        "bulk": ["bulk-small", "bulk-1mb", "bulk-mixed"],
        "all": list(w.keys()),
    }
    selected = []
    for name in args.workloads.split(","):
        name = name.strip()
        if not name:
            continue
        for item in groups.get(name, [name]):
            if item not in w:
                raise SystemExit("unknown workload %r (choices: %s)"
                        % (item, ", ".join(list(w) + list(groups))))
            if item not in selected:
                selected.append(item)
    return [w[name] for name in selected]


def _write_random_file(path, size, rng):
    # random (incompressible, non-dedupable) content, written in 1 MB chunks
    remaining = size
    with open(path, "wb") as f:
        while remaining > 0:
            n = min(MB, remaining)
            f.write(rng.randbytes(n))
            remaining -= n


def _crc32(path):
    value = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(MB), b""):
            value = crc32(chunk, value)
    return value & 0xFFFFFFFF


# --------------------------------------------------------------------------
# cluster
# --------------------------------------------------------------------------

@dataclass
class Cluster:
    host: str
    gateway_port: int
    client: object
    in_process_nodes: list = field(default_factory=list)
    procs: list = field(default_factory=list)     # (port, Popen, home)
    homes: list = field(default_factory=list)
    temp_root: str = ""


def _netsim_env(args):
    env = {}
    if args.net_latency_ms:
        env["FLUD_SIM_NET_LATENCY_MS"] = args.net_latency_ms
    if args.net_jitter_ms:
        env["FLUD_SIM_NET_JITTER_MS"] = str(args.net_jitter_ms)
    if args.bw_mbps:
        env["FLUD_SIM_BW_MBPS"] = str(args.bw_mbps)
    return env


@contextmanager
def _env(overrides):
    previous = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _port_open(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex((host, port)) == 0


def _wait_port(host, port, proc, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("node on port %d exited (rc=%s)" % (port, proc.returncode))
        if _port_open(host, port):
            return
        time.sleep(0.1)
    raise RuntimeError("timed out waiting for node on port %d" % port)


def _spawn_node(args, home, port, gateway_port=None):
    env = dict(os.environ)
    env.update(_netsim_env(args))
    env["FLUDHOME"] = str(home)
    env["FLUDPORT"] = str(port)
    cmd = [sys.executable, str(FLUDNODE_BIN)]
    if gateway_port is not None:
        cmd += [args.host, str(gateway_port), str(port)]
    else:
        cmd += [str(port)]
    home.mkdir(parents=True, exist_ok=True)
    log = open(home / "bench-node.out", "wb")
    proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT,
            cwd=str(REPO_ROOT), start_new_session=True)
    return proc


async def _start_cluster(args):
    host = getCanonicalIP(args.host)
    temp_root = tempfile.mkdtemp(prefix="flud-fileop-bench-", dir="/tmp")
    homes = [Path(temp_root) / ("node%d" % i) for i in range(args.nodes)]
    cluster = Cluster(host=host, gateway_port=args.base_port, client=None,
            homes=homes, temp_root=temp_root)
    netenv = _netsim_env(args)
    try:
        if args.in_process:
            for index, home in enumerate(homes):
                with _env(netenv), _fludhome(home):
                    node = start_test_node(args.base_port + index)
                if index:
                    fut = node.async_runtime.submit(
                        node._async_connectViaGateway(host, args.base_port))
                    fut.result(timeout=args.timeout)
                cluster.in_process_nodes.append(node)
        else:
            gw = _spawn_node(args, homes[0], args.base_port)
            cluster.procs.append((args.base_port, gw, homes[0]))
            _wait_port(host, args.base_port, gw, args.timeout)
            for index, home in enumerate(homes[1:], start=1):
                port = args.base_port + index
                proc = _spawn_node(args, home, port, gateway_port=args.base_port)
                cluster.procs.append((port, proc, home))
            for port, proc, _ in cluster.procs:
                _wait_port(host, port, proc, args.timeout)

        client_home = Path(temp_root) / "client"
        client_port = args.base_port + args.nodes + 1
        with _env(netenv), _fludhome(client_home):
            client = start_test_node(client_port)
        fut = client.async_runtime.submit(
            client._async_connectViaGateway(host, args.base_port))
        fut.result(timeout=args.timeout)
        for index in range(args.nodes):
            await client.client.get_id(host, args.base_port + index)
        _wait_for_routing_population(client, max(1, args.nodes - 1), args.timeout)
        cluster.client = client
        # give subprocess nodes a moment to finish their own bootstrap
        await asyncio.sleep(args.settle_seconds)
        return cluster
    except Exception:
        _stop_cluster(cluster)
        raise


def _stop_cluster(cluster):
    if cluster.client is not None:
        try:
            cluster.client.stop()
        except Exception:
            pass
    for node in reversed(cluster.in_process_nodes):
        try:
            node.stop()
        except Exception:
            pass
    for _, proc, _ in cluster.procs:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                proc.terminate()
    for _, proc, _ in cluster.procs:
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
    if cluster.temp_root and not getattr(cluster, "keep", False):
        shutil.rmtree(cluster.temp_root, ignore_errors=True)


def _kill_nodes(cluster, count, rng):
    """Kills `count` storage nodes (never the gateway).  Returns ports."""
    killed = []
    if cluster.procs:
        candidates = [item for item in cluster.procs[1:] if item[1].poll() is None]
        for port, proc, _ in rng.sample(candidates, min(count, len(candidates))):
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            killed.append(port)
    else:
        candidates = cluster.in_process_nodes[1:]
        for node in rng.sample(candidates, min(count, len(candidates))):
            node.stop()
            killed.append(node.config.port)
    return killed


_INDEX_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal")


def _dir_bytes(path):
    """Bytes of stored data under path (storage nodes' local index
    databases are excluded: they're bookkeeping, not stored shares, and
    their fixed overhead would dominate small workloads)."""
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            if name.endswith(_INDEX_SUFFIXES):
                continue
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _storage_bytes(cluster):
    store = dht = 0
    for home in cluster.homes:
        store += _dir_bytes(home / "store")
        dht += _dir_bytes(home / "dht")
    return {"store_bytes": store, "dht_bytes": dht}


def _parse_cputime(value):
    # ps cputime formats: [[dd-]hh:]mm:ss[.ss]
    value = value.strip()
    if not value:
        return 0.0
    days = 0
    if "-" in value:
        d, value = value.split("-", 1)
        days = int(d)
    parts = [float(p) for p in value.split(":")]
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + p
    return days * 86400 + seconds


def _storage_cpu_seconds(cluster):
    pids = [str(proc.pid) for _, proc, _ in cluster.procs if proc.poll() is None]
    if not pids:
        return None
    try:
        out = subprocess.check_output(["ps", "-o", "time=", "-p", ",".join(pids)],
                text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return None
    return sum(_parse_cputime(line) for line in out.splitlines() if line.strip())


def _self_cpu_seconds():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def _peak_rss_bytes():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == "darwin" else rss * 1024


# --------------------------------------------------------------------------
# operations
# --------------------------------------------------------------------------

async def _run_on_node(node, coro):
    return await maybe_await(node.async_runtime.submit(coro))


async def _timed_op(node, op_type, coro_factory, timeout, **context):
    metrics = FileOpMetrics(op_type, **context)
    with metrics.bind():
        try:
            result = await asyncio.wait_for(
                    _run_on_node(node, coro_factory()), timeout)
            metrics.finish_success()
            return metrics, result
        except Exception as exc:
            metrics.finish_failure(exc)
            return metrics, None


async def _run_concurrent(items, concurrency, fn):
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _one(item):
        async with sem:
            return await fn(item)

    return await asyncio.gather(*[_one(item) for item in items])


def _summarize(name, workload, ops, wall, before, after, logical_bytes, extra=None):
    durations = [op.duration_seconds for op in ops if op.status == "success"]
    stages = {}
    stage_counts = {}
    counters = {}
    for op in ops:
        for k, v in op.stages.items():
            stages[k] = stages.get(k, 0.0) + v
        for k, v in op.stage_counts.items():
            stage_counts[k] = stage_counts.get(k, 0) + v
        for k, v in op.counters.items():
            counters[k] = counters.get(k, 0) + v
    transport = TransportCounters.diff(after["transport"], before["transport"])
    failed = [op for op in ops if op.status != "success"]
    summary = {
        "phase": name,
        "workload": workload.name,
        "files": len(ops),
        "succeeded": len(ops) - len(failed),
        "failed": len(failed),
        "errors": [op.error for op in failed[:5]],
        "logical_bytes": logical_bytes,
        "wall_seconds": wall,
        "throughput_mb_s": (logical_bytes / MB / wall) if wall > 0 else None,
        "files_per_s": (len(ops) / wall) if wall > 0 else None,
        "latency_seconds": _series_summary(durations),
        "stage_seconds_total": stages,
        "stage_counts": stage_counts,
        "op_counters": counters,
        "transport": transport,
        "requests_per_file": (transport.get("requests", 0) / len(ops)) if ops else None,
        "wire_amplification": (
            transport.get("bytes_sent", 0) / logical_bytes
            if logical_bytes and name.startswith("store") else
            transport.get("bytes_received", 0) / logical_bytes
            if logical_bytes else None),
        "client_cpu_seconds": after["cpu"] - before["cpu"],
        "storage_cpu_seconds": (
            after["storage_cpu"] - before["storage_cpu"]
            if after["storage_cpu"] is not None and before["storage_cpu"] is not None
            else None),
    }
    if extra:
        summary.update(extra)
    return summary


def _snapshot(cluster):
    return {
        "transport": cluster.client.counters.snapshot(),
        "cpu": _self_cpu_seconds(),
        "storage_cpu": _storage_cpu_seconds(cluster),
    }


def _print_summary(s):
    lat = s["latency_seconds"]
    tp = s["throughput_mb_s"]
    stages = ", ".join("%s=%.2fs" % (k, v) for k, v in
            sorted(s["stage_seconds_total"].items(), key=lambda kv: -kv[1])[:6])
    print("  %-16s %-12s files=%d ok=%d wall=%.2fs %s p50=%s req/file=%s conns=%s 401s=%s"
            % (s["phase"], s["workload"], s["files"], s["succeeded"], s["wall_seconds"],
               ("%.2fMB/s" % tp) if tp is not None else "-",
               ("%.3fs" % lat["p50"]) if lat["p50"] is not None else "-",
               ("%.1f" % s["requests_per_file"]) if s["requests_per_file"] is not None else "-",
               s["transport"].get("tcp_connects", 0),
               s["transport"].get("auth_challenges", 0)))
    if stages:
        print("      stages: %s" % stages)
    if s["failed"]:
        print("      errors: %s" % s["errors"][:2])


def _drop_client_caches(node):
    """Retrieves are measured cold: drop in-memory caches a store warms up
    (decrypted pack cache, DHT value cache) so retrieve numbers reflect
    fetching from the network, as in a real restore."""
    fs = getattr(node, "filestore", None)
    if fs is not None:
        cache = fs.pack_cache
        cache._d.clear()
        cache.size = 0
    dht_cache = getattr(node, "dht_cache", None)
    if dht_cache is not None and hasattr(dht_cache, "_store"):
        dht_cache._store.clear()


async def _settle(cluster, seconds):
    """Waits for background work (aggregate tarball flushes, background
    quorum stores) to drain, so it's attributed to the phase that caused
    it."""
    if seconds > 0:
        await asyncio.sleep(seconds)


async def _bench_workload(args, cluster, workload, rng, data_root):
    node = cluster.client
    wdir = Path(data_root) / workload.name
    wdir.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, size in enumerate(workload.sizes):
        path = wdir / ("f%05d.bin" % i)
        _write_random_file(path, size, rng)
        paths.append(str(path))
    crcs = {path: _crc32(path) for path in paths}
    logical = workload.total_bytes
    results = []
    keys = {}

    async def _store(path):
        metrics, result = await _timed_op(node, "store", lambda: fileops.store_file(node, path),
                args.op_timeout, path=path)
        if result is not None:
            keys[path] = result[0] if isinstance(result, (tuple, list)) else result
        return metrics

    storage_before = _storage_bytes(cluster)
    before = _snapshot(cluster)
    t0 = time.perf_counter()
    ops = await _run_concurrent(paths, workload.concurrency, _store)
    wall = time.perf_counter() - t0
    await _settle(cluster, args.settle_seconds)
    after = _snapshot(cluster)
    storage_after = _storage_bytes(cluster)
    stored = storage_after["store_bytes"] - storage_before["store_bytes"]
    results.append(_summarize("store", workload, ops, wall, before, after, logical, {
        "stored_bytes": stored,
        "storage_amplification": (stored / logical) if logical else None,
        "dht_bytes": storage_after["dht_bytes"] - storage_before["dht_bytes"],
    }))
    _print_summary(results[-1])

    if workload.modify_fraction:
        # modify a contiguous region of each file and re-store
        for path in paths:
            size = os.path.getsize(path)
            n = max(1, int(size * workload.modify_fraction))
            off = rng.randrange(0, max(1, size - n))
            with open(path, "r+b") as f:
                f.seek(off)
                f.write(rng.randbytes(n))
            crcs[path] = _crc32(path)
        phase = "store-modified"
    else:
        phase = "restore-dedup"
    if not args.skip_restore or workload.modify_fraction:
        before = _snapshot(cluster)
        t0 = time.perf_counter()
        ops = await _run_concurrent(paths, workload.concurrency, _store)
        wall = time.perf_counter() - t0
        await _settle(cluster, args.settle_seconds)
        after = _snapshot(cluster)
        results.append(_summarize(phase, workload, ops, wall, before, after, logical))
        _print_summary(results[-1])

    # retrieve: remove originals, retrieve by key, verify content
    for path in paths:
        os.remove(path)

    async def _retrieve(path):
        key = keys.get(path)
        if key is None:
            m = FileOpMetrics("retrieve", path=path)
            m.finish_failure(RuntimeError("no stored key"))
            return m
        metrics, result = await _timed_op(node, "retrieve",
                lambda: fileops.retrieve_filename(node, path), args.op_timeout, path=path)
        if metrics.status == "success":
            if not os.path.exists(path) or _crc32(path) != crcs[path]:
                metrics.status = "failure"
                metrics.error = {"type": "Corrupt", "message": "content mismatch %s" % path}
        return metrics

    _drop_client_caches(node)
    before = _snapshot(cluster)
    t0 = time.perf_counter()
    ops = await _run_concurrent(paths, workload.concurrency, _retrieve)
    wall = time.perf_counter() - t0
    after = _snapshot(cluster)
    results.append(_summarize("retrieve", workload, ops, wall, before, after, logical))
    _print_summary(results[-1])
    return results, {path: keys.get(path) for path in paths}, crcs


async def _bench_degraded(args, cluster, stored, rng):
    """Kill nodes, then retrieve a sample of previously stored files."""
    killed = _kill_nodes(cluster, args.kill_nodes, rng)
    print("killed %d storage nodes: %s" % (len(killed), killed))
    node = cluster.client
    sample = []
    for wname, (keys, crcs) in stored.items():
        items = [(p, k) for p, k in keys.items() if k is not None]
        rng.shuffle(items)
        sample.extend((wname, p, k, crcs[p]) for p, k in items[:args.degraded_sample])
    for _, path, _, _ in sample:
        if os.path.exists(path):
            os.remove(path)
    ops = []
    _drop_client_caches(node)
    before = _snapshot(cluster)
    t0 = time.perf_counter()
    for wname, path, key, crc in sample:
        metrics, _ = await _timed_op(node, "retrieve-degraded",
                lambda: fileops.retrieve_filename(node, path), args.op_timeout,
                path=path, workload=wname)
        if metrics.status == "success" and (not os.path.exists(path) or _crc32(path) != crc):
            metrics.status = "failure"
            metrics.error = {"type": "Corrupt", "message": path}
        ops.append(metrics)
    wall = time.perf_counter() - t0
    after = _snapshot(cluster)
    logical = sum(os.path.getsize(p) for _, p, _, _ in sample if os.path.exists(p))
    wl = Workload("degraded", [0] * len(sample), 1)
    summary = _summarize("retrieve-degraded", wl, ops, wall, before, after, logical,
            {"killed_nodes": killed})
    _print_summary(summary)
    return summary


async def _bench_disaster(args, cluster, stored, rng):
    """Disaster recovery: publish the manifest (PUTM), then stand up a
    brand-new node holding nothing but the original node's identity key,
    rebuild the manifest from the network (GETM) and restore a sample of
    files by name.  Measures the fully-cold, nothing-local path."""
    results = []
    node = cluster.client
    wl = Workload("disaster", [0], 1)

    before = _snapshot(cluster)
    t0 = time.perf_counter()
    metrics, _ = await _timed_op(node, "putm", lambda: fileops.update_manifest(node),
            args.op_timeout)
    wall = time.perf_counter() - t0
    after = _snapshot(cluster)
    results.append(_summarize("publish-manifest", wl, [metrics], wall, before, after, 0))
    _print_summary(results[-1])

    # "lose" the client machine: stop it; a new node gets only identity.key
    old_home = Path(node.config.fludhome)
    node.stop()
    new_home = Path(cluster.temp_root) / "restored-client"
    new_home.mkdir()
    shutil.copy(old_home / "identity.key", new_home / "identity.key")
    port = args.base_port + args.nodes + 2
    with _env(_netsim_env(args)), _fludhome(new_home):
        fresh = start_test_node(port)
    fut = fresh.async_runtime.submit(fresh._async_connectViaGateway(cluster.host, args.base_port))
    fut.result(timeout=args.timeout)
    cluster.client = fresh
    assert fresh.config.nodeID == node.config.nodeID

    before = _snapshot(cluster)
    t0 = time.perf_counter()
    metrics, result = await _timed_op(fresh, "getm",
            lambda: fileops.retrieve_manifest(fresh), args.op_timeout)
    wall = time.perf_counter() - t0
    after = _snapshot(cluster)
    results.append(_summarize("recover-manifest", wl, [metrics], wall, before, after, 0,
            {"result": result if isinstance(result, dict) else str(result)}))
    _print_summary(results[-1])

    sample = []
    for wname, (keys, crcs) in stored.items():
        items = [p for p, k in keys.items() if k is not None]
        rng.shuffle(items)
        sample.extend((p, crcs[p]) for p in items[:args.disaster_sample])
    for path, _ in sample:
        if os.path.exists(path):
            os.remove(path)

    async def _restore(item):
        path, crc = item
        m, _ = await _timed_op(fresh, "restore",
                lambda: fileops.retrieve_filename(fresh, path), args.op_timeout, path=path)
        if m.status == "success" and (not os.path.exists(path) or _crc32(path) != crc):
            m.status = "failure"
            m.error = {"type": "Corrupt", "message": path}
        return m

    before = _snapshot(cluster)
    t0 = time.perf_counter()
    ops = await _run_concurrent(sample, args.bulk_concurrency, _restore)
    wall = time.perf_counter() - t0
    after = _snapshot(cluster)
    logical = sum(os.path.getsize(p) for p, _ in sample if os.path.exists(p))
    results.append(_summarize("restore-after-loss", Workload("disaster", [0] * len(sample), 1),
            ops, wall, before, after, logical))
    _print_summary(results[-1])
    return results


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def _build_parser():
    p = argparse.ArgumentParser(description="Benchmark flud file operations.")
    p.add_argument("--nodes", type=int, default=24, help="storage nodes")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--base-port", type=int, default=19080)
    p.add_argument("--in-process", action="store_true",
            help="run storage nodes in this process (faster startup, shared GIL)")
    p.add_argument("--workloads", default="single,large,bulk",
            help="comma list of workloads or groups (single, bulk, all; or "
                 "tiny, small, normal, normal10, large, bulk-small, bulk-1mb, "
                 "bulk-mixed, modify)")
    p.add_argument("--single-count", type=int, default=4)
    p.add_argument("--large-mb", type=int, default=64)
    p.add_argument("--bulk-small-count", type=int, default=100)
    p.add_argument("--bulk-mb-count", type=int, default=20)
    p.add_argument("--bulk-mixed-count", type=int, default=60)
    p.add_argument("--bulk-concurrency", type=int, default=8)
    p.add_argument("--skip-restore", action="store_true",
            help="skip the dedup re-store phase")
    p.add_argument("--kill-nodes", type=int, default=0,
            help="after all workloads, kill this many nodes and retrieve a sample")
    p.add_argument("--degraded-sample", type=int, default=2)
    p.add_argument("--disaster-sample", type=int, default=0,
            help="after the workloads: publish the manifest, recover it on a "
                 "fresh node holding only the identity key, and restore this "
                 "many files per workload (format v3 / current code only)")
    p.add_argument("--net-latency-ms", default=None,
            help="RTT per request and per new connection ('N' or 'MIN-MAX')")
    p.add_argument("--net-jitter-ms", type=float, default=0.0)
    p.add_argument("--bw-mbps", type=float, default=0.0)
    p.add_argument("--timeout", type=float, default=60.0, help="startup timeout")
    p.add_argument("--op-timeout", type=float, default=900.0)
    p.add_argument("--settle-seconds", type=float, default=3.0)
    p.add_argument("--seed", type=int, default=1337)
    p.add_argument("--output", default=None)
    p.add_argument("--keep", action="store_true", help="keep node dirs/logs")
    p.add_argument("--log-file", default=None,
            help="write flud logs from this process (client + in-process nodes)")
    p.add_argument("--log-level", default="INFO",
            choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p


def _default_output_path():
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return REPO_ROOT / "dht-benchmark-runs" / ("fileop-benchmark-%s.json" % stamp)


async def _run(args):
    rng = random.Random(args.seed)
    workloads = _build_workloads(args)
    print("starting cluster: %d storage nodes (%s)%s" % (
        args.nodes, "in-process" if args.in_process else "multi-process",
        (" netsim=%s" % _netsim_env(args)) if _netsim_env(args) else ""))
    t0 = time.perf_counter()
    cluster = await _start_cluster(args)
    cluster.keep = args.keep
    print("cluster up in %.1fs (temp root %s)" % (time.perf_counter() - t0, cluster.temp_root))
    data_root = Path(cluster.temp_root) / "data"
    phases = []
    stored = {}
    try:
        for workload in workloads:
            print("workload %s: %d files, %.1f MB, concurrency %d -- %s" % (
                workload.name, len(workload.sizes), workload.total_bytes / MB,
                workload.concurrency, workload.description))
            results, keys, crcs = await _bench_workload(args, cluster, workload, rng, data_root)
            phases.extend(results)
            stored[workload.name] = (keys, crcs)
        if args.disaster_sample:
            phases.extend(await _bench_disaster(args, cluster, stored, rng))
        if args.kill_nodes:
            phases.append(await _bench_degraded(args, cluster, stored, rng))
        payload = {
            "benchmark": "fileop",
            "benchmark_version": 1,
            "timestamp": time.time(),
            "git_commit": _git_commit(),
            "seed": args.seed,
            "config": {k: v for k, v in vars(args).items()},
            "environment": {
                "platform": platform.platform(),
                "python_version": platform.python_version(),
                "cpu_count": os.cpu_count(),
            },
            "client_peak_rss_bytes": _peak_rss_bytes(),
            "phases": phases,
        }
        out = Path(args.output) if args.output else _default_output_path()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str))
        print("wrote results to %s" % out)
        return out
    finally:
        _stop_cluster(cluster)


def main(argv=None):
    args = _build_parser().parse_args(argv)
    if args.log_file:
        import logging
        handler = logging.FileHandler(args.log_file)
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(threadName)s %(name)s %(levelname)s %(message)s"))
        handler.setLevel(getattr(logging, args.log_level))
        logging.getLogger("flud").addHandler(handler)
        logging.getLogger("flud").setLevel(getattr(logging, args.log_level))
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
