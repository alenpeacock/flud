"""
FludClient.py (c) 2003-2006 Alen Peacock.  This program is distributed under
the terms of the GNU General Public License (the GPL), version 3.

flud client ops.
"""

import asyncio
import os
import stat
import logging

from .ClientPrimitives import *
from .ClientDHTPrimitives import *

logger = logging.getLogger('flud.client')

class FludClient(object):
    """
    This class contains methods which create request objects
    """
    def __init__(self, node):
        self.node = node
        self.current_store_tasks = {}
    
    """
    Data storage primitives
    """
    async def get_id(self, host, port):
        return await send_get_id(self.node, host, port)

    async def store(self, filename, metadata, host, port, nKu=None):
        # concurrent stores of the same block to the same peer (identical
        # files, 0-byte files) share one in-flight request
        key = "%s:%d:%s" % (host, port, filename)
        if key in self.current_store_tasks:
            logger.debug("returning saved store op for %s in store", filename)
            return await self.current_store_tasks[key]
        operation = asyncio.ensure_future(send_store_request(
                nKu, self.node, host, port, filename, metadata))
        self.current_store_tasks[key] = operation
        try:
            return await operation
        finally:
            self.current_store_tasks.pop(key, None)

    # XXX: need a version that takes a metakey, too
    async def retrieve(self, filekey, host, port, nKu=None, metakey=True,
            target_dir=None):
        if not nKu:
            nKu = await self.get_id(host, port)
        return await send_retrieve(
                nKu, self.node, host, port, filekey, metakey,
                target_dir=target_dir)
    
    async def verify(self, filekey, offset, length, host, port, nKu=None,
            meta=None):
        if not nKu:
            nKu = await self.get_id(host, port)
        return await send_verify(
                nKu, self.node, host, port, filekey, offset, length, meta)

    async def delete(self, filekey, metakey, host, port, nKu=None):
        if not nKu:
            nKu = await self.get_id(host, port)
        return await send_delete(
                nKu, self.node, host, port, filekey, metakey)
    
    """
    DHT single primitives (single call to single peer).  These should probably
    only be called for testing or bootstrapping (`send_k_find_node` can be used to
    'connect' to the flud network via a gateway, for instance).  Use the
    recursive primitives for doing DHT ops.
    """
    async def send_k_find_node(self, host, port, key, metrics=None):
        return await send_k_find_node(self.node, host, port, key, metrics=metrics)

    async def send_k_store(self, host, port, key, val, metrics=None):
        return await send_k_store(self.node, host, port, key, val, metrics=metrics)

    async def send_k_find_value(self, host, port, key, metrics=None):
        return await send_k_find_value(self.node, host, port, key, metrics=metrics)
    
    """
    DHT recursive primitives (recursive calls to muliple peers)
    """
    async def k_find_node(self, key, metrics=None, alpha=None, alpha_mode="fixed"):
        return await k_find_node(
            self.node, key, metrics=metrics, alpha=alpha, alpha_mode=alpha_mode)
    
    async def k_store(self, key, val, metrics=None, alpha=None, alpha_mode="fixed",
            write_quorum=None):
        return await k_store(
            self.node, key, val, metrics=metrics, alpha=alpha, alpha_mode=alpha_mode,
            write_quorum=write_quorum)

    async def k_find_value(self, key, metrics=None, alpha=None, alpha_mode="fixed",
            value_policy="first", read_quorum=None):
        return await k_find_value(
            self.node,
            key,
            metrics=metrics,
            alpha=alpha,
            alpha_mode=alpha_mode,
            read_quorum=read_quorum,
            value_policy=value_policy,
        )
    
