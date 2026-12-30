import asyncio
import itertools
import logging
import os

from flud.fencode import fdecode, fencode

logger = logging.getLogger("flud.local.async_client")


class AsyncLocalClient:
    """Client for a node's local command protocol.

    After authenticating, every request is sent with a request tag
    ("#<id> CMD?data") and the server echoes the tag on its response, so
    any number of requests can be in flight on one connection at once; a
    single reader task routes responses to their waiters.  (Previously one
    connection carried one request at a time, under a lock, and bulk
    callers opened a pool of separately-authenticated sibling connections.)
    """

    def __init__(self, config, host="127.0.0.1", port=None):
        self.config = config
        self.host = host
        self.port = port if port is not None else config.clientport
        self._reader = None
        self._writer = None
        self._lock = asyncio.Lock()        # serializes connect/auth
        self._wlock = asyncio.Lock()
        self._pending = {}
        self._rids = itertools.count(1)
        self._reader_task = None

    async def connect(self):
        async with self._lock:
            if self._writer is not None and not self._writer.is_closing() \
                    and self._reader_task is not None \
                    and not self._reader_task.done():
                return
            self._reader, self._writer = await asyncio.open_connection(
                self.host, self.port
            )
            await self._authenticate()
            self._reader_task = asyncio.get_running_loop().create_task(
                    self._read_loop())

    async def close(self):
        if self._writer is None:
            return
        if self._reader_task is not None:
            self._reader_task.cancel()
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except Exception:
            pass
        self._fail_pending(ConnectionError("client closed"))
        self._reader = None
        self._writer = None
        self._reader_task = None

    def _fail_pending(self, exc):
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _authenticate(self):
        response = await self._send_line("AUTH?")
        if response[0] != "AUTH" or response[1] != "?":
            raise RuntimeError("unexpected auth challenge response")
        challenge = response[2]
        challenge = (fdecode(challenge),)
        answer = self.config.Kr.decrypt(challenge)
        if isinstance(answer, bytes):
            answer = answer.decode("utf-8")
        response = await self._send_line("AUTH:%s" % answer)
        if response[0] != "AUTH" or response[1] != ":":
            raise RuntimeError("authentication failed")

    @staticmethod
    def _parse(decoded):
        return decoded[:4], decoded[4], decoded[5:]

    async def _send_line(self, line):
        """Untagged request/response; only used before the reader task
        starts (authentication)."""
        self._writer.write((line + "\r\n").encode("utf-8"))
        await self._writer.drain()
        raw = await self._reader.readline()
        if not raw:
            raise ConnectionError("connection closed by local server")
        return self._parse(raw.decode("utf-8").rstrip("\r\n"))

    async def _read_loop(self):
        try:
            while True:
                raw = await self._reader.readline()
                if not raw:
                    raise ConnectionError("connection closed by local server")
                decoded = raw.decode("utf-8").rstrip("\r\n")
                if not decoded.startswith("#"):
                    logger.warning("untagged local response ignored: %s", decoded[:80])
                    continue
                sp = decoded.find(" ")
                tag, rest = decoded[1:sp], decoded[sp + 1:]
                fut = self._pending.pop(tag, None)
                if fut is not None and not fut.done():
                    fut.set_result(self._parse(rest))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending(exc if isinstance(exc, ConnectionError)
                    else ConnectionError(str(exc)))

    async def _roundtrip(self, line):
        await self.connect()
        tag = str(next(self._rids))
        fut = asyncio.get_running_loop().create_future()
        self._pending[tag] = fut
        try:
            async with self._wlock:
                self._writer.write(("#%s %s\r\n" % (tag, line)).encode("utf-8"))
                await self._writer.drain()
            return await fut
        finally:
            self._pending.pop(tag, None)

    async def request(self, command, data=""):
        response_command, status, payload = await self._roundtrip(
                "%s?%s" % (command, data))
        if response_command == "DIAG":
            subcommand = payload[:4]
            payload = payload[4:]
            response_command = subcommand
        if status == ":":
            if command in {"NODE", "BKTS"}:
                return payload
            if ":" in payload:
                response, _orig = payload.split(":", 1)
                return fdecode(response)
            return fdecode(payload) if payload else None
        if status == "!":
            if "!" in payload:
                message, _orig = payload.split("!", 1)
                raise RuntimeError(message)
            raise RuntimeError(payload)
        if status == "?":
            return payload
        raise RuntimeError("unexpected response %s%s%s" % (
            response_command, status, payload))

    async def sendPUTF(self, fname, concurrency=8):
        """Stores a single file, or (if fname is a directory) every file in
        its subtree, with up to `concurrency` stores in flight at once over
        this one (multiplexed) connection.

        Returns the raw PUTF result for a single file, or -- for a
        directory -- a flat list of (ok, result_or_exception) tuples, one
        per file found anywhere in the subtree.
        """
        if not os.path.isdir(fname):
            return await self.request("PUTF", fname)

        files = []
        for dirpath, _dirnames, filenames in os.walk(fname):
            for name in filenames:
                files.append(os.path.join(dirpath, name))
        if not files:
            return []

        sem = asyncio.Semaphore(max(1, concurrency))

        async def _one(path):
            async with sem:
                try:
                    return (True, await self.request("PUTF", path))
                except Exception as exc:
                    return (False, exc)

        return list(await asyncio.gather(*(_one(path) for path in files)))

    async def sendGETI(self, fid):
        return await self.request("GETI", fid)

    async def sendGETF(self, fname):
        return await self.request("GETF", fname)

    async def sendFNDN(self, node_id):
        return await self.request("FNDN", node_id)

    async def sendLIST(self, path=""):
        return await self.request("LIST", path)

    async def sendGETM(self, snapshot=""):
        return await self.request("GETM", snapshot)

    async def sendPUTM(self):
        return await self.request("PUTM")

    async def sendDIAGNODE(self):
        command, status, payload = await self._roundtrip("DIAG?NODE")
        if command != "DIAG" or status != ":":
            raise RuntimeError(payload)
        return fdecode(payload[4:])

    async def sendDIAGBKTS(self):
        command, status, payload = await self._roundtrip("DIAG?BKTS")
        if command != "DIAG" or status != ":":
            raise RuntimeError(payload)
        return fdecode(payload[4:])

    async def sendDIAGSTOR(self, command):
        resp_command, status, payload = await self._roundtrip("DIAG?STOR %s" % command)
        return self._decode_diag_response(resp_command, status, payload)

    async def sendDIAGRTRV(self, command):
        resp_command, status, payload = await self._roundtrip("DIAG?RTRV %s" % command)
        return self._decode_diag_response(resp_command, status, payload)

    async def sendDIAGVRFY(self, command):
        resp_command, status, payload = await self._roundtrip("DIAG?VRFY %s" % command)
        return self._decode_diag_response(resp_command, status, payload)

    async def sendDIAGFNDV(self, value):
        return await self.request("FNDV", value)

    def _decode_diag_response(self, response_command, status, payload):
        if response_command != "DIAG":
            raise RuntimeError("unexpected diag response")
        subcommand = payload[:4]
        body = payload[4:]
        if status == ":":
            response, _orig = body.split(":", 1)
            return fdecode(response)
        if status == "!":
            message, _orig = body.split("!", 1)
            raise RuntimeError(message)
        raise RuntimeError("unexpected diag status %s for %s" % (status, subcommand))
