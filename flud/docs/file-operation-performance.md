# File-Operation Performance: Redesign & Results

This is the follow-on to `dht-metadata-performance.md`. That document
tuned the DHT's *semantics* (quorum writes, TTL cache, manifest as a CAS
tree, concurrent PUTF). It never measured the file data path or the
transport, and those turned out to dominate the cost of every file
operation. This document records:

- what was measured;
- what was changed, in five phases: measurement, fixes, transport,
  storage pipeline, and metadata/DHT;
- the trade-offs;
- before/after numbers.

The formats are a **clean break**: v2 nodes and data aren't readable by v3
nodes. Test networks must be wiped.

## Where the time went (before)

Traced from the code and confirmed with `flud/test/fileop_benchmark.py`
(baseline: `dht-benchmark-runs/baseline-p0/`).

**Storing a 1 KB file cost about 90 HTTP requests, about 90 TCP
connections and about 2.6 s.** Two reasons:

- Every file, whatever its size, became 40 shares (k=20 + 20 parity) on 40
  nodes, plus 40 metadata shares.
- Each share smaller than 512 KB (that is, every file under about 10 MB)
  waited for a 2 s tarball-aggregation debounce.

**Every STORE, RETRIEVE, VERIFY and DELETE request went through a 401
challenge.**

- The server buffered the whole request body *before* checking auth, so
  every share was uploaded twice.
- Each request cost an RSA-2048 private-key operation.
- `force_close=True`, plus `Connection: close` on the 401, meant no
  connection was ever reused.

**The file data passed through the event loop in 16-byte pieces.**

- AES-CBC ran 16 bytes per Python call, on the event loop, in both
  directions.
- The file was read 6 times and written 3 times on store; retrieve wrote 4
  temp copies (rec1/rec2/rec3).
- A 64 MB file stored at 6.9 MB/s, and the whole node stalled while it
  did.

**Re-storing an unchanged file cost 740–980 requests.** Because the IV was
random, convergent dedup never matched. Each re-store took the "attach
metadata" path: 40 full DHT lookups plus 80 VERIFYs.

**DHT lookups never terminated early.** The lookup loop refilled from *any*
pending candidate, not only those closer than the k-th best. It visited
about 22 of 25 nodes, which matches the WAN DHT baseline: k_find_node at
p50 7.9 s.

**Retrieve ran a full DHT lookup per share**, about 20 lookups per file,
even though the node was usually already in the routing table.

**Timeouts were 1900–3800 s with 5 immediate retries.** Refused
connections were retried 5 times back-to-back.

**Correctness bugs found along the way:**

- Concurrent retrieves shared temp-file names, so they deleted each
  other's shares.
- Identical files stored concurrently "piggybacked" on a DHT lookup task
  instead of on the store itself, which crashed.
- Retrieved shares were never hash-checked.
- `getCanonicalIP` did a blocking reverse-DNS lookup on every RPC.
- Nodes advertised their (often unresolvable) FQDN in routing responses.

## What changed

### Phase 0: measurement (`fileop_benchmark.py`, `FileOpMetrics`, `NetSim`, `bench_compare.py`)

- **Benchmark harness.** End-to-end benchmark across file sizes (1 KB up to
  `--large-mb`) and bulk workloads. Storage nodes run as separate
  processes by default.
- **Phases.** store, dedup re-store, *cold* retrieve, retrieve with nodes
  killed, and disaster recovery (PUTM, then a fresh node holding only the
  identity key runs GETM and restores files).
- **Per-stage timers** via a contextvar-bound `FileOpMetrics`.
- **Transport counters**: RPCs by method, connects, bytes on the wire.
- **CPU and storage amplification.**
- **WAN emulation** for every endpoint: per-request RTT, per-connection
  handshake RTT, and per-node link bandwidth.
- **`bench_compare.py`** diffs any two runs and flags regressions.

### Phase 1: fixes that carry forward

