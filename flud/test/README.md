# Testing Utilities

doctest is still the preferred unit-testing strategy where applicable, but much
of flud's networked behavior is exercised through integration and stress tests
under `flud/test`.

The maintained test surface is now native pytest modules, with
`FludFileOpTest.py` retained as a manual runner against an already running
flud network.

## Recommended Pytest Entry Points

Primitive protocol coverage:

```sh
poetry run pytest -vv flud/test/test_primitive_native.py
```

Primitive failure coverage:

```sh
poetry run pytest -vv flud/test/test_primitive_failure_native.py
```

DHT primitive coverage:

```sh
poetry run pytest -vv flud/test/test_kprimitive_native.py
```

File operation system coverage:

```sh
poetry run pytest -vv flud/test/test_fileop_native.py
```

Primitive stress coverage:

```sh
poetry run pytest -vv -m stress flud/test/test_primitive_stress_native.py
```

K-primitive stress coverage:

```sh
poetry run pytest -vv -m stress flud/test/test_kprimitive_stress_native.py
```

Transport, storage pipeline and membership:

```sh
poetry run pytest -vv flud/test/test_rpc_native.py          # RPC transport
poetry run pytest -vv flud/test/test_filestore_native.py    # v3 storage pipeline + repair
poetry run pytest -vv flud/test/test_holder_monitor_native.py  # noticing and repairing lost nodes, also after disaster recovery
poetry run pytest -vv flud/test/test_membership_native.py   # gossip, one-hop, batching
```

Run the native integration and stress suites together:

```sh
poetry run pytest -vv flud/test/test_primitive_native.py \
  flud/test/test_primitive_failure_native.py \
  flud/test/test_kprimitive_native.py \
  flud/test/test_fileop_native.py \
  flud/test/test_primitive_stress_native.py \
  flud/test/test_kprimitive_stress_native.py
```

Run all tests carrying the `integration` marker:

```sh
poetry run pytest -vv -m integration
```

Run only stress suites:

```sh
poetry run pytest -vv -m stress
```

Run the standalone DHT benchmark harness:

```sh
poetry run python3 flud/test/dht_benchmark.py
```

Example tuned run:

```sh
poetry run python3 flud/test/dht_benchmark.py \
  --nodes 25 \
  --clients 4 \
  --ops-per-phase 100 \
  --concurrency 25 \
  --warmup-ops 150 \
  --alpha 4 \
  --alpha-mode adaptive \
  --value-policy first \
  --output /tmp/dht-benchmark.json
```

Useful benchmark-specific knobs:

- `--alpha`: max in-flight lookup fanout per logical DHT operation
- `--alpha-mode=fixed|adaptive`: keep alpha constant or tune it from recent RPC outcomes
- `--value-policy=first|majority|quorum`: return on the first value hit, wait for majority
  support, or wait for an explicit `--read-quorum` count of matching responses
- `--write-quorum`: number of the k replica targets a `k_store` must reach before returning
  (defaults to `floor(k/2)+1`; remaining targets continue as best-effort background stores)
- `--read-quorum`: with `--value-policy=quorum`, matching-response count required to return
  (defaults to `k - write_quorum + 1`, satisfying Dynamo-style `W + R > N`)
- `--alpha` defaults to automatic: one-hop routing (all k closest known nodes
  queried at once) when the node's membership view has at least
  `FLUD_ONEHOP_MIN_VIEW` (default 2k) entries, else 3
- `--cold-only` / `--warm-only`: benchmark only one routing state
- `--attach`: benchmark an already-running emulated network instead of starting one

Note: the `warm` phases re-query the same keys resolved during `cold`, so
with the client-side TTL cache (`FLUD_DHT_CACHE_TTL_S`, default 30s) now in
place, `k_find_value [warm]` will report near-zero latency (a cache hit)
unless the phase runs longer than the TTL.

### Simulating network latency

By default every benchmark node runs on loopback, so DHT round trips cost
close to 0ms — that hides the effect changes have on real, WAN-latency
networks (DHT cost is dominated by round trips × RTT). Two flags inject an
artificial delay server-side into DHT RPCs only (FIND_NODE/FIND_VALUE/STORE;
file transfer and handshake endpoints are unaffected):

- `--dht-latency-ms`: fixed per-hop latency (`80`) or a range (`20-150`)
  resolved once *per node* at startup, giving each node its own fixed
  latency for a heterogeneous/asymmetric network instead of a uniform one.
