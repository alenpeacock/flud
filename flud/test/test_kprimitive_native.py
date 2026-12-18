import asyncio

import pytest

pytest.importorskip("Cryptodome.Cipher")

from flud.fencode import fdecode


pytestmark = pytest.mark.integration

KEY = 87328673569979667228965797330646992089697345905484734072690869757741450870337

TESTVAL = {
    (0, 802484): 465705,
    (1, 780638): 465705,
    (2, 169688): 465705,
    (3, 267175): 465705,
    (4, 648636): 465705,
    (5, 838315): 465705,
    (6, 477619): 465705,
    (7, 329906): 465705,
    (8, 610565): 465705,
    (9, 217811): 465705,
    (10, 374124): 465705,
    (11, 357214): 465705,
    (12, 147307): 465705,
    (13, 427751): 465705,
    (14, 927853): 465705,
    (15, 760369): 465705,
    (16, 707029): 465705,
    (17, 479234): 465705,
    (18, 190455): 465705,
    (19, 647489): 465705,
    (20, 620470): 465705,
    (21, 777532): 465705,
    (22, 622383): 465705,
    (23, 573283): 465705,
    (24, 613082): 465705,
    (25, 433593): 465705,
    (26, 584543): 465705,
    (27, 337485): 465705,
    (28, 911014): 465705,
    (29, 594065): 465705,
    (30, 375876): 465705,
    (31, 726818): 465705,
    (32, 835759): 465705,
    (33, 814060): 465705,
    (34, 237176): 465705,
    (35, 538268): 465705,
    (36, 272650): 465705,
    (37, 314058): 465705,
    (38, 257714): 465705,
    (39, 439931): 465705,
    "k": 20,
    "n": 20,
}


def _run(coro):
    return asyncio.run(coro)


def _decode_if_needed(value):
    try:
        return fdecode(value)
    except (ValueError, TypeError):
        return value


def _assert_node_response(response):
    assert isinstance(response, dict)
    assert "k" in response
    assert isinstance(response["k"], list)
    if "id" in response:
        assert isinstance(response["id"], str)
    if response["k"]:
        candidate = response["k"][0]
        assert isinstance(candidate, tuple)
        assert len(candidate) == 4


def test_native_sendk_find_node(flud_target):
    response = _run(
        flud_target.node.client.send_k_find_node(
            flud_target.host,
            flud_target.port,
            KEY,
        )
    )
    _assert_node_response(response)


def test_native_k_find_node(flud_target):
    response = _run(flud_target.node.client.k_find_node(KEY))
    _assert_node_response(response)


def test_native_sendk_store_and_k_store(flud_target):
    send_result = _run(
        flud_target.node.client.send_k_store(
            flud_target.host,
            flud_target.port,
            KEY,
            TESTVAL,
        )
    )
    assert send_result == ""

    recursive_result = _run(flud_target.node.client.k_store(KEY, TESTVAL))
    assert recursive_result == ""


def test_native_k_store_returns_immediately_on_quorum(flud_target):
    # Single-node network: the only k_store target is the local node
    # itself, so write_quorum=1 must still succeed and return "".
    result = _run(
        flud_target.node.client.k_store(KEY, TESTVAL, write_quorum=1)
    )
    assert result == ""


def test_native_k_find_value_cache_hit_skips_network_round_trip(monkeypatch, flud_target):
    import flud.protocol.ClientDHTPrimitives as dht_primitives

    _run(flud_target.node.client.k_store(KEY, TESTVAL))
    # k_store proactively caches the value it just wrote; clear that so this
    # test exercises a genuinely cold first read followed by a cache hit.
    flud_target.node.dht_cache._store.clear()

    call_count = {"n": 0}
    real_send_k_find_value = dht_primitives.send_k_find_value

    async def _counting_send_k_find_value(*args, **kwargs):
        call_count["n"] += 1
        return await real_send_k_find_value(*args, **kwargs)

    monkeypatch.setattr(dht_primitives, "send_k_find_value", _counting_send_k_find_value)
    # a node holding its own replica answers from local storage (no RPC to
    # itself); count that lookup too, so "no further lookups" stays checkable
    real_local = dht_primitives._local_find_value

    def _counting_local(*args, **kwargs):
        call_count["n"] += 1
        return real_local(*args, **kwargs)

    monkeypatch.setattr(dht_primitives, "_local_find_value", _counting_local)

    first = _run(flud_target.node.client.k_find_value(KEY))
    assert call_count["n"] >= 1
    calls_after_first = call_count["n"]

    second = _run(flud_target.node.client.k_find_value(KEY))
    assert _decode_if_needed(second) == TESTVAL
    assert first == second
    # A cache hit must not issue any further lookups (local or network).
    assert call_count["n"] == calls_after_first


def test_native_sendk_find_value_and_k_find_value(flud_target):
    _run(
        flud_target.node.client.send_k_store(
            flud_target.host,
            flud_target.port,
            KEY,
            TESTVAL,
        )
    )
    _run(flud_target.node.client.k_store(KEY, TESTVAL))

    send_result = _run(
        flud_target.node.client.send_k_find_value(
            flud_target.host,
            flud_target.port,
            KEY,
        )
    )
    decoded_send = _decode_if_needed(send_result)
    assert isinstance(decoded_send, (dict, str))

    recursive_result = _run(flud_target.node.client.k_find_value(KEY))
    assert _decode_if_needed(recursive_result) == TESTVAL