- **Standard Kademlia termination.** Only the k-closest shortlist is ever
  queried, and the lookup stops once every node in it has answered
  (`_LookupFrontier.shortlist_pending`). On a 300-node synthetic network
  that's 16 queries instead of 66.
- **RTT-aware timeouts and retries** (`PeerStats.py`).
  - Timeout = srtt + 4·rttvar, clamped to 1–10 s for DHT RPCs.
  - Transfer timeouts scale with size and use an idle timeout.
  - Retries back off exponentially with jitter.
  - An unreachable peer is retried at most once.
- **Node IDs resolve locally first.** Addresses come from the routing table
  or known-nodes table; an iterative lookup runs only on a miss.
- **Retrieve fixes:** a private work dir per operation, no global decode
  lock, and every share checked against its content address.

### Phase 2: transport (`rpc.py`, `identity.py`, `RpcHandlers.py`, `BlockStore.py`)

**Identity.**
- Ed25519 node keys; node ID = SHA-256(public key), the same 256-bit ID
  space as before. This replaces RSA-2048 peer keys and the
  617-digit modulus that was in every URL.
- An X25519 key is kept alongside it for sealing.

**One persistent, mutually authenticated connection per peer**
(`PeerPool`).
- TLS 1.3 from the stdlib `ssl` module, at about 1.5 GB/s on loopback.
- The client pins the certificate's key to the expected node ID.
- The client authenticates by signing (server key, fresh nonce, client
  key, advertised port) once per connection. This defeats relay and
  replay, and the group-membership proof is checked at the same time.

**msgpack framing with request IDs.**
- Any number of RPCs multiplex over one connection.
- Bodies stream as 256 KB DATA frames under TCP backpressure.

**Server storage.** Blocks are plain content-addressed files, hashed while
they stream in (one write, no re-read). Owners and metadata live in a
SQLite index. This replaces BlockFile's rewrite-in-place trailers and
the whole-tarball gunzip/append/re-gzip that ran on every small STORE.

**Removed:** the HTTP/aiohttp stack, the challenge/401 auth, double
uploads, values carried in URLs, `eval()`-parsed responses, hidden GETID
storms, client and server tarball aggregation, `BlockFile`,
`TarfileUtils` and `fludfilefec`.

**Local client protocol.** Request tags (`#<id> CMD?data`) let one
connection multiplex. That retires `sendPUTF`'s pool of separately
authenticated sibling connections, and lifts the global limit of one
concurrent FNDN/FNDV/LIST.

### Phase 3: storage pipeline, format v3 (`codec.py`, `FileStore.py`)

**One in-memory pass per segment (about 4 MiB), on worker threads.** zfec
and AES-GCM both release the GIL. The steps:

1. `segK = HMAC-SHA256(convergence secret, plaintext)`
2. `SI = H(segK)`
3. AES-256-GCM (deterministic nonce: one key per plaintext)
4. zfec
5. content-address each share

Pipeline depth is bounded, and no temp files are written on the client.

**Size-adaptive redundancy:**

| Class | Size | Stored as | Cost |
|---|---|---|---|
| inline | ≤ 4 KiB | inside the file's sealed record | no shares |
| pack | ≤ 1 MiB | appended to a pack (sealed at 4 MiB, or 50 ms after its first entry); a pack is one segment | one share set per pack |
| segments | > 1 MiB | content-defined segments (FastCDC: 1–8 MiB, about 4.3 MiB on average), each RS(k=15, n=30) | 2x (same as before) |

- On networks with fewer than n nodes, n shrinks to the node count and k
  shrinks with it, keeping the 1/2 rate (`codec.code_params`; 24 nodes →
  12-of-24), instead of piling shares onto a few nodes.
