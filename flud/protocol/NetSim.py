"""
NetSim.py -- network emulation for tests and benchmarks.

flud test/bench clusters run on loopback, which hides the round-trip and
bandwidth costs that dominate a real WAN deployment.  This module provides
env-var driven emulation, applied per node process:

  FLUD_SIM_DHT_LATENCY_MS / FLUD_SIM_DHT_JITTER_MS
      (pre-existing) delay injected server-side into DHT RPCs only.

  FLUD_SIM_NET_LATENCY_MS / FLUD_SIM_NET_JITTER_MS
      delay injected server-side into *every* request (data plane included),
      plus one extra delay on every new outbound TCP connection (models the
      TCP handshake round trip, so connection reuse vs. force_close shows up
      in measurements).  Value is an RTT in ms, either 'N' or 'MIN-MAX' (a
      value drawn once per node, giving a heterogeneous network).

  FLUD_SIM_BW_MBPS
      models this node's access link as a FIFO pipe of the given capacity
      (megabits/s), shared by all request and response bodies the node's
      server handles.  Bytes are charged on the server side only, so a
      transfer between two nodes is paced by the receiver/sender server.

When FLUD_SIM_NET_LATENCY_MS is set it supersedes the DHT-only latency (the
DHT-only delay is not added on top).
"""

import asyncio
import os
import random
import time


def resolve_latency_spec_ms(value):
    """Parses latency specs: '' -> 0, 'N' -> N, 'MIN-MAX' -> a value drawn
    once from that range."""
    if not value:
        return 0.0
    value = value.strip()
    if not value:
        return 0.0
    if "-" in value:
        lo_str, hi_str = value.split("-", 1)
        lo, hi = float(lo_str), float(hi_str)
        if hi < lo:
            lo, hi = hi, lo
        return random.uniform(lo, hi)
    return float(value)


class LinkShaper:
    """FIFO link model: each transfer of n bytes occupies the link for
    n/rate seconds, starting when the link is next free."""

    def __init__(self, mbps):
        self.bytes_per_s = mbps * 1e6 / 8.0
        self._next_free = 0.0

    async def transmit(self, nbytes):
        if nbytes <= 0 or self.bytes_per_s <= 0:
            return
        now = time.monotonic()
        start = max(now, self._next_free)
        self._next_free = start + nbytes / self.bytes_per_s
        delay = self._next_free - now
        if delay > 0:
            await asyncio.sleep(delay)


class NetSim:
    """Per-node emulation settings, resolved once from the environment."""

    def __init__(self, environ=None):
        env = os.environ if environ is None else environ
        get = env.get
        self.dht_latency_s = max(
            0.0, resolve_latency_spec_ms(get("FLUD_SIM_DHT_LATENCY_MS"))) / 1000.0
        self.dht_jitter_s = _float_env_from(get, "FLUD_SIM_DHT_JITTER_MS") / 1000.0
        self.net_latency_s = max(
            0.0, resolve_latency_spec_ms(get("FLUD_SIM_NET_LATENCY_MS"))) / 1000.0
        self.net_jitter_s = _float_env_from(get, "FLUD_SIM_NET_JITTER_MS") / 1000.0
        mbps = _float_env_from(get, "FLUD_SIM_BW_MBPS")
        self.shaper = LinkShaper(mbps) if mbps > 0 else None

    @property
    def net_enabled(self):
        return bool(self.net_latency_s or self.net_jitter_s)

    @property
    def enabled(self):
        return bool(self.net_enabled or self.dht_latency_s or self.dht_jitter_s
                or self.shaper)

    def _delay(self, base, jitter):
        delay = base
        if jitter:
            delay += random.uniform(0, jitter)
        return delay

    async def request_delay(self, is_dht):
        if self.net_enabled:
            delay = self._delay(self.net_latency_s, self.net_jitter_s)
        elif is_dht:
            delay = self._delay(self.dht_latency_s, self.dht_jitter_s)
        else:
            delay = 0.0
        if delay > 0:
            await asyncio.sleep(delay)

    async def connect_delay(self):
        if self.net_enabled:
            delay = self._delay(self.net_latency_s, self.net_jitter_s)
            if delay > 0:
                await asyncio.sleep(delay)

    async def transmit(self, nbytes):
        if self.shaper is not None:
            await self.shaper.transmit(nbytes)


def _float_env_from(get, name):
    try:
        return max(0.0, float(get(name) or 0))
    except ValueError:
        return 0.0
