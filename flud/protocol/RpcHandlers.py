"""
RpcHandlers.py -- the methods a flud node serves over the RPC transport
(flud/protocol/rpc.py).  These carry the same semantics as the old HTTP
endpoints (/ID, /nodes, /meta, /file, /hash) but take the requester's
identity from the authenticated connection instead of trusting request
parameters.

Node tuples travel as [host, port, id_hex, pubkey_hex] (see node_to_wire).
"""

import asyncio
import logging
import random

from flud.fencode import fencode, fdecode
from flud.protocol import rpc
from flud.protocol.BlockStore import BadKey, BlockStore, NotCAS, QuotaExceeded, ValueStore
from flud.protocol.rpc import FileBody

logger = logging.getLogger("flud.server.rpc")

DHT_METHODS = ("find_node", "find_value", "store_value", "store_value_many")


def node_to_wire(node):
    host, port, nid, pub = node[0], node[1], node[2], node[3]
    if isinstance(nid, int):
        nid = "%064x" % nid
    return [host, int(port), nid, pub]


def node_from_wire(w):
    nid = w[2]
    if isinstance(nid, str):
        nid = int(nid, 16)
    return (w[0], int(w[1]), nid, w[3])


def _key_int(value):
    key = value if type(value) is int else int(value, 16)
    if not 0 <= key < 2**256:
        raise rpc.RpcBadRequest("invalid DHT key")
    return key


