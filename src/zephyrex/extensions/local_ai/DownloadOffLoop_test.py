# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model download hashes and writes its chunks on a worker thread, never
on the event loop, at most DOWNLOAD_PENDING_CHUNKS behind the network."""

import asyncio
import hashlib
import threading
from typing import Any, List

import pytest

from zephyrex.extensions.local_ai import LocalModels as models_module
from zephyrex.extensions.local_ai.LocalModels import (
    DOWNLOAD_PENDING_CHUNKS,
    _ChunkWriter,
    download_verified,
)

CHUNK = 1000
BODY = bytes(range(256)) * 160  # 40,960 bytes: 41 chunks of 1,000
DIGEST = hashlib.sha256(BODY).hexdigest()


@pytest.fixture
def small_chunks(monkeypatch) -> None:
    monkeypatch.setattr(models_module, "DOWNLOAD_CHUNK_BYTES", CHUNK)


@pytest.fixture
def writes(monkeypatch) -> List[int]:
    """The thread each chunk was hashed and written on."""
    made: List[int] = []
    real = _ChunkWriter._write

    def recorded(self: Any, chunk: bytes) -> None:
        made.append(threading.get_ident())
        real(self, chunk)

    monkeypatch.setattr(_ChunkWriter, "_write", recorded)
    return made


async def test_chunks_are_hashed_and_written_off_the_loop(
    local_http_server, tmp_path, small_chunks, writes
):
    server = local_http_server({"/m": (200, {}, BODY)})
    target = tmp_path / "model.bin"
    await download_verified(f"{server.base_url}/m", target, DIGEST, provider="t")
    assert target.read_bytes() == BODY
    assert len(writes) > 1 and threading.get_ident() not in writes
    assert len(set(writes)) == 1, "one writer thread, so the chunks stay in order"


async def test_a_held_write_neither_stalls_the_loop_nor_buffers_the_download(
    local_http_server, tmp_path, small_chunks, monkeypatch
):
    server = local_http_server({"/m": (200, {}, BODY)})
    release = threading.Event()
    real = _ChunkWriter._write
    handed: List[int] = []
    real_submit = _ChunkWriter._submit

    def held(self: Any, chunk: bytes) -> None:
        release.wait(10)
        real(self, chunk)

    def counted(self: Any, work: Any, *args: Any) -> None:
        if args:
            handed.append(len(args[0]))
        real_submit(self, work, *args)

    monkeypatch.setattr(_ChunkWriter, "_write", held)
    monkeypatch.setattr(_ChunkWriter, "_submit", counted)
    target = tmp_path / "model.bin"
    download = asyncio.ensure_future(
        download_verified(f"{server.base_url}/m", target, DIGEST, provider="t")
    )
    ticks = 0
    for _ in range(30):
        await asyncio.sleep(0.01)
        ticks += 1
    assert ticks == 30, "the loop ran while the disk was held"
    assert not download.done()
    # The bound, plus the one waiting for room: never the whole body.
    assert 0 < len(handed) <= DOWNLOAD_PENDING_CHUNKS + 1
    release.set()
    await asyncio.wait_for(download, 10)
    assert target.read_bytes() == BODY


async def test_a_failed_write_fails_the_download_and_leaves_nothing(
    local_http_server, tmp_path, small_chunks, monkeypatch
):
    server = local_http_server({"/m": (200, {}, BODY)})
    real = _ChunkWriter._write
    count: List[int] = []

    def failing(self: Any, chunk: bytes) -> None:
        count.append(1)
        if len(count) == 3:
            raise OSError("disk full")
        real(self, chunk)

    monkeypatch.setattr(_ChunkWriter, "_write", failing)
    with pytest.raises(OSError, match="disk full"):
        await download_verified(
            f"{server.base_url}/m", tmp_path / "model.bin", DIGEST, provider="t"
        )
    assert list(tmp_path.iterdir()) == []


async def test_an_empty_file_is_kept_when_it_matches(local_http_server, tmp_path):
    server = local_http_server({"/m": (200, {}, b"")})
    target = tmp_path / "empty.bin"
    await download_verified(
        f"{server.base_url}/m", target, hashlib.sha256(b"").hexdigest(), provider="t"
    )
    assert target.read_bytes() == b""