- `--dht-latency-jitter-ms`: extra uniform random delay (0..jitter) added on
  top of `--dht-latency-ms` per RPC.

```sh
poetry run python3 flud/test/dht_benchmark.py \
  --dht-latency-ms 20-150 \
  --dht-latency-jitter-ms 15 \
  --output /tmp/dht-benchmark-wan.json
```

Run once with these flags unset (baseline) and once with them set, then diff
the two JSON outputs' `phases[].latency_seconds` to see how a change affects
real-world round-trip-bound latency, not just loopback speed. The same env
vars (`FLUD_SIM_DHT_LATENCY_MS`, `FLUD_SIM_DHT_JITTER_MS`) work with
`start-fludnodes` for manual/interactive testing of an emulated network.

## File-Operation Benchmark

`fileop_benchmark.py` measures end-to-end file operations: store, re-store
(dedup), cold retrieve, retrieve with storage nodes killed, and (with
`--disaster-sample`) publishing the manifest and recovering everything on a
fresh node that holds only the original identity key.  Storage nodes run
as separate OS processes by default (`--in-process` for quick runs).

```sh
make benchmark-fileops            # 24 nodes, WAN emulation, all workloads
make benchmark-fileops-quick      # small in-process smoke run
poetry run python3 flud/test/fileop_benchmark.py --workloads single,large,bulk \
    --net-latency-ms 20-150 --net-jitter-ms 15 --bw-mbps 100 \
    --kill-nodes 4 --disaster-sample 3
```

Workloads (`--workloads`, comma separated; groups `single`, `bulk`, `all`):
`tiny` (1 KB), `small` (64 KB), `normal` (1 MB), `normal10` (10 MB),
`large` (`--large-mb`, default 64), `bulk-small` (many 4 KB files),
`bulk-1mb`, `bulk-mixed` (a mixed-size tree), `modify` (re-store a large
file after changing 1% of it).

Per phase it reports wall time, MB/s, files/s, latency percentiles,
per-stage time (`FileOpMetrics` stage timers: hash, encode, upload,
fetch_shares, decode, ...), transport counters (RPCs by method, TCP
connects, bytes on the wire vs logical bytes), client and storage-node CPU
seconds, and storage amplification.  Compare two runs with:

```sh
poetry run python3 flud/test/bench_compare.py BEFORE.json AFTER.json [--fail-on-regression]
```

### Network emulation (all benchmarks, start-fludnodes)

`flud/protocol/NetSim.py`, configured per node by environment:

- `FLUD_SIM_NET_LATENCY_MS` / `FLUD_SIM_NET_JITTER_MS` (`--net-latency-ms`,
  `--net-jitter-ms`): RTT added to every request, and to every new
  connection's handshake -- so connection reuse shows up in measurements.
- `FLUD_SIM_BW_MBPS` (`--bw-mbps`): each node's link as a FIFO pipe of the
  given capacity.
- `FLUD_SIM_DHT_LATENCY_MS` / `FLUD_SIM_DHT_JITTER_MS`: latency on DHT RPCs
  only (the original DHT-benchmark knobs; superseded by the NET variables
  when those are set).

## Custom Pytest Options

Shared network target:

```sh
poetry run pytest --flud-host 127.0.0.1 ...
```

Stress concurrency and timeout knobs:

```sh
poetry run pytest -m stress \
  --flud-stress-primitive-concurrency=300 \
  --flud-stress-k-concurrency=200 \
  --flud-stress-timeout=60
```

Current defaults:

- `--flud-stress-primitive-concurrency=300`
- `--flud-stress-k-concurrency=200`
- `--flud-stress-timeout=60.0`

These can be lowered for local debugging or raised for heavier manual runs.

## Manual File-Op System Runner

`FludFileOpTest.py` is intentionally kept as a manual system-test driver
against an externally started flud network. Typical usage:

```sh
poetry run python3 flud/test/FludFileOpTest.py localhost 8082 8200
```

Useful environment knobs for that script:

- `FLUD_FILEOP_MIN_KNOWN_NODES`
- `FLUD_FILEOP_ROUTE_TIMEOUT`
- `FLUD_TEST_GATEWAY_CONNECT_TIMEOUT`
- `LOGLEVEL`
- `LOGFILTER`
- `FLUD_ASYNC_DIAG`
- `FLUD_ASYNCIO_CLIENT`
- `FLUD_ASYNCIO_SERVER`

## Emulated flud Networks

