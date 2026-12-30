import asyncio
import os
import socket
from contextlib import contextmanager
from dataclasses import dataclass

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--flud-host",
        action="store",
        default=socket.getfqdn(),
        help="Host name or IP for integration suites that talk to a Flud node.",
    )
    parser.addoption(
        "--flud-stress-primitive-concurrency",
        action="store",
        type=int,
        default=300,
        help="Concurrent operation count for native primitive stress tests.",
    )
    parser.addoption(
        "--flud-stress-k-concurrency",
        action="store",
        type=int,
        default=200,
        help="Concurrent operation count for native k-primitive stress tests.",
    )
    parser.addoption(
        "--flud-stress-timeout",
        action="store",
        type=float,
        default=60.0,
        help="Per-operation timeout in seconds for native stress tests.",
    )


@pytest.fixture(scope="session")
def flud_host(request):
    return request.config.getoption("--flud-host")


@pytest.fixture(scope="session")
def flud_stress_timeout(request):
    return request.config.getoption("--flud-stress-timeout")


@pytest.fixture(scope="session")
def flud_primitive_stress_concurrency(request):
    return request.config.getoption("--flud-stress-primitive-concurrency")


@pytest.fixture(scope="session")
def flud_k_stress_concurrency(request):
    return request.config.getoption("--flud-stress-k-concurrency")


@dataclass
class FludTarget:
    host: str
    port: int
    node: object
    nku: object


@dataclass
class FludCluster:
    host: str
    port: int
    gateway: object
    client: object
    nodes: list


@contextmanager
def _fludhome(home):
    previous = os.environ.get("FLUDHOME")
    os.environ["FLUDHOME"] = str(home)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("FLUDHOME", None)
        else:
            os.environ["FLUDHOME"] = previous


@pytest.fixture
def flud_node(monkeypatch, tmp_path):
    pytest.importorskip("Cryptodome.Cipher")
    from flud.test._standalone import start_test_node

    monkeypatch.setenv("FLUDHOME", str(tmp_path / ".flud"))
    node = start_test_node()
    try:
        yield node
    finally:
        try:
            node.stop()
        except Exception:
            pass


@pytest.fixture
def flud_target(flud_node, flud_host):
    from flud.protocol.FludCommUtil import getCanonicalIP

    host = getCanonicalIP(flud_host)
    port = flud_node.config.port
    nku = asyncio.run(flud_node.client.get_id(host, port))
    return FludTarget(host=host, port=port, node=flud_node, nku=nku)


def _start_cluster(tmp_path, cluster_size, base_port):
    from flud.protocol.FludCommUtil import getCanonicalIP
    from flud.test._standalone import start_test_node

    homes = [tmp_path / f".flud{i}" for i in range(cluster_size)]
    nodes = []
    host = getCanonicalIP("127.0.0.1")
    try:
        with _fludhome(homes[0]):
            gateway = start_test_node(base_port)
        nodes.append(gateway)

        for index, home in enumerate(homes[1:], start=1):
            with _fludhome(home):
                node = start_test_node(base_port + index)
            node._async_tasks.append(
                node.async_runtime.submit(
                    node._async_connectViaGateway(host, gateway.config.port)
                )
            )
            node._async_tasks[-1].result(timeout=60.0)
            nodes.append(node)

        client = nodes[-1]
        for peer in nodes[:-1]:
            asyncio.run(client.client.get_id(host, peer.config.port))
    except Exception:
        _stop_nodes(nodes)
        raise
    return FludCluster(host=host, port=gateway.config.port, gateway=gateway,
            client=client, nodes=nodes)


def _stop_nodes(nodes):
    for node in reversed(nodes):
        try:
            node.stop()
        except Exception:
            pass


@pytest.fixture(scope="session")
def flud_cluster(tmp_path_factory):
    pytest.importorskip("Cryptodome.Cipher")
    cluster = _start_cluster(tmp_path_factory.mktemp("flud-cluster"), 12, 18080)
    try:
        yield cluster
    finally:
        _stop_nodes(cluster.nodes)


@pytest.fixture
def fresh_cluster(tmp_path):
    """A private 8-node cluster for tests that kill nodes or otherwise
    can't share the session cluster."""
    pytest.importorskip("Cryptodome.Cipher")
    cluster = _start_cluster(tmp_path, 8, 18200)
    try:
        yield cluster
    finally:
        _stop_nodes(cluster.nodes)


@pytest.fixture(scope="session", autouse=True)
def _allow_test_group():
    with pytest.MonkeyPatch.context() as env:
        env.setenv("FLUD_TEST_MODE", "1")
        yield
