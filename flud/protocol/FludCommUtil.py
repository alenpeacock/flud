"""
FludCommUtil.py (c) 2003-2006 Alen Peacock.  This program is distributed under
the terms of the GNU General Public License (the GPL), version 3.

Communications routines used by both client and server code.
"""
import logging, socket
import inspect

from flud.FludExceptions import FludException
import functools

from flud.identity import PeerKey


"""
Some constants used by the Flud Protocol classes
"""
PROTOCOL_VERSION = '0.2'
# XXX: when things timeout, bad news.  Unintuitive exceptions spewed.  Make this
#      small and fix all issues.
primitive_to = 3800 # default timeout for primitives
kprimitive_to = primitive_to/2  # default timeout for kademlia primitives
#kprimitive_to = 10 # default timeout for kademlia primitives
transfer_to = 3600 # 10-hr limit on file transfers
MAXTIMEOUTS = 5  # number of times to retry after connection timeout failure
CONNECT_TO = 60
CONNECT_TO_VAR = 5

logger = logging.getLogger('flud.comm')

class BadCASKeyException(Exception):
    pass

class NotFoundException(Exception):
    pass

class BadRequestException(Exception):
    pass


i = 0
"""
Some utility functions used by both client and server.
"""
def updateNodes(client, config, nodes):
    """Records nodes learned from a peer's response.  Each entry is
    (host, port, id, pubkey_hex); the ID is checked against the key."""
    if nodes and not isinstance(nodes, list) and not isinstance(nodes, tuple):
        raise TypeError("updateNodes must be called with node list, tuple,"
                " or kData dict")
    for i in nodes:
        host = i[0]
        port = i[1]
        nID = i[2]
        try:
            nKu = PeerKey.from_wire(i[3])
        except (TypeError, ValueError):
            logger.info("ignoring node entry with bad key: %r", (i,))
            continue
        try:
            # third-party reports never overwrite an address we already
            # have for a node -- only direct, authenticated contact does
            updateNode(client, config, getCanonicalIP(host), port, nKu, nID,
                    authoritative=False)
        except ValueError as exc:
            # an entry whose ID doesn't match its key: someone is lying
            logger.info("ignoring node entry: %s", exc)

def updateNode(client, config, host, port, nKu=None, nID=None,
        authoritative=True):
    """
    Updates this node's view of the given node.  This includes updating
    the known-nodes record, trust, and routing table information.

    With the authenticated transport every peer we talk to is identified by
    its key, so nKu is normally present.  If only an ID is known and the
    node isn't in config.nodes, it's simply not recorded (it will be when
    we next hear from it) -- previously this fired a background GETID round
    trip for every such responder.
    """
    if isinstance(nID, int):
        nID = "%064x" % nID
    if nKu is None:
        if nID is not None and nID in config.nodes:
            nKu = PeerKey.from_wire(config.nodes[nID]['Ku'])
        else:
            return
    if not isinstance(nKu, PeerKey):
        nKu = PeerKey.from_wire(nKu)
    if nID is None:
        nID = nKu.id()
    elif nID != nKu.id():
        raise ValueError("updateNode: given nID doesn't match given nKu."
                " '%s' != '%s'" % (nID, nKu.id()))
    # (a node may record itself: a standalone node stores blocks locally,
    # as it always has)
    if nID not in config.nodes:
        config.addNode(nID, host, port, nKu)
    else:
        rec = config.nodes[nID]
        if rec.get('host') != host or int(rec.get('port', 0)) != int(port):
            if not authoritative:
                host, port = rec['host'], rec['port']
            else:
                rec['host'] = host
                rec['port'] = port
    node = (host, int(port), int(nID, 16), nKu.wire())
    book = getattr(getattr(client, "node", None), "address_book", None)
    if book is not None:
        book.seen(nID, host, int(port), nKu.wire(), direct=authoritative)
    replacee = config.routing.updateNode(node)
    if replacee is not None:
        logging.getLogger('flud').info(
                "determining if replacement in ktable is needed")
        replaceNode(None, config.routing, replacee, node)

def replaceNode(error, routing, replacee, replacer):
    routing.replaceNode(replacee, replacer) 
    print("replaced node in ktable")

def requireParams(request, paramNames):
    # Looks for the named parameters in request.  If found, returns
    # a dict of param/value mappings.  If any named parameter is missing,
    # raises an exception
    params = {}
    for i in paramNames:
        try:
            key = i
            if key not in request.args and isinstance(key, str):
                key = key.encode("utf-8")
            val = request.args[key][0]
            if isinstance(val, bytes):
                val = val.decode("utf-8")
            params[i] = val
        except:
            raise Exception("missing parameter '"+i+"'") #XXX: use cust Exc
    return params

@functools.lru_cache(maxsize=4096)
def getCanonicalIP(IP):
    # Preserve loopback targets as loopback. Rewriting localhost to the
    # machine FQDN can point at a non-listening interface (for example Mac.lan).
    local_fqdn = socket.getfqdn()
    if isinstance(IP, str) and IP.lower() == local_fqdn.lower():
        return '127.0.0.1'
    if IP in ('127.0.0.1', 'localhost', '::1'):
        return '127.0.0.1'
    else:
        return socket.getfqdn(IP)

class ImposterException(FludException):
    pass
