#!/usr/bin/env python3

"""
FludNode.py (c) 2003-2006 Alen Peacock.  This program is distributed under the
terms of the GNU General Public License (the GPL), verison 3.

FludNode is the process that runs to talk with other nodes in the flud backup network.
"""

import asyncio
import signal
import threading
import time
import os
import random
import logging

from flud.FludConfig import FludConfig
from flud.protocol.AsyncLocal import AsyncLocalServer
from flud.protocol.FludClient import FludClient
from flud.protocol.NetSim import NetSim
from flud.protocol.Publisher import load_root_pointer
from flud.protocol.rpc import PeerPool, RpcServer
from flud.protocol.RpcHandlers import DHT_METHODS, NodeRpcHandlers
from flud.protocol.ClientDHTPrimitives import _TTLCache, _default_cache_ttl_seconds
from flud.async_runtime import AsyncRuntime
from flud.protocol.FileOpMetrics import TransportCounters

PINGTIME=60
SYNCTIME=900
REPUBLISH_TIME=int(os.environ.get("FLUD_DHT_REPUBLISH_INTERVAL_S", 6 * 3600))
REPUBLISH_INITIAL_DELAY=int(os.environ.get("FLUD_DHT_REPUBLISH_INITIAL_S", 120))
# share audit/repair: every REPAIR_TIME (jittered), challenge the holders
# of REPAIR_SAMPLE random segments this node stored and regenerate lost shares
REPAIR_TIME=int(os.environ.get("FLUD_REPAIR_INTERVAL_S", 3600))
REPAIR_SAMPLE=int(os.environ.get("FLUD_REPAIR_SAMPLE", 32))