- Every threshold is an env knob: `FLUD_INLINE_MAX`, `FLUD_PACK_MAX`,
  `FLUD_PACK_TARGET`, `FLUD_PACK_LINGER_MS`, `FLUD_SEGMENT_SIZE`,
  `FLUD_CODE_K`, `FLUD_CODE_N`.

**Durability: any 15 simultaneous node losses.**
- Every segment and pack is 15-of-30, with each share on a distinct node,
  so any 15 of its 30 holders can be lost at once. The old design (20 data
  + 20 parity shares) tolerated 20 at the same 2x overhead. 15-of-30 uses
  30 shares per segment instead of 40, each about 280 KB.
- Shares are never placed on the storing node itself when other nodes
  exist; a backup must survive losing that machine, so a local share
  would silently cost one unit of tolerance.
- Everything replicated in the DHT (file records, inline files, manifest
  tree nodes and the root pointer) goes to k = 16 nodes
  (`FludkRouting.k`, raised from 12), so metadata also survives 15
  losses once fully replicated. A batched publish (file records, manifest
  tree nodes, the root pointer) counts as done at 12 acknowledgments from
  distinct nodes (`FLUD_METADATA_REPLICA_TARGET`, bounded by the number of
  targets and never below `FLUD_MIN_METADATA_REPLICAS` = 2 outside test
  mode); the republish loop fills in the rest.
- A store succeeds only once all n shares of a segment are placed (failed
  puts first fail over to spare nodes), on at least
  `FLUD_MIN_INDEPENDENT_HOLDERS` = 2 distinct nodes. Repair places
  regenerated shares on nodes holding nothing of that segment. On a small
  network it falls back to holders that passed the audit, and never
  prefers one that just failed it.
- Records stay small at any file size. Each segment descriptor carries
  its 30 share locations (about 3.6 KB), and a record is one DHT value
  (`fencode` caps values at 64 KiB). So a segment list over 16 KiB
  (`FLUD_SEG_LIST_INLINE_MAX`; about 4 segments, a 16 MB file) is
  serialized and stored as segments itself, 15-of-30 and convergently
  encrypted like file data. The record keeps only those descriptors,
  nesting again if needed (`segs_ref`/`segs_depth`). A sealed copy of
  each list chunk is cached in `metadir/seglists/`, so normal retrieves
  and republishes don't fetch it. Before this, any file over about
  100 MB failed to store at 10-of-16, and over about 50 MB at 15-of-30.
- **Disappeared nodes are noticed directly** (`HolderMonitor.py`). Each
  node pings every node holding its shares every
  `FLUD_HOLDER_CHECK_INTERVAL_S` = 10 minutes: one small request per
  holder, however many shares it has. A holder unreachable for
  `FLUD_NODE_GRACE_S` = 24 hours, over at least 3 checks, counts as gone,
  and every segment with a share there is repaired, those missing the
  most shares first, `FLUD_REPAIR_CONCURRENCY` = 4 at a time.
  - The segment index maps holders to segments, and persists how long each
    holder has been down.
  - If no holder answers, the round is ignored: the problem is probably
    local. Before a node is written off, the DHT is asked whether it has
    moved to another address.
  - When the repairs finish, records are republished at once, so a
    disaster recovery sees the new locations.
- Within the grace period, the random audit also leaves an unreachable
  node's shares alone. The exception is a segment that has used up more
  than half of its loss tolerance (on 15-of-30, fewer than 23 good
  shares), which is repaired immediately. Shares that a reachable node
  has lost or corrupted are always repaired as soon as an audit finds
  them.
- The random audit (`FLUD_REPAIR_SAMPLE` = 32 segments every
  `FLUD_REPAIR_INTERVAL_S` = 1 hour) is still the only way to notice a
  node that stays up but loses or corrupts shares, and is slow to cover a
  large backup. Re-storing a file also checks every segment it reuses
  (see dedup below).