class NodeRpcHandlers:
    def __init__(self, node):
        self.node = node
        self.config = node.config
        self.blocks = BlockStore(self.config.storedir)
        self.values = ValueStore(self.config.kstoredir)

    def handlers(self):
        return {
            "ping": self.ping,
            "find_node": self.find_node,
            "find_value": self.find_value,
            "store_value": self.store_value,
            "store_value_many": self.store_value_many,
            "put_block": self.put_block,
            "get_block": self.get_block,
            "verify_block": self.verify_block,
            "delete_block": self.delete_block,
            "members": self.members,
        }

    # -- peer bookkeeping ------------------------------------------------------
    def note_peer(self, conn):
        """Records an authenticated peer in the routing table (Kademlia
        updates its view of every node it hears from)."""
        from flud.protocol.FludCommUtil import updateNode
        if not conn.advertised_port:
            return
        try:
            updateNode(self.node.client, self.config, conn.peer_addr[0],
                    conn.advertised_port, conn.peer_key)
        except Exception:
            logger.exception("updateNode for inbound peer failed")

    # -- control ---------------------------------------------------------------
    async def ping(self, conn, args, body):
        return {"id": self.config.nodeID}

    async def members(self, conn, args, body):
        from flud.protocol.Membership import handle_members
        self.note_peer(conn)
        return handle_members(self.node, args)

    # -- DHT -------------------------------------------------------------------
    def _to_wire(self, nodes):
        # our own routing entry carries our local hostname, which is
        # meaningless (often unresolvable) to others: send it with an empty
        # host, and the requester substitutes the address it reached us at
        me = int(self.config.nodeID, 16)
        out = []
        for n in nodes:
            w = node_to_wire(n)
            if int(n[2]) == me:
                w[0] = ""
            out.append(w)
        return out

    def _closest(self, key):
        return self._to_wire(self.config.routing.findNode(key))

    async def find_node(self, conn, args, body):
        self.note_peer(conn)
        key = _key_int(args["key"])
        kclosest = self.config.routing.findNode(key)
        # (as before) add one random farther node, to help lookups that
        # start from a sparse view escape local minima
        known = self.config.routing.knownExternalNodes()
        notclose = [n for n in known if n not in kclosest]
        if notclose and len(kclosest) > 1:
            kclosest = list(kclosest) + [random.choice(notclose)]
        return {"id": self.config.nodeID, "k": self._to_wire(kclosest)}

    async def find_value(self, conn, args, body):
        self.note_peer(conn)
        key = _key_int(args["key"])
        data = self.values.get(key)
        if data is None:
            return {"id": self.config.nodeID, "k": self._closest(key)}
        if not data:
            return {"id": self.config.nodeID, "value": ""}
        d = fdecode(data)
        requester = conn.peer_key.id()
        if isinstance(d, dict) and requester in d:
            d = {"b": d["b"], requester: d[requester]}
        return {"id": self.config.nodeID, "value": fencode(d)}

    def _admit(self, key, val, owner):
        """Stores one DHT value after the admission check (signed root
        pointers can only be replaced by newer ones signed by the same
        key).  Returns None on success, else the reason it was refused."""
        from flud.protocol.Publisher import check_value_update
        if not isinstance(val, str) or len(val) > 256 * 1024:
            return "DHT key or value exceeds size limit"
        try:
            decoded = fdecode(val)
        except Exception as exc:
            return "bad value: %s" % exc
        reason = check_value_update(key, decoded, self.values.get(key))
        if reason:
            return reason
        try:
            self.values.put(key, fencode(decoded), owner)
        except QuotaExceeded as exc:
            return str(exc)
        return None

    async def store_value(self, conn, args, body):
        self.note_peer(conn)
        reason = self._admit(_key_int(args["key"]), args["val"], conn.peer_key.id())
        if reason:
            raise rpc.RpcConflict(reason)
        self.values.sync()
        return {}

    async def store_value_many(self, conn, args, body):
        """Batched DHT writes (see protocol/Publisher.py)."""
        self.note_peer(conn)
        items = args.get("items") or []
        if not isinstance(items, list) or len(items) > 256:
            raise rpc.RpcBadRequest("invalid batch size")
        ok = []
        for item in items:
            try:
                ok.append(self._admit(_key_int(item[0]), item[1], conn.peer_key.id()) is None)
            except Exception:
                ok.append(False)
        if any(ok):
            self.values.sync()
        return {"ok": ok}

    # -- blocks ----------------------------------------------------------------
    async def put_block(self, conn, args, body):
        key = args.get("key")
        if body is None:
            raise rpc.RpcBadRequest("put_block requires a body")
        try:
            created = await self.blocks.put_stream(
                    key, body, conn.peer_key.id(), args.get("metakey"),
                    args.get("meta"))
        except (BadKey, NotCAS) as exc:
            raise rpc.RpcConflict(str(exc))
        except QuotaExceeded as exc:
            raise rpc.RpcBadRequest(str(exc))
        return {"created": created}

    async def get_block(self, conn, args, body):
        key = args.get("key")
        try:
            if not self.blocks.exists(key):
                raise rpc.RpcNotFound("not found: %s" % key)
            size = self.blocks.size(key)
        except BadKey as exc:
            raise rpc.RpcBadRequest(str(exc))
        metakey = args.get("metakey")
        metas = self.blocks.metas(key, conn.peer_key.id(), metakey)
        return {"size": size, "metas": metas}, FileBody(self.blocks.path(key))

    async def verify_block(self, conn, args, body):
        key = args.get("key")
        try:
            if not self.blocks.exists(key):
                raise rpc.RpcNotFound("not storing %s" % key)
            digest = await asyncio.to_thread(self.blocks.hash_range, key,
                    int(args.get("offset", 0)),
                    int(args.get("length", 0)))
        except BadKey as exc:
            if not self.blocks.valid_key(key):
                raise rpc.RpcNotFound("unknown block")
            raise rpc.RpcBadRequest(str(exc))
        if args.get("meta") is not None and args.get("metakey") is not None:
            try:
                self.blocks.add_owner(key, conn.peer_key.id(), args["metakey"],
                        args["meta"])
            except QuotaExceeded as exc:
                raise rpc.RpcBadRequest(str(exc))
        return {"hash": digest}

    async def delete_block(self, conn, args, body):
        key = args.get("key")
        try:
            if not self.blocks.exists(key):
                raise rpc.RpcNotFound("not found: %s" % key)
            removed = self.blocks.delete(key, conn.peer_key.id(), args.get("metakey"))
        except BadKey as exc:
            raise rpc.RpcBadRequest(str(exc))
        return {"removed": removed}