class FludNode(object):
    """
    A node in the flud network.  A node is both a client and a server.  It
    listens on a network accessible port for both DHT and Storage layer
    requests, and it listens on a local port for client interface commands.
    """
    
    def __init__(self, port=None):
        self._initLogger()
        self.config = FludConfig()
        self.logger.removeHandler(self.screenhandler)
        self.config.load(serverport=port)
        self.config.manifest_cas = load_root_pointer(self.config.metadir,
                int(self.config.nodeID, 16))
        self.client = FludClient(self)
        self.async_runtime = AsyncRuntime()
        self.async_runtime.start()
        # node-wide transport counters (requests, connects, bytes); see
        # FileOpMetrics.TransportCounters
        self.counters = TransportCounters()
        # network emulation settings are resolved now, under this node's env
        self.netsim = NetSim()
        self.peers = PeerPool(self.config.identity, self.config.groupIDr,
                self.config.port, counters=self.counters, netsim=self.netsim,
                known_key=self._known_peer_key,
                require_pin=os.environ.get("FLUD_TEST_MODE") != "1")
        self.rpc_server = None
        self.local_server = None
        self._stopped = threading.Event()
        self.DHTtstamp = time.time()+10
        self._use_async_server = True
        self._async_tasks = []
        self._background_dht_tasks = set()
        self._republish_wake = asyncio.Event()
        self._holder_wake = asyncio.Event()
        self.dht_cache = _TTLCache(_default_cache_ttl_seconds())

    def _known_peer_key(self, host, port):
        """The key a peer at host:port is known by (routing table or address
        book), used to pin connections that weren't given a key.  Only
        consulted when dialing a new connection."""
        port = int(port)
        for entry in self.config.routing.knownNodes():
            if entry[0] == host and int(entry[1]) == port:
                return entry[3]
        book = getattr(self, "address_book", None)
        if book is not None:
            for entry in list(book.entries.values()):
                if entry[0] == host and entry[1] == port:
                    return entry[2]
        return None

    def _initLogger(self):
        logger = logging.getLogger('flud')
        self.screenhandler = logging.StreamHandler()
        self.screenhandler.setLevel(logging.INFO)
        logger.addHandler(self.screenhandler)
        self.logger = logger

    async def _async_sync_loop(self):
        while True:
            await asyncio.sleep(SYNCTIME)
            self.config.save()

    async def _async_republish_loop(self):
        # once soon after start (catching anything a previous run didn't get
        # to publish), then periodically
        delay = min(REPUBLISH_TIME, REPUBLISH_INITIAL_DELAY)
        while True:
            try:
                await asyncio.wait_for(self._republish_wake.wait(), delay)
            except asyncio.TimeoutError:
                pass
            self._republish_wake.clear()
            delay = REPUBLISH_TIME
            try:
                await self._republish_owned_values()
            except Exception:
                self.logger.exception("DHT republish cycle failed")

    def republish_soon(self):
        """Runs the next republish cycle now (call on the node's runtime)."""
        self._republish_wake.set()

    def check_holders_soon(self):
        """Runs the next holder check now (call on the node's runtime)."""
        self._holder_wake.set()

    async def _republish_owned_values(self):
        """Periodically re-publishes the DHT values this node owns, so
        replicas don't silently expire or drift under churn: its signed
        manifest root pointer, every manifest tree node reachable from the
        current root (sealed, under opaque keys), and the file record for
        every file leaf.  Everything but the root pointer goes through the
        batched publisher (one store_value_many per target node rather
        than a lookup + k PUTs per value)."""
        from flud import FileStore
        from flud.protocol.Publisher import publisher

        st = FileStore.state(self)
        async with st.publication_lock:
            pointer = getattr(self.config, "manifest_cas", None)
            if pointer is None:
                root_hash = await self.config.snapshotManifestRoot()
            else:
                root_hash = st.unseal(pointer["root"])["root"]
            if root_hash is None:
                return
            # everything is republished, even what PUTM would consider
            # fresh; records that can't be loaded are skipped (and logged)
            # so they can't hold the rest of the snapshot hostage
            _, keys, problems = await FileStore.enqueue_snapshot(self, st, root_hash)
            failed = await publisher(self).flush(keys)
            if failed:
                self.logger.warning("republish: %d values failed", len(failed))
            if problems:
                self.logger.error("republish: %d file records of the committed "
                        "manifest could not be loaded; those files may not be "
                        "recoverable", len(problems))
            # the committed root stays published regardless: letting it
            # lapse would make the whole backup unrecoverable, not just
            # the part whose values failed
            if pointer is not None:
                await FileStore.publish_root_pointer(self, pointer)

    async def _async_repair_loop(self):
        from flud import FileStore
        while True:
            await asyncio.sleep(REPAIR_TIME * (0.5 + random.random()))
            try:
                stats = await FileStore.repair_once(self, REPAIR_SAMPLE)
                if stats["lost"]:
                    self.logger.info("repair: %s", stats)
            except Exception:
                self.logger.exception("repair cycle failed")

    def _schedule_async_tasks(self):
        from flud.HolderMonitor import holder_loop
        from flud.protocol.Membership import gossip_loop
        self._async_tasks.append(self.async_runtime.submit(gossip_loop(self)))
        self._async_tasks.append(self.async_runtime.submit(self._async_repair_loop()))
        self._async_tasks.append(self.async_runtime.submit(holder_loop(self)))
        self._async_tasks.append(self.async_runtime.submit(self._async_sync_loop()))
        self._async_tasks.append(self.async_runtime.submit(self._async_republish_loop()))

    def start(self, twistd=False):
        """Starts the asyncio server in this thread."""
        self.logger.log(logging.INFO,
                "flud node starting on %d" % self.config.port)
        self.run()
        if not twistd:
            self.join()

    def run(self):
        """Starts the node's servers (node-to-node RPC and local client) on
        the node's async runtime; returns once they are listening."""
        try:
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        except ValueError:
            pass  # not the main thread
        self._stopped.clear()
        self.async_runtime.submit(self._start_servers()).result(timeout=30)
        self._schedule_async_tasks()

    async def _start_servers(self):
        self.rpc_handlers = NodeRpcHandlers(self)
        self.rpc_server = RpcServer(
                self.config.identity, self.config.groupIDr,
                os.path.join(self.config.fludhome, "tls"),
                self.rpc_handlers.handlers(), dht_methods=DHT_METHODS,
                on_connect=self.rpc_handlers.note_peer, netsim=self.netsim)
        await self.rpc_server.start("0.0.0.0", self.config.port)
        self.logger.info("rpc server listening on %d", self.config.port)
        # persisted membership: previously-known peers are routable
        # immediately after a restart
        from flud.protocol.FludCommUtil import updateNode
        from flud.protocol.Membership import AddressBook
        from flud.identity import PeerKey
        self.address_book = AddressBook(os.path.join(self.config.fludhome, "peers.db"))
        for nid, (host, port, pub, _seen, failures) in list(self.address_book.entries.items()):
            if nid == self.config.nodeID:
                continue
            try:
                updateNode(self.client, self.config, host, port,
                        PeerKey.from_wire(pub), nid,
                        authoritative=self.address_book.verified(nid))
            except Exception:
                self.logger.info("dropping bad address book entry %s", nid[:12])
        # a node is one of its own storage candidates (a standalone node
        # stores locally); previously this happened implicitly the first
        # time the node sent itself a DHT request over HTTP
        updateNode(self.client, self.config, "127.0.0.1", self.config.port,
                self.config.identity.peer_key)
        self.local_server = AsyncLocalServer(self)
        await self.local_server.start()

    async def _stop_servers(self):
        pub = getattr(self, "publisher", None)
        if pub is not None and pub.pending_count():
            # don't leave freshly stored files' records unpublished
            try:
                await asyncio.wait_for(pub.flush(), 10)
            except Exception as exc:
                self.logger.warning("unpublished records at shutdown: %s", exc)
        if self.local_server is not None:
            try:
                await self.local_server.stop()
            except Exception:
                pass
        if self.rpc_server is not None:
            await self.rpc_server.stop()
        await self.peers.close()
        if getattr(self, "rpc_handlers", None) is not None:
            self.rpc_handlers.blocks.close()
        if getattr(self, "address_book", None) is not None:
            try:
                self.address_book.close()
            except Exception:
                pass

    def stop(self):
        self.logger.log(logging.INFO, "shutting down FludNode")
        try:
            self.async_runtime.submit(self._stop_servers()).result(timeout=10)
        except Exception as exc:
            self.logger.warning("error stopping servers: %s", exc)
        for task in self._async_tasks:
            task.cancel()
        self._async_tasks = []
        for task in list(self._background_dht_tasks):
            # Background DHT tasks may belong to a loop running on a
            # different thread (async_runtime, the server's loop,
            # or a caller's own asyncio.run()); cancel via that loop rather
            # than calling task.cancel() directly from this thread.
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # loop already closed
        self._background_dht_tasks.clear()
        self.async_runtime.stop()
        self._stopped.set()

    def join(self):
        self._stopped.wait()

    def sighandler(self, sig, frame):
        self.logger.log(logging.INFO, "handling signal %s" % sig)
    
    def connectViaGateway(self, host, port):
        self._async_tasks.append(
            self.async_runtime.submit(self._async_connectViaGateway(host, port))
        )

    async def _async_connectViaGateway(self, host, port):
        max_attempts = int(os.environ.get("FLUDGWRETRIES", "20"))
        initial_delay = float(os.environ.get("FLUDGWRETRY_DELAY", "0.5"))
        max_delay = float(os.environ.get("FLUDGWRETRY_MAX_DELAY", "10.0"))
        request_timeout = float(os.environ.get("FLUDGWCONNECT_TIMEOUT", "5.0"))
        delay = initial_delay

        from flud.protocol.FludCommUtil import getCanonicalIP, updateNode

        host = getCanonicalIP(host)
        gateway_key = os.environ.get("FLUD_GATEWAY_KEY")
        if gateway_key is None and os.environ.get("FLUD_TEST_MODE") != "1":
            gateway_key = self._known_peer_key(host, port)
            if gateway_key is None:
                raise ValueError("set FLUD_GATEWAY_KEY to the gateway's trusted public key")

        for attempt in range(1, max_attempts + 1):
            try:
                if gateway_key is not None:
                    conn = await self.peers.get(host, port, expected_key=gateway_key)
                    updateNode(self.client, self.config, host, port, conn.peer_key)
                if request_timeout > 0:
                    knodes = await asyncio.wait_for(
                        self.client.send_k_find_node(
                            host, port, self.config.routing.node[2]),
                        timeout=request_timeout)
                else:
                    knodes = await self.client.send_k_find_node(
                        host, port, self.config.routing.node[2])
                await self._async_refresh_buckets(knodes)
                print("flud node connected and listening on port %d"
                        % self.config.port)
                return
            except Exception as error:
                self.logger.warning(
                    "gateway connect attempt %d/%d to %s:%s failed: %s",
                    attempt, max_attempts, host, port, str(error)
                )
                if attempt >= max_attempts:
                    self.logger.error(
                        "giving up gateway connection to %s:%s after %d attempts",
                        host, port, max_attempts
                    )
                    raise
                await asyncio.sleep(min(delay, max_delay))
                delay = min(max_delay, delay * 2)

    async def _async_refresh_buckets(self, knodes):
        dlist = []
        for bucket in self.config.routing.kBuckets:
            if bucket.begin <= self.config.routing.node[2] < bucket.end:
                continue
            begin = int(bucket.begin)
            end = int(bucket.end)
            if end <= begin:
                continue
            refreshID = random.randrange(begin, end)
            dlist.append(
                self.client.k_find_node(refreshID)
            )
        if dlist:
            results = await asyncio.gather(*dlist, return_exceptions=True)
            self.logger.info("bucket refreshes finished: %s" % results)

def getPath():
    # this is a hack to be able to get the location of FludNode.tac
    return os.path.dirname(os.path.abspath(__file__))