- **After a disaster recovery** (GETM), monitoring and repair restart on
  their own. In the background, the node fetches every file record in the
  recovered manifest, and from them rebuilds its segment index and its
  local record copies (which periodic republishing needs).
  - Progress is kept on disk, so a restart resumes it. A record that can't
    be fetched is retried an hour later.
  - Segments that have already used up more than half of their loss
    tolerance are then repaired immediately. For the rest, the grace
    period starts over, as the recovered node can't know how long a holder
    has been down.

**Convergent dedup at segment granularity.**
- Segment boundaries are content-defined (FastCDC 2020 via `pyfastcdc`,
  averaging `FLUD_SEGMENT_SIZE`, between a quarter and twice that), so
  they follow the data rather than fixed offsets. Unchanged segments of a
  re-stored or modified file are found in the local segment index and skip
  upload, including the segments after an insertion or deletion, not just
  after an in-place change. `FLUD_CHUNKING=fixed` selects fixed-size
  segments; flud also falls back to them if the compiled chunker is
  unavailable. Every segment carries its own length, so records of either
  kind read the same way.
- A reused segment is checked before the new file relies on it. Encoding
  is deterministic, so the segment is re-encoded from the plaintext at
  hand, and every holder is challenged for SHA-256(fresh nonce + whole
  share) (`verify_block` with a nonce). Only a holder with every byte of
  the share can answer, at about 64 bytes on the wire per share. Shares
  that fail are replaced from the regenerated copies, without re-uploading
  the whole segment.
- Identical concurrent segments share one in-flight upload.

**Per-file sealed record.** The record holds the kind, size, SHA-256, file
metadata, segment keys and share locations.
- It is sealed with a vault key derived from the identity key.
- It is published under an opaque key, `sK = H(vault ‖ path ‖ content
  hash)`.

**Retrieve.**
- The record comes from the local cache, falling back to the DHT.
- Per segment, k+2 shares are requested in parallel (hedged); stragglers
  are cancelled once k verified shares arrive.
- Decoding happens in memory. The GCM tag authenticates the segment, and
  a whole-file SHA-256 is checked at the end.
- Each segment is written straight to its offset in a temp file, which is
  then renamed into place.
- Up to 4 segments are in flight at once; directory restores run up to 16
  files at once. Decrypted packs are cached in an LRU, so many small files
  from the same pack cost one fetch.

### Phase 4: metadata and DHT (`Membership.py`, `Publisher.py`, `FileStore.publish_manifest`)

**Batched, off-critical-path publishing.**
- `store_file` no longer runs a DHT store (a lookup plus k PUTs) per file.
- Records are queued and published in batches, Provide-Sweep style: one
  `store_value_many` RPC per target node per batch, a write quorum per
  key, and retries.
- **PUTM is the commit point.** It flushes pending records, then publishes
  the manifest. Node shutdown also flushes, and republish runs once shortly
  after startup.

**Membership and one-hop routing.**
- The address book is persisted (`peers.db`), so a restarted node is
  routable immediately; previously known nodes were never saved.
- Gossip anti-entropy runs every 15 s: a digest first, the member list only
  if the digests differ. At hundreds to thousands of nodes every node knows
  every live node.
- Lookups are then seeded with the k closest *known* nodes and query them
  all at once: about 1 RTT instead of about log N sequential rounds.
- k_store writes straight to the k closest known nodes.
- Iterative Kademlia remains the fallback whenever the view is small
  (`FLUD_ONEHOP_MIN_VIEW`, default 2k). Correctness never depends on gossip
  having converged, and there is no central component.
- Gossip-learned entries never override an address learned by direct,
  authenticated contact. Every entry's ID is checked against its key, and
  a node's own routing entry is sent without a host so the requester fills
  in the address it actually reached.

**Manifest.**
- Tree nodes are published **sealed**, under opaque keys; they used to be
  plaintext, keyed by their content hash, which exposed directory names.
