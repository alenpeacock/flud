"""
FludFileOperations.py (c) 2003-2006 Alen Peacock.  This program is distributed
under the terms of the GNU General Public License (the GPL), version 3.

File-level operations: store, retrieve (by key, by name or a whole
directory), and publish / recover the manifest.

The storage pipeline itself lives in flud/FileStore.py (format v3:
size-adaptive inline / packed / segmented storage with convergent
encryption and erasure coding, sealed per-file records, batched
publishing, signed manifest root).  This module keeps the long-standing
entry points every caller uses and dispatches them onto the node's async
runtime, where its peer connections, packer and publisher live.
"""

import asyncio
import logging
import os
import stat
from zlib import crc32

from flud import FileStore
from flud.async_runtime import maybe_await
from flud.fencode import fencode, fdecode

logger = logging.getLogger('flud.fileops')


def _crc32_value(value):
    if isinstance(value, str):
        value = value.encode("utf-8")
    elif not isinstance(value, (bytes, bytearray)):
        value = str(value).encode("utf-8")
    return crc32(value) & 0xFFFFFFFF


async def _on_runtime(node, coro):
    # file operations always run on the node's runtime loop (callers may be
    # on any loop/thread)
    return await maybe_await(node.async_runtime.submit(coro))


async def store_file(node, filename):
    return await _on_runtime(node, FileStore.store_file(node, filename))


async def retrieve_file(node, key, mkey=None):
    return await _on_runtime(node, FileStore.retrieve_file(node, key, mkey))


async def retrieve_filename(node, filename):
    operation = RetrieveFilename(node, filename)
    return await operation.run()


async def retrieve_manifest(node, snapshot=None):
    return await _on_runtime(node, FileStore.retrieve_manifest(node, snapshot))


async def update_manifest(node):
    return await _on_runtime(node, FileStore.publish_manifest(node))


def pathsplit(fname):
    par, chld = os.path.split(fname)
    if chld == "":
        res = []
        res.append(par)
        return res
    else:
        res = pathsplit(par)
        res.append(os.path.join(par,chld))
        return res


def filemetadata(fname):
    fstat = os.stat(fname)
    return {'path' : fname, 'mode' : fstat[stat.ST_MODE],
        'uid' : fstat[stat.ST_UID], 'gid' : fstat[stat.ST_GID],
        'atim' : fstat[stat.ST_ATIME], 'mtim' : fstat[stat.ST_MTIME],
        'ctim' : fstat[stat.ST_CTIME]}


class RetrieveFilename:
    """
    Retrieves a File given its local name.  Only works if the local manifest
    contains an entry for this filename.
    """

    def __init__(self, node, filename):
        self.node = node
        self.filename = filename
        self.metadir = self.node.config.metadir
        self.config = self.node.config

    async def run(self):
        # RetrieveFile will restore parent dirs, so we don't need to.
        dlist = await self._collect_directory_recoveries(self.filename)
        if dlist is not None:
            logger.debug("%s is a directory in the manifest", self.filename)
            return await self._gatherRecoveries(dlist)

        fmeta = await self.config.getFromManifest(self.filename)
        if fmeta:
            logger.debug("%s is a file in the manifest", self.filename)
            (filekey, backuptime) = fmeta
            metakey = _crc32_value(self.filename)
            if filekey != None and filekey != "":
                logger.debug("calling RetrieveFile %s" % filekey)
                return await retrieve_file(self.node, fencode(filekey),
                        metakey)
            raise LookupError("bad filekey %s for %s"
                    % (filekey, self.filename))
        raise LookupError("no record of %s" % self.filename)

    async def _collect_directory_recoveries(self, path):
        """Recursively gathers retrieve_file() coroutines for every file
        under `path`, or None if `path` doesn't resolve to a directory at
        all. (The manifest tree's children map only lists immediate
        children, so nested subdirectories are walked explicitly here --
        the old flat-dict prefix-scan this replaces matched all
        descendants at any depth but blindly assumed each match was a
        file, which broke on nested directories; this fixes that.)"""
        children = await self.config.listManifestChildren(path)
        if children is None:
            return None
        dlist = []
        for name, ref in children.items():
            child_path = os.path.join(path, name)
            if isinstance(ref, dict) and "hash" in ref:
                sub = await self._collect_directory_recoveries(child_path)
                if sub:
                    dlist.extend(sub)
            else:
                filekey, backuptime = ref
                metakey = _crc32_value(child_path)
                logger.debug("calling RetrieveFile %s" % filekey)
                dlist.append(retrieve_file(self.node, fencode(filekey),
                        metakey))
        return dlist

    async def _gatherRecoveries(self, operations):
        # bounded: a large directory restore shouldn't open every file's
        # fetches at once
        results = await FileStore.retrieve_many(operations)
        gathered = []
        for result in results:
            if isinstance(result, Exception):
                gathered.append((False, result))
            else:
                gathered.append((True, result))
        return gathered
