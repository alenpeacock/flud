"""
ClientDHTPrimitives.py (c) 2003-2006 Alen Peacock.  This program is distributed
under the terms of the GNU General Public License (the GPL), version 3.

Primitive client DHT protocol
"""
import os, time, logging, asyncio, socket
import flud.FludkRouting as FludkRouting
from flud.fencode import fencode, fdecode
from flud.async_runtime import maybe_await
from flud.FludConfig import TrustDeltas
from .FludCommUtil import *
from .PeerStats import (DHT_MAX_ATTEMPTS, RpcTimer, dht_timeout,
        retry_delay)
from .rpc import RpcConnectionError
from .RpcHandlers import node_from_wire



logger = logging.getLogger("flud.client.dht")

# FUTURE: check flud protocol version for backwards compatibility
# XXX: need to make sure we have appropriate timeouts for all comms.
# FUTURE: DOS attacks.  For now, assume that network hardware can filter these 
#      out (by throttling individual IPs) -- i.e., it isn't our problem.  If we
#      want to defend against this at some point, we need to keep track of who
#      is generating requests and then ignore them.
# XXX: might want to consider some self-healing for the kademlia layer, as 
#      outlined by this thread: 
#      http://zgp.org/pipermail/p2p-hackers/2003-August/001348.html (should also
#      consider Zooko's links in the parent to this post).  Basic idea: don't
#      always take the k-closest -- take x random and k-x of the k-closest.
#      Can alternate each round (k-closest / x + k-x-closest) for a bit more
#      diversity (as in "Sybil-resistent DHT routing").
# XXX: right now, calls to updateNode are chained.  Might want to think about
#      doing some of this more asynchronously, so that the recursive parts
#      aren't waiting for remote GETIDs to return before recursing.

"""
The active DHT client path is asyncio-native. Single-hop helpers use the
``send_k_*`` naming scheme, and recursive helpers use the canonical
``k_*`` names.
"""


class _TTLCache:
    """Per-node, in-memory cache for resolved DHT values, so repeated
    k_find_value calls for the same key within a session don't each pay a
    full lookup. Scoped to a single node instance (not module-global),
    since dht_benchmark.py runs many node instances in one process."""

    def __init__(self, ttl_seconds):
        self.ttl = max(0.0, float(ttl_seconds or 0))
        self._store = {}

    def get(self, key):
        entry = self._store.get(key)
        if entry is None:
            return (False, None)
        value, expiry = entry
        if expiry < time.monotonic():
            self._store.pop(key, None)
            return (False, None)
        return (True, value)

    def set(self, key, value):
        if self.ttl <= 0:
            return
        self._store[key] = (value, time.monotonic() + self.ttl)


def _default_cache_ttl_seconds():
    try:
        return float(os.environ.get("FLUD_DHT_CACHE_TTL_S", "30"))
    except ValueError:
        return 30.0


def _node_dht_cache(node):
    cache = getattr(node, "dht_cache", None)
    if cache is None:
        cache = _TTLCache(_default_cache_ttl_seconds())
        node.dht_cache = cache
    return cache


def _node_reputation_lookup(node):
    def _lookup(node_id):
        reputations = getattr(node.config, "reputations", None)
        if reputations is None:
            return TrustDeltas.INITIAL_SCORE
        return reputations.get(node_id, TrustDeltas.INITIAL_SCORE)
    return _lookup


def _track_background_task(node, task):
    """Registers a task on the node so it isn't garbage-collected mid-flight
    and can be cancelled on shutdown. Used for write-quorum stragglers (A1,
    where the task already exists) and read-repair writes (A3)."""
    bg = getattr(node, "_background_dht_tasks", None)
    if bg is None:
        bg = set()
        node._background_dht_tasks = bg
    bg.add(task)
    task.add_done_callback(lambda t: bg.discard(t))
    return task


def _reap(task):
    # lookups return as soon as they have an answer; RPCs still in flight
    # are cancelled, and their outcome must still be collected so asyncio
    # doesn't log "exception was never retrieved"
    if not task.cancelled():
        task.exception()