- PUTM publishes only the values (records and tree nodes) that are new,
  or whose last confirmation at the metadata write quorum is older than
  `FLUD_PUBLISH_FRESH_S` (default: the republish interval, 6 hours). A
  local ledger keeps those confirmations. The root advances only once
  every value the snapshot references is confirmed; a record that can't
  be loaded blocks the commit, and is dropped from the ledger so the next
  PUTM publishes it again. The background republish still publishes the
  whole committed snapshot every interval: it skips (and logs) records it
  can't load, and always republishes the committed root.
- Recovery fetches the tree level by level, with all nodes of a level
  fetched in parallel.

**Signed, sequence-numbered root pointer.**
- Storage nodes accept a pointer under node ID X only if it is signed by
  X's key and has a higher sequence number. Unsigned overwrites, forgeries
  and rollbacks are all refused.
- GETM takes the highest valid sequence number among the replicas.
- The last published pointer is also saved in `metadir/root.pointer`, so a
  node keeps republishing it after a restart.

**Audit and repair** (`FileStore.repair_once`, every hour by default).
- Each cycle samples segments this node stored and checks every share.
  The owner keeps no share bytes, so whenever it has them (downloaded by
  an audit, or regenerated by repair) it precomputes `FLUD_AUDIT_TOKENS`
  = 8 single-use challenges: a secret random nonce and SHA-256(nonce +
  whole share). An audit spends one (`verify_block` with the nonce, about
  64 bytes on the wire); once a share's tokens are used up, the next audit
  downloads it, checks it against its content address and makes new
  ones. Either way an audit proves the holder has every byte of the share
  at that moment, and audit bandwidth is about 1/9 of downloading every
  time.
- Lost shares are regenerated from any k good shares, which needs no keys:
  decode the ciphertext, re-encode the missing share numbers. They are then
  placed on other nodes.
- Retrieve merges repaired locations from the local index, and republish
  re-seals records with the current locations, so repairs also reach the
  disaster-recovery path.

### Phase 5: cleanup

- `FludFileOperations.py` went from 1591 to 152 lines; it is now dispatch
  plus manifest-driven directory restore.
- aiohttp is no longer a dependency.
- `flud-metadataViewer` reads v3 records.
- The CRED credential email now includes the identity key, which a backup
  needs to be recoverable.

### Hardening follow-ups

These came after the phases above.

- **Pinned connections.** Outside test mode a connection must be pinned to
  a known key. Lookups, stores and root-pointer fetches pass each contact's
  advertised key, bootstrap needs `FLUD_GATEWAY_KEY` (or a known gateway),
  and an open connection, pinned when it was dialed, is reused as is.
- **Storage nodes never fsync on the event loop.** Block commits and DHT
  value batches run in worker threads. A block is durable on disk before
  its owner is recorded and the put acknowledged. The store lock covers
  only the quota check, which reserves the space, and the index update,
  so commits of different blocks fsync concurrently. A DHT batch fsyncs
  each value, then the directory once, re-checking signed-root admission
  against the current value under a lock.

## Results

24 storage nodes, each its own process, plus one client. Same seed and
workloads before and after. These tables were measured with the earlier
10-of-16 code; the 15-of-30 numbers are under "Durability at 15-of-30"
below. Raw JSON:
`dht-benchmark-runs/{baseline-p0,final}/`. Compare with
`poetry run python3 flud/test/bench_compare.py BEFORE AFTER`.

### Loopback (CPU and protocol overhead)

