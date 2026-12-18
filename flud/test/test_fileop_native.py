import asyncio
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from zlib import crc32

import pytest

pytest.importorskip("Cryptodome.Cipher")

import flud.FludFileOperations as fileops
from flud.test._primitive_data import create_case_file


pytestmark = [pytest.mark.integration]


@dataclass
class FileOpCases:
    small: list[str]
    large: list[str]
    small_duplicates: list[str]
    large_duplicates: list[str]

    @property
    def all_paths(self):
        return self.small + self.large + self.small_duplicates + self.large_duplicates


def _run(awaitable):
    return asyncio.run(awaitable)


def _gather(awaitables):
    async def _collect():
        return await asyncio.gather(*awaitables)

    return asyncio.run(_collect())


def _manifest_has_all(config, paths):
    async def _check():
        for path in paths:
            if await config.getFromManifest(path) is None:
                return False
        return True

    return asyncio.run(_check())


def _crc32(path):
    value = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            value = crc32(chunk, value)
    return value & 0xFFFFFFFF


def _store_many(node, paths):
    return _gather([fileops.store_file(node, path) for path in paths])


def _retrieve_file(node, path):
    return _run(fileops.retrieve_filename(node, path))


def _assert_round_trip(node, path):
    retrieved = _retrieve_file(node, path)
    saved_path = retrieved[0] if isinstance(retrieved, (list, tuple)) else retrieved
    assert os.path.exists(saved_path)
    assert _crc32(path) == _crc32(saved_path)


@pytest.fixture
def fileop_cases():
    case_dir = Path(tempfile.mkdtemp(prefix="ffot-", dir="/tmp"))
    try:
        small_one = create_case_file(case_dir, 5120, "small-one").path
        small_two = create_case_file(case_dir, 5120, "small-two").path
        small_dup = f"{small_two}.dup"
        shutil.copy(small_two, small_dup)

        large_one = create_case_file(case_dir, 513000, "large-one").path
        large_two = create_case_file(case_dir, 513000, "large-two").path
        large_dup = f"{large_two}.dup"
        shutil.copy(large_two, large_dup)

        yield FileOpCases(
            small=[small_one, small_two],
            large=[large_one, large_two],
            small_duplicates=[small_two, small_dup],
            large_duplicates=[large_two, large_dup],
        )
    finally:
        shutil.rmtree(case_dir, ignore_errors=True)


@pytest.fixture
def stored_fileops(flud_cluster, fileop_cases):
    node = flud_cluster.client
    _store_many(node, fileop_cases.small)
    _store_many(node, fileop_cases.large)
    _store_many(node, fileop_cases.small_duplicates)
    _store_many(node, fileop_cases.large_duplicates)
    return fileop_cases


def test_native_fileops_store_updates_master_metadata(flud_cluster, stored_fileops):
    assert _manifest_has_all(flud_cluster.client.config, stored_fileops.all_paths)


def test_native_fileops_retrieve_round_trips_unique_small(flud_cluster, stored_fileops):
    for path in stored_fileops.small:
        _assert_round_trip(flud_cluster.client, path)


def test_native_fileops_retrieve_round_trips_unique_large(flud_cluster, stored_fileops):
    for path in stored_fileops.large:
        _assert_round_trip(flud_cluster.client, path)


def test_native_fileops_retrieve_round_trips_duplicate_small(flud_cluster, stored_fileops):
    for path in stored_fileops.small_duplicates:
        _assert_round_trip(flud_cluster.client, path)


def test_native_fileops_retrieve_round_trips_duplicate_large(flud_cluster, stored_fileops):
    for path in stored_fileops.large_duplicates:
        _assert_round_trip(flud_cluster.client, path)


def test_native_fileops_same_path_double_store(flud_cluster, fileop_cases):
    path = fileop_cases.small[0]
    node = flud_cluster.client

    _run(fileops.store_file(node, path))
    _run(fileops.store_file(node, path))

    assert _manifest_has_all(node.config, [path])
    _assert_round_trip(node, path)


# --- retrieve hygiene (per-operation work dirs, share verification) -----

def test_native_fileops_concurrent_retrieve_of_identical_and_distinct_files(flud_cluster):
    """Regression for the concurrent-retrieve race: the original retrieve
    downloaded shares and wrote rec1/rec2/rec3 intermediates under shared,
    content-derived names in clientdir, so concurrent retrieves of files
    sharing content deleted each other's shares mid-decode.  Retrieval now
    decodes in memory and writes each file once, via a private temp file."""
    node = flud_cluster.client
    case_dir = Path(tempfile.mkdtemp(prefix="ffcr-", dir="/tmp"))
    try:
        base = create_case_file(case_dir, 40000, "conc-base").path
        copies = []
        for i in range(3):
            dup = "%s.copy%d" % (base, i)
            shutil.copy(base, dup)
            copies.append(dup)
        distinct = [create_case_file(case_dir, 20000 + i, "conc-%d" % i).path
                    for i in range(3)]
        paths = [base] + copies + distinct
        expected = {p: _crc32(p) for p in paths}
        _store_many(node, paths)
        for p in paths:
            os.remove(p)
        results = _gather([fileops.retrieve_filename(node, p) for p in paths])
        assert len(results) == len(paths)
        for p in paths:
            assert os.path.exists(p), p
            assert _crc32(p) == expected[p], p
        # no leaked temp files
        leftovers = [d for d in os.listdir(case_dir) if d.startswith(".flud-rtrv-")]
        assert leftovers == []
    finally:
        shutil.rmtree(case_dir, ignore_errors=True)