def _abandon(in_flight):
    for task in list(in_flight):
        task.cancel()


def _spawn_background(node, coro):
    return _track_background_task(node, asyncio.create_task(coro))


async def send_k_find_node(node, host, port, key, command_name="nodes", metrics=None,
        expected_key=None):
    return await maybe_await(
            node.async_runtime.submit(
                _send_k_find_node(node, host, port, key, command_name, metrics,
                    expected_key)))


def _is_timeout_error(exc):
    return isinstance(exc, (asyncio.TimeoutError, socket.timeout))


def _operation_trace(metrics, op_type, **context):
    if metrics is None:
        return None
    if hasattr(metrics, "start_operation"):
        return metrics.start_operation(op_type, **context)
    return metrics


def _contact_key(candidate):
    """The public key a lookup contact was advertised with, if any."""
    return candidate[3] if len(candidate) > 3 else None


async def _dht_call(node, host, port, method, args, metrics=None, expected_key=None):
    """Issues one DHT RPC over the node's persistent peer connection, with
    an RTT-derived timeout and the PeerStats retry policy.  Returns
    (result, peer_key).  `expected_key` pins the connection to the key the
    contact was advertised with."""
    attempt = 0
    while True:
        attempt += 1
        try:
            if metrics:
                metrics.record_rpc_attempt()
            timeout = dht_timeout(node, host, port)
            with RpcTimer(node, host, port):
                conn = await node.peers.get(host, port, expected_key=expected_key)
                result = await conn.call(method, args, timeout=timeout)
            return result, conn.peer_key
        except RpcConnectionError as exc:
            node.peers._drop_addr(host, port)
            book = getattr(node, "address_book", None)
            if book is not None:
                book.failed_addr(host, port)
            failure = exc
        except asyncio.TimeoutError as exc:
            failure = exc
        if metrics:
            metrics.record_rpc_failure(timed_out=_is_timeout_error(failure))
        delay = retry_delay(failure, attempt, DHT_MAX_ATTEMPTS)
        if delay is None:
            raise socket.error("%s to %s:%s failed: %s" % (method, host, port,
                    failure or failure.__class__.__name__))
        await asyncio.sleep(delay)


def _nodes_response(node, host, port, result, peer_key):
    """Converts a wire find_node/find_value response into the
    {'id': hex, 'k': [(host, port, id_int, pubhex), ...]} shape the lookup
    code uses, and records what we learned."""
    responder = peer_key.int_id()
    nodes = []
    for w in result.get("k", []):
        entry = node_from_wire(w)
        if not entry[0]:
            if entry[2] != responder:
                continue
            # the responder's own entry: use the address we reached it at
            entry = (host, port) + entry[2:]
        nodes.append(entry)
    updateNode(node.client, node.config, host, port, peer_key)
    updateNodes(node.client, node.config, nodes)
    return {'id': result.get("id", peer_key.id()), 'k': nodes}


async def _send_k_find_node(node, host, port, key, command_name="nodes", metrics=None,
        expected_key=None):
    host = getCanonicalIP(host)
    result, peer_key = await _dht_call(node, host, port, "find_node",
            {"key": "%x" % key}, metrics, expected_key)
    return _nodes_response(node, host, port, result, peer_key)


async def send_k_find_value(node, host, port, key, metrics=None, expected_key=None):
    return await maybe_await(
            node.async_runtime.submit(
                _send_k_find_value(node, host, port, key, metrics, expected_key)))


async def _send_k_find_value(node, host, port, key, metrics=None, expected_key=None):
    host = getCanonicalIP(host)
    result, peer_key = await _dht_call(node, host, port, "find_value",
            {"key": "%x" % key}, metrics, expected_key)
    if "value" in result:
        updateNode(node.client, node.config, host, port, peer_key)
        return result["value"]
    return _nodes_response(node, host, port, result, peer_key)


async def send_k_store(node, host, port, key, val, metrics=None, expected_key=None):
    return await maybe_await(
            node.async_runtime.submit(
                _send_k_store(node, host, port, key, val, metrics, expected_key)))