| Workload | Phase | Before | After | Speedup | Requests/file (before → after) |
|---|---|---|---|---|---|
| tiny (1 KB) ×4 | store | 10.24 s | 22 ms | 460× | 90 → 6.2 |
| tiny | dedup re-store | 15.04 s | 13 ms | 1155× | 748 → 6.2 |
| tiny | retrieve | 6.41 s | 6 ms | 1029× | 326 → 0 † |
| small (64 KB) ×4 | store | 10.27 s | 0.24 s | 42× | 88 → 25 |
| small | retrieve | 6.68 s | 31 ms | 216× | 352 → 12 |
| normal (1 MB) ×4 | store | 11.05 s | 0.27 s | 41× | 89 → 28 |
| normal | retrieve | 9.71 s | 29 ms | 335× | 332 → 12 |
| normal10 (10 MB) ×2 | store | 3.88 s | 0.11 s | 36× | 122 → 60 |
| normal10 | dedup re-store | 10.58 s | 20 ms | 528× | 772 → 12 |
| large (64 MB) | store | 9.30 s (6.9 MB/s) | 0.21 s (308 MB/s) | 45× | 118 → 268 ‡ |
| large | dedup re-store | 12.89 s | 40 ms | 320× | 740 → 13 |
| large | retrieve | 7.37 s (8.7 MB/s) | 0.35 s (184 MB/s) | 21× | 347 → 192 |
| bulk-small (100 × 4 KB) | store | 57.06 s | 0.57 s | 101× | 48 → 1.0 |
| bulk-small | dedup re-store | 568.09 s | 0.76 s | 750× | 977 → 1.4 |
| bulk-small | retrieve | 301.52 s | 0.35 s | 852× | 475 → 0 † |
| bulk-1mb (20 × 1 MB) | store | 15.49 s | 0.17 s | 92× | 61 → 6.5 |
| bulk-1mb | retrieve | 48.17 s | 94 ms | 512× | 458 → 3.0 |
| bulk-mixed (60 files, 39 MB) | store | 41.82 s | 0.51 s | 82× | 52 → 7.3 |
| bulk-mixed | dedup re-store | 331.63 s | 0.49 s | 676× | 986 → 2.8 |
| bulk-mixed | retrieve | 153.12 s | 0.26 s | 581× | 582 → 4.2 |
| 4 of 24 nodes killed | retrieve sample | 58.99 s | 1.95 s | 30× | 1205 → 22 |

† Files ≤ 4 KiB are inline in their record, and a same-machine restore
reads the record from the local cache, so no network is involved. The
fully cold path is measured by the disaster-recovery phase below.

‡ More, smaller requests: 16 segments × 16 shares on persistent
multiplexed connections, against 40 shares each sent twice on fresh
connections. Wire bytes for the store fell from 4.05× to 1.61× the file
size. Retrieve wire bytes are 1.2× because of hedging
(`FLUD_RETRIEVE_HEDGE`, default k+2).

Client CPU fell 20–500× across the board (for example, 64 MB store 7.9 s →
0.34 s; bulk-small re-store 330 s → 0.7 s).

### WAN emulation (20–150 ms RTT per node, 15 ms jitter, 100 Mbit/s links)