The current release of flud is geared towards testing and vetting emulated flud networks, as well as testing live flud networks among trusted nodes. Some tools to aid in the deployment of emulated flud networks are described below.

### start-fludnodes

start-fludnodes can be used to spawn multiple flud nodes on a single host.

'start-fludnodes N' will start up N nodes on increasing ports, creating FLUDHOME directories residing in ~/.fludNN where necessary.

### stop-fludnodes

stop-fludnodes is the corresponding method for stopping a batch of fludnodes started with start-fludnodes.

'stop-fludnodes N' will terminate N nodes.

### clean-fludnodes

clean-fludnodes will remove data and metadata from all ~/.fludNN directories.

### fludlocalclient

fludlocalclient connects to a specific FludNode and provides an interactive environment where you can issue commands, such as storing files, performing verify operations, etc. A typical invocation looks like this:

 ```sh
 FLUDHOME=~/.flud26 fludlocalclient
 ```

Where FLUDHOME indicates the directory containing the personality for the desired flud node. If FLUDHOME is ommitted, it defaults to ~/.flud.

fludlocalclient contains its own help. Type 'help' at the fludlocalclient prompt.



# Testing with Emulated flud Networks

## flud Network Emulation Tools

To start an emulated flud network of N nodes, do:

```sh
$ start-fludnodes N
```

To stop the emulated flud network of N nodes, do:

```sh
$ stop-fludnodes N
```
To clean out data from all emulated flud nodes, do:

```sh
$ clean-fludnodes
```

## Testing for Massive Failure (of nodes storing my data)

The following demonstrates the persistence of backed-up data even when a large portion of the flud backup network has failed. We do this by starting a local flud group with 75 nodes, failing 1/3rd of the nodes, and operating normally with only 2/3rd of the nodes. This should always work, except in extremely unlikely circumstances [insert statistical analysis here]. In fact, you should be able to completely recover data in instances where more than 1/3rd of the nodes fail.

### Method 1: start 75 flud nodes on a single host
We can start the 75 nodes at once:

```sh
$ start-fludnodes 75
```
Which will invoke 75 flud daemons, each with their own .fludX directory in $HOME. After running this command, you should have ~/.flud1 - ~/.flud75.

Now, with 75 nodes running, you could try storing some data, etc., then kill some of the nodes and see if you can recover the data. killNnodes.sh makes this easy:

```sh
$ stop-fludnodes 20
```
Will kill the first 20 instances started with startNodes above.


If you wanted to start some additional nodes later, you could do:

```sh
$ FLUDSTART=76 start-fludnodes 25 localhost 8084
```
(the FLUDSTART env variable just tells startNnodes to use ports 76 spots higher than the default, so that we don't try to reuse unavailable ports from the first invocation. The last two options indicate where the first node should try to bootstrap, so that the two pools of nodes can talk to each other.)

The same syntax can be used with stop-fludnodes to stop nodes in any range.

### Method 2: start 50 nodes on one host, 25 on another
Start nodes as above, but split the nodes between two machines. The start-fludnodes invocation on the second machine should give one of the nodes on the first machine as the gateway, so that the two pools can see each other.

Of course, the start-fludnodes and stop-fludnodes scripts are just a convenience. You can examine them to see how they start and stop nodes if you'd rather do this manually. For now, note that the pid for each instance is stored in ~/.fludX/fludnode.pid, and the node log is similarly stored as fludnode.log.

## Testing for Single Catastrophic Failure (of my node)
Suppose we lose our own node (the hard drive crashes, or the computer gets destroyed or stolen). This test case emulates such a failure and its recovery.

XXX: should really do the deed; send off credentials, remove the entire client .fludX dir, restore, etc.

Use start-fludnodes to bring up N nodes (where N is > 20)
Start up FludLocalClient for one of the nodes:
```sh
FLUDHOME=~/.flud5 fludlocalclient
```
Store a file[s]:
```sh
putf filename[s]
```
Store all metadata:
```sh
> putm
```
Destroy the node:
```sh
> exit
> rm ~/.flud5/dht/*
> rm ~/.flud5/meta/*
> rm ~/.flud5/store/*
```
Start up the FludLocalClient once again:
```sh
FLUDHOME=~/.flud5 fludlocalclient
```
See that the manifest is gone:
```sh
> list
```
Recover the manifest:
```sh
> getm
```
See that it worked:
```sh
> list
```
Recover the file[s]:
```sh
> getf filename[s]
```
