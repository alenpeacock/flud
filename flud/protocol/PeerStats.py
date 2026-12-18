"""
PeerStats.py -- per-peer round-trip estimation, timeouts and retry policy.

Previously every RPC used fixed, enormous timeouts (kprimitive_to=1900s,
primitive_to=3800s) with MAXTIMEOUTS=5 immediate retries, so one hung or
dead peer could stall a lookup or file operation for a very long time, and
a refused connection was retried 5 times back-to-back.

This module keeps an RFC 6298-style smoothed RTT estimate per (host, port)
on each node, and derives:

  * DHT RPC timeouts: srtt + 4*rttvar, clamped to [DHT_MIN, DHT_MAX]
    (DHT_DEFAULT before any sample exists).  Lookups have alternative
    candidates, so a slow peer should be abandoned quickly.
  * control-primitive timeouts (ID, VERIFY, DELETE): same estimate, wider
    clamp.
  * transfer timeouts (STORE/RETRIEVE bodies): a connect timeout plus a
    socket-idle (sock_read) timeout, with a total scaled by payload size at
    a conservative minimum throughput -- large transfers are never cut off
    just for being large, but a stalled one is.

and a retry policy: connection-refused / unreachable errors are not worth
retrying immediately (DHT: never; primitives: once), timeouts are retried
with exponential backoff and jitter.
"""

import asyncio
import random
import threading
import time


DHT_DEFAULT_S = 5.0
DHT_MIN_S = 1.0   # RFC 6298 minimum RTO
DHT_MAX_S = 10.0

PRIMITIVE_DEFAULT_S = 15.0
PRIMITIVE_MIN_S = 2.0
PRIMITIVE_MAX_S = 60.0

CONNECT_S = 5.0
SOCK_IDLE_S = 30.0
MIN_TRANSFER_BYTES_PER_S = 64 * 1024   # floor used to size total timeouts
TRANSFER_BASE_S = 30.0

DHT_MAX_ATTEMPTS = 2
PRIMITIVE_MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 0.2
BACKOFF_MAX_S = 5.0


class RttEstimator:
    """RFC 6298 smoothed RTT / RTT variance."""

    __slots__ = ("srtt", "rttvar", "samples", "failures", "last_seen")

    def __init__(self):
        self.srtt = None
        self.rttvar = None
        self.samples = 0
        self.failures = 0
        self.last_seen = None

    def observe(self, rtt):
        if self.srtt is None:
            self.srtt = rtt
            self.rttvar = rtt / 2.0
        else:
            self.rttvar = 0.75 * self.rttvar + 0.25 * abs(self.srtt - rtt)
            self.srtt = 0.875 * self.srtt + 0.125 * rtt
        self.samples += 1
        self.failures = 0
        self.last_seen = time.monotonic()

    def rto(self):
        if self.srtt is None:
            return None
        return self.srtt + 4.0 * self.rttvar


class PeerStats:
    def __init__(self):
        self._peers = {}
        self._lock = threading.Lock()

    def _get(self, host, port):
        key = (host, int(port))
        est = self._peers.get(key)
        if est is None:
            with self._lock:
                est = self._peers.setdefault(key, RttEstimator())
        return est

    def observe(self, host, port, rtt):
        self._get(host, port).observe(rtt)

    def failure(self, host, port):
        self._get(host, port).failures += 1

    def srtt(self, host, port):
        est = self._peers.get((host, int(port)))
        return None if est is None else est.srtt

    def rto(self, host, port, default, lo, hi):
        est = self._peers.get((host, int(port)))
        rto = est.rto() if est is not None else None
        if rto is None:
            return default
        return max(lo, min(hi, rto))


def peer_stats(node):
    stats = getattr(node, "peer_stats", None)
    if stats is None:
        stats = PeerStats()
        node.peer_stats = stats
    return stats


def dht_timeout(node, host, port):
    """Seconds to wait for a DHT RPC's response."""
    return peer_stats(node).rto(host, port, DHT_DEFAULT_S, DHT_MIN_S, DHT_MAX_S)


def primitive_timeout(node, host, port):
    """Seconds to wait for a control primitive's response."""
    return peer_stats(node).rto(host, port, PRIMITIVE_DEFAULT_S,
            PRIMITIVE_MIN_S, PRIMITIVE_MAX_S)


def transfer_timeout(nbytes=None):
    """Seconds to wait for a transfer to complete, scaled by size at a
    conservative minimum throughput.  Streaming bodies additionally use
    SOCK_IDLE_S as an inactivity timeout."""
    if not nbytes:
        return TRANSFER_BASE_S
    return TRANSFER_BASE_S + float(nbytes) / MIN_TRANSFER_BYTES_PER_S


def is_unreachable(exc):
    """Peer down / refusing connections: retrying immediately is pointless."""
    from flud.protocol.rpc import RpcUnreachable
    return isinstance(exc, (RpcUnreachable, ConnectionRefusedError))


def retry_delay(exc, attempt, max_attempts):
    """Returns seconds to wait before attempt+1, or None to give up.
    `attempt` is the 1-based number of the attempt that just failed."""
    if attempt >= max_attempts:
        return None
    if is_unreachable(exc):
        # one quick retry at most, for transient resets
        if attempt >= 2:
            return None
        return BACKOFF_BASE_S
    delay = min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** (attempt - 1)))
    return delay * (0.5 + random.random())


class RpcTimer:
    """Context helper: measures an RPC's wall time and records it as an RTT
    sample on success, or a failure."""

    def __init__(self, node, host, port):
        self.stats = peer_stats(node)
        self.host = host
        self.port = port
        self.t0 = None

    def __enter__(self):
        self.t0 = time.monotonic()
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.stats.observe(self.host, self.port, time.monotonic() - self.t0)
        elif not issubclass(exc_type, asyncio.CancelledError):
            self.stats.failure(self.host, self.port)
        return False