| Workload | Phase | Before | After | Speedup | Before ok | Requests/file (before → after) |
|---|---|---|---|---|---|---|
| tiny | store | 25.07 s | 23 ms | 1071× | 4/4 | 106 → 6.2 |
| tiny | dedup re-store | 20.17 s | 12 ms | 1649× | 4/4 | 984 → 6.0 |
| tiny | retrieve | 15.97 s | 7 ms | 2272× | 4/4 | 484 → 0.0 |
| small | store | 24.52 s | 0.89 s | 28× | 4/4 | 105 → 28.0 |
| small | dedup re-store | 20.10 s | 0.25 s | 81× | 4/4 | 989 → 8.5 |
| small | retrieve | 16.56 s | 0.51 s | 32× | 4/4 | 486 → 12.0 |
| normal | store | 23.47 s | 0.95 s | 25× | 4/4 | 105 → 28.0 |
| normal | dedup re-store | 22.18 s | 0.26 s | 87× | 4/4 | 988 → 10.5 |
| normal | retrieve | 15.99 s | 0.55 s | 29× | 4/4 | 482 → 12.0 |
| normal10 | store | 10.91 s | 0.50 s | 22× | 2/2 | 134 → 60.5 |
| normal10 | dedup re-store | 14.72 s | 20 ms | 736× | 2/2 | 982 → 7.5 |
| normal10 | retrieve | 8.63 s | 0.42 s | 21× | 2/2 | 480 → 36.0 |
| large | store | 12.06 s | 0.84 s | 14× | 1/1 | 132 → 268.0 |
| large | dedup re-store | 12.09 s | 39 ms | 311× | 1/1 | 991 → 12.0 |
| large | retrieve | 8.60 s | 0.96 s | 9× | 1/1 | 484 → 193.0 |
| bulk-small | store | 86.09 s | 0.46 s | 185× | 100/100 | 61 → 0.8 |
| bulk-small | dedup re-store | 496.04 s | 0.60 s | 830× | 100/100 | 1002 → 0.8 |
| bulk-small | retrieve | 231.51 s | 0.32 s | 719× | 100/100 | 503 → 0.0 |
| bulk-1mb | store | 908.68 s | 0.61 s | 1490× | 14/20 | 66 → 7.8 |
| bulk-1mb | dedup re-store | 83.84 s | 0.26 s | 319× | 14/20 | 702 → 2.9 |
| bulk-1mb | retrieve | 34.17 s | 0.59 s | 58× | 14/20 | 350 → 3.0 |
| bulk-mixed | store | 62.34 s | 1.53 s | 41× | 60/60 | 69 → 9.9 |
| bulk-mixed | dedup re-store | 316.68 s | 1.31 s | 241× | 60/60 | 1003 → 3.8 |
| bulk-mixed | retrieve | 144.13 s | 0.82 s | 175× | 60/60 | 500 → 4.0 |
| degraded | retrieve-degraded | 115.30 s | 5.77 s | 20× | 15/15 | 994 → 30.3 |

Disaster recovery (new code only; a fresh node holding only the identity key):

- publish-manifest: 0.40 s, 1/1 ok, 37 requests
- recover-manifest: 1.05 s, 1/1 ok, 161 requests
- restore-after-loss: 1.14 s, 21/21 ok, 679 requests

The old code's `bulk-1mb` store had 6 of 20 files hang until the 900 s
operation timeout under WAN latency, which is why that row's "before"
wall time is so large. The new code completed every operation in every
phase.

The DHT primitives at WAN latency were also re-measured, with the same
configuration as the existing `dht-benchmark-runs/dht-benchmark-wan-baseline.json`
(25 nodes, 4 clients, concurrency 25, 20–150 ms per node plus 15 ms jitter);
output is in `dht-benchmark-runs/final/dht-benchmark-wan.json`:

| Operation (cold) | Before p50 / p95 | After p50 / p95 |
|---|---|---|
| k_find_node | 7.92 s / 9.65 s | 0.16 s / 0.20 s |
| k_find_value | 0.40 s / 0.73 s | 0.004 s / 0.23 s |
| k_store | 8.78 s / 11.18 s | 0.43 s / 0.61 s |

Modifying 1% of a 64 MB file and re-storing it (loopback): 8.29 s before,
0.05 s after. 15 of its 16 segments were found unchanged, so only one
segment's shares were uploaded.

### Durability at 15-of-30 (WAN emulation, 34 storage nodes)

Same WAN settings as above, but with 34 storage nodes so that every
segment gets the full 30 distinct holders. The run includes a 256 MB file
and the 256 MB modify workload, both of which use by-reference segment
lists. Raw JSON and log: `dht-benchmark-runs/k15n30/fileop-wan-kill15.*`.

- Every phase completed with 0 failures.
- Disaster recovery: the client machine was dropped and rebuilt from
  `identity.key` alone. GETM took 0.55 s, and 31 of 31 files were
  restored at 110 MB/s.