async def _send_k_store(node, host, port, key, val, metrics=None, expected_key=None):
    host = getCanonicalIP(host)
    result, peer_key = await _dht_call(node, host, port, "store_value",
            {"key": "%x" % key, "val": fencode(val)}, metrics, expected_key)
    updateNode(node.client, node.config, host, port, peer_key)
    logger.info("kSTORE to %s:%d finished", host, port)
    return ""


def _local_find_value(node, key):
    """This node's own replica of `key`, if it holds one (same per-requester
    view the find_value handler gives remote callers), without an RPC to
    itself."""
    handlers = getattr(node, "rpc_handlers", None)
    if handlers is None:
        return None
    data = handlers.values.get(key)
    if data is None:
        return None
    if not data:
        return ""
    d = fdecode(data)
    me = node.config.nodeID
    if isinstance(d, dict) and me in d:
        d = {"b": d["b"], me: d[me]}
    return fencode(d)


def _onehop_min_view():
    try:
        return int(os.environ.get("FLUD_ONEHOP_MIN_VIEW", 2 * FludkRouting.k))
    except ValueError:
        return 2 * FludkRouting.k


def _onehop_view(node):
    """True when this node's membership view is large enough to route
    one-hop (see Membership.py): lookups are then seeded with the k closest
    *known* nodes and query them all at once."""
    from flud.protocol.Membership import onehop_enabled
    book = getattr(node, "address_book", None)
    return onehop_enabled(node) and book is not None \
            and len(book.entries) >= _onehop_min_view()


def _lookup_seed(node, key):
    if _onehop_view(node):
        from flud.protocol.Membership import closest_known
        return closest_known(node, key, 2 * FludkRouting.k)
    return node.config.routing.findNode(key)


def _lookup_alpha(node, alpha):
    # one-hop: the shortlist is already (nearly) the true k closest, so ask
    # them all in parallel -- one round trip instead of ~log N sequential
    # rounds of alpha=3
    if alpha is None and _onehop_view(node):
        return FludkRouting.k
    return alpha


def _normalize_alpha(alpha):
    if alpha is None:
        alpha = FludkRouting.a
    try:
        alpha = int(alpha)
    except (TypeError, ValueError):
        alpha = FludkRouting.a
    return max(1, alpha)


def _normalize_alpha_mode(alpha_mode):
    mode = (alpha_mode or "fixed").lower()
    if mode not in ("fixed", "adaptive"):
        raise ValueError("invalid alpha mode %r" % alpha_mode)
    return mode


def _normalize_value_policy(value_policy):
    policy = (value_policy or "first").lower()
    if policy not in ("first", "majority", "quorum"):
        raise ValueError("invalid value policy %r" % value_policy)
    return policy


def _normalize_write_quorum(write_quorum, n):
    if n <= 0:
        return 0
    if write_quorum is None:
        required = (n // 2) + 1
    else:
        try:
            required = int(write_quorum)
        except (TypeError, ValueError):
            required = (n // 2) + 1
    return max(1, min(n, required))


def _normalize_read_quorum(read_quorum, n, write_quorum):
    """Default R satisfies Dynamo-style W + R > N for the given write_quorum."""
    if read_quorum is None:
        required = n - write_quorum + 1
    else:
        try:
            required = int(read_quorum)
        except (TypeError, ValueError):
            required = n - write_quorum + 1
    return max(1, min(n, required)) if n > 0 else 1


def _candidate_distance(candidate, key):
    return int(candidate[2]) ^ key


def _candidate_reputation_tier(candidate, reputation_lookup):
    if reputation_lookup is None:
        return 0
    try:
        score = reputation_lookup(int(candidate[2]))
    except Exception:
        return 0
    return 1 if score is not None and score < 0 else 0


def _candidate_sort_key(candidate, key, reputation_lookup=None):
    tier = _candidate_reputation_tier(candidate, reputation_lookup)
    return (tier, _candidate_distance(candidate, key), int(candidate[2]), candidate[0], candidate[1])


def _extract_exact_node_response(response, key):
    if not isinstance(response, dict):
        return None
    candidates = response.get('k', [])
    if len(candidates) == 1 and int(candidates[0][2]) == key:
        return response
    return None


class _AlphaController:
    def __init__(self, base_alpha, mode="fixed"):
        self.base_alpha = _normalize_alpha(base_alpha)
        self.mode = _normalize_alpha_mode(mode)
        self.current_alpha = self.base_alpha
        self._recent = []

    def alpha(self, frontier_size=0, in_flight=0):
        if self.mode == "adaptive":
            ceiling = max(self.base_alpha, min(FludkRouting.k, frontier_size + in_flight))
            self.current_alpha = max(1, min(self.current_alpha, ceiling or self.base_alpha))
        else:
            self.current_alpha = self.base_alpha
        return self.current_alpha

    def note_result(self, success):
        if self.mode != "adaptive":
            return
        self._recent.append(bool(success))
        if len(self._recent) > 8:
            self._recent.pop(0)
        success_count = sum(1 for item in self._recent if item)
        failure_count = len(self._recent) - success_count
        if failure_count >= max(2, len(self._recent) // 2):
            self.current_alpha = max(1, self.current_alpha - 1)
        elif success_count >= max(3, len(self._recent) - 1):
            self.current_alpha = min(FludkRouting.k, self.current_alpha + 1)


class _ValueAccumulator:
    def __init__(self):
        self.counts = {}
        self.total = 0
        self.by_responder = {}

    def observe(self, value, responder=None):
        self.total += 1
        self.counts[value] = self.counts.get(value, 0) + 1
        if responder is not None:
            self.by_responder[responder] = value

    def best_value(self):
        if not self.counts:
            return None
        return max(self.counts.items(), key=lambda item: (item[1], str(item[0])))[0]

    def stale_responders(self, winning_value):
        """Responders whose reported value differs from the winning value --
        used to drive read-repair once a quorum/majority has been reached."""
        return [
            responder for responder, value in self.by_responder.items()
            if value != winning_value
        ]

    def should_return(self, policy, quorum=None):
        if not self.counts:
            return (False, None)
        if policy == "first":
            return (True, self.best_value())
        best_value, best_count = max(
            self.counts.items(), key=lambda item: (item[1], str(item[0])))
        if quorum is not None:
            if best_count >= quorum:
                return (True, best_value)
            return (False, None)
        if best_count >= 2 and (best_count > (self.total / 2.0)):
            return (True, best_value)
        return (False, None)


class _LookupFrontier:
    def __init__(self, key, reputation_lookup=None):
        self.key = key
        self._candidates = {}
        self._reputation_lookup = reputation_lookup

    def _sort_key(self, item):
        return _candidate_sort_key(item, self.key, self._reputation_lookup)

    def add_many(self, candidates):
        for candidate in candidates:
            normalized = tuple(candidate)
            if len(normalized) < 3:
                continue
            normalized = normalized[:2] + (int(normalized[2]),) + normalized[3:]
            node_id = normalized[2]
            current = self._candidates.get(node_id)
            if current is None or _candidate_distance(normalized, self.key) < _candidate_distance(current, self.key):
                self._candidates[node_id] = normalized

    def pending(self, queried_ids, in_flight_ids, failed_ids=()):
        blocked = set(queried_ids) | set(in_flight_ids) | set(failed_ids)
        return sorted(
            (candidate for node_id, candidate in self._candidates.items() if node_id not in blocked),
            key=self._sort_key,
        )

    def shortlist_pending(self, queried_ids, in_flight_ids, failed_ids=()):
        """Standard Kademlia lookup progress: the candidates worth querying
        are only those among the k closest known, non-failed candidates
        (the "shortlist") that haven't been queried yet or aren't already
        in flight.  The lookup has converged once this is empty and nothing
        is in flight -- i.e. the k closest nodes seen have all responded.

        (Previously every un-queried candidate was eligible, so a lookup
        kept walking outward until it had visited nearly every reachable
        node -- ~22 of 25 in the WAN benchmark baseline.)"""
        blocked = set(queried_ids) | set(in_flight_ids)
        return [candidate for candidate in self.best_k(exclude_ids=failed_ids)
                if candidate[2] not in blocked]

    def best_k(self, exclude_ids=()):
        excluded = set(exclude_ids)
        return sorted(
            (candidate for node_id, candidate in self._candidates.items() if node_id not in excluded),
            key=self._sort_key,
        )[:FludkRouting.k]

    def has_better_pending(self, threshold_distance, queried_ids, in_flight_ids, failed_ids=()):
        # failed_ids must be excluded here, not just from the final best_k()
        # result -- otherwise a permanently unreachable candidate that was
        # already tried and failed keeps being reported as "pending" and
        # gets re-queried every round forever (it's never added to
        # queried_ids since it never succeeds, and it's no longer
        # in_flight once its attempt completes).
        blocked = set(queried_ids) | set(in_flight_ids) | set(failed_ids)
        for candidate in sorted(
                (candidate for node_id, candidate in self._candidates.items()
                 if node_id not in blocked),
                key=self._sort_key):
            if threshold_distance is None:
                return True
            return _candidate_distance(candidate, self.key) < threshold_distance
        return False


async def _k_find_node_impl(node, key, op_metrics=None, alpha=None, alpha_mode="fixed"):
    node.DHTtstamp = time.time()
    queried = {}
    failed = set()
    frontier = _LookupFrontier(key, reputation_lookup=_node_reputation_lookup(node))
    controller = _AlphaController(_lookup_alpha(node, alpha), alpha_mode)
    abbrvkey = ("%x" % key)[:8] + "..."
    abbrv = "(%s%s)" % (abbrvkey, str(node.DHTtstamp)[-7:])

    def _update_state(response, host, port):
        exact = _extract_exact_node_response(response, key)
        if exact is not None:
            frontier.add_many(exact.get('k', []))
            if op_metrics:
                op_metrics.set_returned_candidate_count(len(exact['k']))
            return exact
        if not isinstance(response, dict):
            return None
        responder_id = int(response['id'], 16)
        queried[responder_id] = (host, port)
        if op_metrics:
            op_metrics.record_queried_node(responder_id)
        frontier.add_many(response.get('k', []))
        return None

    localhost = getCanonicalIP('localhost')
    local_response = {
        'id': node.config.nodeID,
        'k': _lookup_seed(node, key),
    }
    exact = _update_state(local_response, localhost, node.config.port)
    if exact is not None:
        return exact

    in_flight = {}
    wait_count = 0
    while True:
        pending = frontier.shortlist_pending(
            queried.keys(), (candidate[2] for candidate in in_flight.values()), failed_ids=failed)
        active_alpha = controller.alpha(len(pending), len(in_flight))
        if op_metrics:
            op_metrics.record_alpha(active_alpha)
        while len(in_flight) < active_alpha and pending:
            candidate = pending.pop(0)
            host, port, node_id = candidate[0], candidate[1], candidate[2]
            task = asyncio.create_task(
                send_k_find_node(node, host, port, key, metrics=op_metrics,
                    expected_key=_contact_key(candidate)))
            task.add_done_callback(_reap)
            in_flight[task] = candidate
        if not in_flight:
            break
        if op_metrics:
            op_metrics.record_round()
        logger.debug("FN: %s doing async wait %d", abbrv, wait_count)
        wait_count += 1
        done, _ = await asyncio.wait(
            list(in_flight.keys()), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            candidate = in_flight.pop(task)
            host, port, node_id = candidate[0], candidate[1], candidate[2]
            try:
                response = await task
                controller.note_result(True)
            except Exception as exc:
                controller.note_result(False)
                failed.add(node_id)
                logger.info("kFindNode %s request to %s:%d failed -- %s",
                        abbrv, host, port, str(exc))
                continue
            exact = _update_state(response, host, port)
            if exact is not None:
                _abandon(in_flight)
                return exact

    logger.info("kFindNode %s terminated successfully after %d queries.",
            abbrv, len(queried))
    result = {'k': frontier.best_k(exclude_ids=failed)}
    if op_metrics:
        op_metrics.set_returned_candidate_count(len(result['k']))
    return result


async def k_find_node(node, key, metrics=None, alpha=None, alpha_mode="fixed"):
    op_metrics = _operation_trace(metrics, "k_find_node", key=fencode(key))
    try:
        result = await _k_find_node_impl(
            node, key, op_metrics=op_metrics, alpha=alpha, alpha_mode=alpha_mode)
    except Exception as exc:
        if op_metrics:
            op_metrics.finish_failure(exc, timed_out=_is_timeout_error(exc))
        raise
    if op_metrics:
        op_metrics.finish_success()
    return result


async def k_find_value(node, key, metrics=None, alpha=None, alpha_mode="fixed",
        value_policy="first", read_quorum=None):
    op_metrics = _operation_trace(metrics, "k_find_value", key=fencode(key))
    value_policy = _normalize_value_policy(value_policy)
    quorum = _normalize_read_quorum(read_quorum, FludkRouting.k,
            _normalize_write_quorum(None, FludkRouting.k)) if value_policy == "quorum" else None

    cache = _node_dht_cache(node)
    cache_hit, cached_value = cache.get(key)
    if cache_hit:
        if op_metrics:
            op_metrics.set_cache_hit(True)
            op_metrics.finish_success()
        return cached_value

    node.DHTtstamp = time.time()
    queried = {}
    failed = set()
    frontier = _LookupFrontier(key, reputation_lookup=_node_reputation_lookup(node))
    controller = _AlphaController(_lookup_alpha(node, alpha), alpha_mode)
    values = _ValueAccumulator()
    abbrvkey = ("%x" % key)[:8] + "..."
    abbrv = "(%s%s)" % (abbrvkey, str(node.DHTtstamp)[-7:])

    def _finish_with_value(result):
        cache.set(key, result)
        if value_policy in ("majority", "quorum") and len(values.counts) > 1:
            for responder in values.stale_responders(result):
                host, port, pub = responder
                _spawn_background(node, send_k_store(node, host, port, key, result,
                        expected_key=pub))
        return result

    def _update_state(response, host, port, pub=None):
        if not isinstance(response, dict):
            if response is not None and pub is not None:
                values.observe(response, responder=(host, port, pub))
            elif response is not None:
                values.observe(response)
                if op_metrics:
                    op_metrics.record_value_response()
                    op_metrics.set_value_found(True)
            return response
        responder_id = int(response['id'], 16)
        queried[responder_id] = (host, port)
        if op_metrics:
            op_metrics.record_queried_node(responder_id)
        frontier.add_many(response.get('k', []))
        return None

    localhost = getCanonicalIP('localhost')
    try:
        initial = _local_find_value(node, key)
        if initial is None:
            # no local replica: seed the frontier from our routing table and
            # mark ourselves as queried
            initial = {'id': node.config.nodeID,
                       'k': _lookup_seed(node, key)}
        exact = _update_state(initial, localhost, node.config.port,
                node.config.identity.pub.hex())
        if exact is not None and not isinstance(exact, dict):
            should_return, result = values.should_return(value_policy, quorum=quorum)
            if should_return:
                result = _finish_with_value(result)
                if op_metrics:
                    op_metrics.set_early_terminated(True)
                    op_metrics.finish_success()
                return result

        in_flight = {}
        wait_count = 0
        while True:
            pending = frontier.shortlist_pending(
                queried.keys(), (candidate[2] for candidate in in_flight.values()), failed_ids=failed)
            active_alpha = controller.alpha(len(pending), len(in_flight))
            if op_metrics:
                op_metrics.record_alpha(active_alpha)
            while len(in_flight) < active_alpha and pending:
                candidate = pending.pop(0)
                host, port, node_id = candidate[0], candidate[1], candidate[2]
                task = asyncio.create_task(
                    send_k_find_value(node, host, port, key, metrics=op_metrics,
                        expected_key=_contact_key(candidate)))
                task.add_done_callback(_reap)
                in_flight[task] = candidate
            if not in_flight:
                break
            if op_metrics:
                op_metrics.record_round()
            logger.debug("FV: %s doing async wait %d", abbrv, wait_count)
            wait_count += 1
            done, _ = await asyncio.wait(
                list(in_flight.keys()), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                candidate = in_flight.pop(task)
                host, port, node_id = candidate[0], candidate[1], candidate[2]
                try:
                    response = await task
                    controller.note_result(True)
                except Exception as exc:
                    controller.note_result(False)
                    failed.add(node_id)
                    logger.info("kFindValue %s request to %s:%d failed -- %s",
                            abbrv, host, port, str(exc))
                    continue
                exact = _update_state(response, host, port, _contact_key(candidate))
                if exact is not None and not isinstance(exact, dict):
                    should_return, result = values.should_return(value_policy, quorum=quorum)
                    if should_return:
                        _abandon(in_flight)
                        result = _finish_with_value(result)
                        if op_metrics:
                            op_metrics.set_early_terminated(True)
                            op_metrics.finish_success()
                        return result

        result = values.best_value()
        if result is None:
            logger.info("couldn't get any results")
            if op_metrics:
                op_metrics.finish_success()
            return None
        result = _finish_with_value(result)
        if op_metrics:
            op_metrics.finish_success()
        return result
    except Exception as exc:
        if op_metrics:
            op_metrics.finish_failure(exc, timed_out=_is_timeout_error(exc))
        raise


async def k_store(node, key, val, metrics=None, alpha=None, alpha_mode="fixed",
        write_quorum=None):
    op_metrics = _operation_trace(metrics, "k_store", key=fencode(key))
    try:
        if _onehop_view(node) and alpha is None:
            # one-hop: store straight to the k closest known nodes
            from flud.protocol.Membership import closest_known
            knodes = closest_known(node, key, FludkRouting.k)
        else:
            knodes = await _k_find_node_impl(
                node, key, op_metrics=op_metrics, alpha=alpha, alpha_mode=alpha_mode)
            knodes = knodes['k']
        if op_metrics:
            op_metrics.set_store_destination_count(len(knodes))
            op_metrics.set_returned_candidate_count(len(knodes))
        if len(knodes) < 1:
            raise RuntimeError("can't complete kStore -- no nodes")

        required = _normalize_write_quorum(write_quorum, len(knodes))
        if op_metrics:
            op_metrics.set_write_quorum(required)

        tasks = {
            asyncio.create_task(
                send_k_store(node, knode[0], knode[1], key, val, metrics=op_metrics,
                    expected_key=_contact_key(knode))): knode
            for knode in knodes
        }
        for task in tasks:
            task.add_done_callback(_reap)
        successes = 0
        failures = []
        while tasks and successes < required:
            done, _pending = await asyncio.wait(
                list(tasks.keys()), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                tasks.pop(task)
                try:
                    task.result()
                except Exception as exc:
                    failures.append(exc)
                    if op_metrics:
                        op_metrics.record_store_failure(timed_out=_is_timeout_error(exc))
                    continue
                successes += 1
                if op_metrics:
                    op_metrics.record_store_success()

        if successes < required:
            raise RuntimeError(failures or "kStore quorum not reached")

        if tasks:
            # Quorum met before every target finished -- let the rest
            # complete (or fail) in the background rather than blocking
            # the caller on every replica, per the optimistic-write model.
            for task in tasks:
                _track_background_task(node, task)

        # k_find_value normally returns the still-fencoded wire value (its
        # callers fdecode() it themselves) -- cache the same representation
        # so a cache hit is indistinguishable from a real round trip.
        _node_dht_cache(node).set(key, fencode(val))
        logger.info("kStore finished (%d/%d succeeded, quorum=%d)",
                successes, len(knodes), required)
        if op_metrics:
            op_metrics.finish_success()
        return ""
    except Exception as exc:
        if op_metrics:
            op_metrics.finish_failure(exc, timed_out=_is_timeout_error(exc))
        raise