- Then 15 of the 34 storage nodes were killed with SIGKILL. With the
  original client also gone, that is 16 lost nodes, and every segment
  lost at least 11 of its 30 holders. 116 of 116 sampled files were
  retrieved and verified (32 s, mostly connection attempts to dead
  nodes).
- Compared with the 10-of-16 run:
  - Wire bytes on store rose from 1.61× to 2.0× the file size, and
    storage used from 1.53× to 1.95×. This is the price of the wider
    code.
  - Store requests per 1 MB file rose from 28 to 46.
  - Throughput held: 256 MB store at 83 MB/s and retrieve at 74 MB/s,
    against 76 and 66 MB/s for 64 MB at 10-of-16. Small-file latency
    was within noise.

### After the hardening follow-ups

Loopback, an 8-node test cluster (`_start_cluster` from `conftest.py`, so
segments are 4-of-7), measured on both sides of each change:

| Measurement | Before | After |
|---|---|---|
| Re-store an unchanged 16 MiB file: bytes received (reuse check) | 28 MiB (every share downloaded) | about 2 KiB (nonce challenges) |
| PUTM of 301 files, first | 0.76 s | 0.20 s |
| PUTM again, nothing changed | 0.91 s | 0.13 s |
| Insert 1 KiB at 10 MiB into a 64 MiB file, re-store | 15 of 17 segments re-uploaded, 98 MiB sent (fixed) | 2 of 13 re-uploaded, 23 MiB sent (FastCDC) |
| Audit of 32 segments (224 shares), received | 234 MiB (downloads) | 81 MiB on the next pass (154 by token; the 70 downloads were segments not audited before), about 0 once every share has tokens |

## Trade-offs and limits

- **Convergent encryption scope.** Segments dedup within everyone sharing a
  convergence secret, which is derived from the group's private ID.
  Members of a group can mount confirmation-of-file attacks on one
  another's segments; outsiders can't. This is the standard convergent-
  encryption trade-off, made per group. The old design had the same
  property, with a global scope.
- **Publishing.** File records are published asynchronously. A file is
  stored durably on the network when `store_file` returns, but it becomes
  *recoverable after total local loss* at the next PUTM, the next
  republish, or node shutdown (each of which flushes). PUTM is the commit
  point, as it already was for the manifest.
- **Packs.** Small files wait up to 50 ms (`FLUD_PACK_LINGER_MS`) to share a
  pack. Deleting files doesn't yet reclaim pack space (there is no repack
  or GC), because flud has no delete path yet either.
- **Hedged retrieval** spends about 20% extra bandwidth (k+2 of k shares)
  to cut tail latency. Set `FLUD_RETRIEVE_HEDGE=0` for exactly k.
- **One-hop routing** assumes membership stays in the thousands (about
  100–300 KB per gossip exchange). Beyond that, raise
  `FLUD_ONEHOP_MIN_VIEW`, or set `FLUD_ONEHOP=0` and let lookups be
  iterative. While a view is incomplete, values are written to the k
  closest *known* nodes, and the republish loop corrects drift.
- **Possession checks** use fresh nonces, so a node can't pass an audit by
  keeping only the hashes of the shares it was given. Audit tokens live in
  the owner's local `segments.db`; after a disaster recovery there are
  none, so the first audit of each share downloads it again.
- **Content-defined chunking** depends on `pyfastcdc` producing the same
  cut points across versions (it is pinned below 0.4). Changing the
  chunker, its parameters or `FLUD_SEGMENT_SIZE` costs dedup against data
  stored before, never correctness.
- **Not addressed here:** NAT traversal. The local client still
  authenticates with the node's RSA key.

## Reproducing

```sh
make test && make test-stress
make benchmark-fileops        # WAN emulation, 24 nodes, includes disaster recovery
poetry run python3 flud/test/fileop_benchmark.py --workloads single,large,bulk \
    --kill-nodes 4 --disaster-sample 3 --output after.json      # loopback
poetry run python3 flud/test/bench_compare.py before.json after.json
```
