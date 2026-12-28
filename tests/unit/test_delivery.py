# SPDX-License-Identifier: GPL-3.0-or-later
"""Staging, validation boundary, safety and atomic publication tests."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from paperless_portal_fetcher.core.delivery import DeliveryManager
from paperless_portal_fetcher.core.errors import (
    CapacityExceeded,
    DestinationConflict,
    InvalidDocument,
    StorageError,
    UnsupportedHandoffLayout,
)
from paperless_portal_fetcher.core.pdf import validate_pdf


def _manager(tmp_path: Path) -> DeliveryManager:
    handoff = tmp_path / "handoff"
    (handoff / "staging").mkdir(parents=True)
    (handoff / "consume").mkdir(parents=True)
    return DeliveryManager(handoff)


async def _chunks(*items: bytes) -> AsyncIterator[bytes]:
    for item in items:
        yield item


async def _staged_pdf(
    manager: DeliveryManager,
    tmp_path: Path,
    account_id: str = "account-a",
    local_id: str = "doc_1",
    text: str = "Delivery test",
) -> tuple[str, str, int]:
    from paperless_portal_fetcher.adapters.fixture.pdf import make_pdf

    payload = make_pdf(text)
    part = await manager.stage_stream(
        account_id, local_id, _chunks(payload[:100], payload[100:]), max_bytes=10000
    )
    validate_pdf(part.path, size_bytes=part.size_bytes)
    staged_name = manager.promote_staged_part(account_id, part)
    return staged_name, part.digest, part.size_bytes


def test_validate_layout_success_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    status = manager.validate_layout()
    assert status.device == manager.staging_root.stat().st_dev

    missing = DeliveryManager(tmp_path / "other")
    with pytest.raises(UnsupportedHandoffLayout):
        missing.validate_layout()

    (tmp_path / "handoff" / "consume" / "nested").mkdir()
    symlink_staging = tmp_path / "symlink-handoff"
    (symlink_staging / "consume").mkdir(parents=True)
    (symlink_staging / "staging").symlink_to(tmp_path / "handoff" / "staging")
    with pytest.raises(UnsupportedHandoffLayout, match="symlink"):
        DeliveryManager(symlink_staging).validate_layout()

    overlap = tmp_path / "overlap-handoff"
    (overlap / "consume" / "staging").mkdir(parents=True)
    (overlap / "staging").symlink_to(overlap / "consume" / "staging")
    with pytest.raises(UnsupportedHandoffLayout):
        DeliveryManager(overlap).validate_layout()

    real_stat = os.stat

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        result = real_stat(path, *args, **kwargs)
        if kwargs.get("follow_symlinks") is False:
            return result
        if Path(path) == manager.consume_root:
            return SimpleNamespace(st_dev=result.st_dev + 1)
        return result

    monkeypatch.setattr(os, "stat", fake_stat)
    with pytest.raises(UnsupportedHandoffLayout, match="filesystem"):
        manager.validate_layout()
    monkeypatch.setattr(os, "stat", real_stat)


def test_validate_layout_rejects_unsupported_hardlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)

    def fail_link(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(os, "link", fail_link)
    with pytest.raises(UnsupportedHandoffLayout):
        manager.validate_layout()
    assert list(manager.staging_root.glob(".probe-*")) == []


def test_filename_sanitization_and_deterministic_identity() -> None:
    manager = DeliveryManager(Path("/tmp/unused"))
    assert manager.sanitize_filename("../../etc/passwd") == "passwd"
    assert manager.sanitize_filename("folder\\file\x00name.pdf") == "file_name.pdf"
    assert manager.sanitize_filename("\u00e9t\u00e9 invoice.pdf") == "_t_ invoice.pdf"
    assert manager.sanitize_filename("...") == "document"
    assert manager.sanitize_filename("") == "document"
    first = manager.output_filename(
        "invoice.pdf",
        account_id="account-a",
        adapter_id="fixture",
        remote_id="remote-1",
        revision="1",
    )
    second = manager.output_filename(
        "invoice.pdf",
        account_id="account-a",
        adapter_id="fixture",
        remote_id="remote-1",
        revision="1",
    )
    other = manager.output_filename(
        "invoice.pdf",
        account_id="account-a",
        adapter_id="fixture",
        remote_id="remote-2",
        revision="1",
    )
    assert first == second
    assert first != other
    assert first.startswith("invoice-") and first.endswith(".pdf")
    long_name = manager.output_filename(
        "a" * 300 + ".pdf",
        account_id="a",
        adapter_id="fixture",
        remote_id="r",
        revision=None,
    )
    assert len(long_name) <= 130


async def test_stage_stream_hashes_limits_and_cleans_partial_files(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    part = await manager.stage_stream(
        "account-a", "doc_1", _chunks(b"abc", b"", b"def"), max_bytes=6
    )
    assert part.size_bytes == 6
    assert part.digest == hashlib.sha256(b"abcdef").hexdigest()
    assert part.path.exists()
    assert part.path.stat().st_mode & 0o777 == 0o600
    assert part.path.parent.name == "account-a"
    assert part.path.parent.stat().st_mode & 0o777 == 0o700
    assert not list((tmp_path / "handoff" / "consume").rglob("*"))

    with pytest.raises(InvalidDocument, match="maximum size"):
        await manager.stage_stream("account-a", "doc_1", _chunks(b"1234567"), max_bytes=6)
    assert list(manager.account_staging_dir("account-a").glob("*.part")) == [part.path]
    manager.discard_part(part)

    with pytest.raises(InvalidDocument, match="non-binary"):
        await manager.stage_stream("account-a", "doc_1", _bad_chunks(), max_bytes=10)
    assert list(manager.account_staging_dir("account-a").glob("*.part")) == []

    async def explode() -> AsyncIterator[bytes]:
        yield b"partial"
        raise RuntimeError("provider stream broke")

    with pytest.raises(RuntimeError):
        await manager.stage_stream("account-a", "doc_1", explode(), max_bytes=100)
    assert list(manager.account_staging_dir("account-a").glob("*.part")) == []


async def _bad_chunks() -> AsyncIterator[bytes]:
    yield "not-bytes"  # type: ignore[misc]


async def test_stage_stream_maps_capacity_and_permission_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    real_write = os.write

    def disk_full(fd: int, data: object) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "write", disk_full)
    with pytest.raises(CapacityExceeded):
        await manager.stage_stream("account-a", "doc_1", _chunks(b"data"), max_bytes=100)
    assert list(manager.account_staging_dir("account-a").glob("*")) == []
    monkeypatch.setattr(os, "write", real_write)

    def denied(fd: int, data: object) -> int:
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(os, "write", denied)
    with pytest.raises(StorageError, match="write failed"):
        await manager.stage_stream("account-a", "doc_1", _chunks(b"data"), max_bytes=100)
    assert list(manager.account_staging_dir("account-a").glob("*")) == []


async def test_stage_stream_cancellation_cleans_private_part(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    started = asyncio.Event()
    never = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        yield b"header"
        started.set()
        await never.wait()

    task = asyncio.create_task(manager.stage_stream("account-a", "doc_1", slow(), max_bytes=1000))
    await started.wait()
    assert list(manager.account_staging_dir("account-a").glob("*.part"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(manager.account_staging_dir("account-a").glob("*.part")) == []


async def test_publish_is_atomic_no_clobber_and_safe(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    staged_name, digest, size = await _staged_pdf(manager, tmp_path)
    result = manager.publish_staged(
        "account-a",
        staged_name,
        "person-a/invoice.pdf",
        expected_digest=digest,
        expected_size=size,
    )
    assert result.status == "published"
    destination = manager.consume_root / "person-a" / "invoice.pdf"
    assert destination.read_bytes().startswith(b"%PDF-1.4")
    assert destination.stat().st_mode & 0o777 == 0o640
    assert manager.staged_path_for("account-a", staged_name).exists()

    # Re-publishing the same deterministic destination reconciles by digest.
    reconciled = manager.publish_staged(
        "account-a",
        staged_name,
        "person-a/invoice.pdf",
        expected_digest=digest,
        expected_size=size,
    )
    assert reconciled.status == "reconciled"

    # A different document must never overwrite an existing destination.
    other_name, other_digest, other_size = await _staged_pdf(
        manager,
        tmp_path,
        account_id="account-a",
        local_id="doc_2",
        text="Different content",
    )
    original = destination.read_bytes()
    with pytest.raises(DestinationConflict):
        manager.publish_staged(
            "account-a",
            other_name,
            "person-a/invoice.pdf",
            expected_digest=other_digest,
            expected_size=other_size,
        )
    assert destination.read_bytes() == original
    manager.remove_staged("account-a", other_name)

    # Symlinked output directories and destination files are rejected.
    escape = tmp_path / "outside"
    escape.mkdir()
    (manager.consume_root / "symlink-parent").symlink_to(escape)
    with pytest.raises(UnsupportedHandoffLayout):
        manager.publish_staged(
            "account-a",
            staged_name,
            "symlink-parent/evil.pdf",
            expected_digest=digest,
            expected_size=size,
        )
    assert not (escape / "evil.pdf").exists()

    (manager.consume_root / "real").mkdir()
    (manager.consume_root / "real" / "link.pdf").symlink_to(escape / "target.pdf")
    with pytest.raises(DestinationConflict):
        manager.publish_staged(
            "account-a",
            staged_name,
            "real/link.pdf",
            expected_digest=digest,
            expected_size=size,
        )
    assert not (escape / "target.pdf").exists()
    manager.remove_staged("account-a", staged_name)
    assert not manager.staged_path_for("account-a", staged_name).exists()


async def test_publish_rejects_unsupported_link_without_visible_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    staged_name, digest, size = await _staged_pdf(manager, tmp_path)

    def fail_link(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(os, "link", fail_link)
    with pytest.raises(UnsupportedHandoffLayout):
        manager.publish_staged(
            "account-a",
            staged_name,
            "person-a/invoice.pdf",
            expected_digest=digest,
            expected_size=size,
        )
    assert not (manager.consume_root / "person-a" / "invoice.pdf").exists()
    assert [path for path in manager.consume_root.rglob("*") if path.is_file()] == []


async def test_inspect_destination_and_cleanup_references(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    assert manager.inspect_destination("missing/file.pdf").exists is False

    staged_name, digest, size = await _staged_pdf(manager, tmp_path)
    manager.publish_staged(
        "account-a",
        staged_name,
        "a/file.pdf",
        expected_digest=digest,
        expected_size=size,
    )
    snapshot = manager.inspect_destination("a/file.pdf")
    assert snapshot.exists
    assert snapshot.digest == digest
    assert snapshot.size_bytes == size

    staging_dir = manager.account_staging_dir("account-a")
    (staging_dir / "stale.part").write_bytes(b"stale")
    (staging_dir / "stale.staged").write_bytes(b"stale")
    (staging_dir / "subdir").mkdir()
    removed = manager.cleanup_unreferenced("account-a", {staged_name})
    assert removed == 2
    assert manager.staged_path_for("account-a", staged_name).exists()
    assert (staging_dir / "subdir").is_dir()
    manager.remove_staged("account-a", staged_name)


async def test_destination_conflict_from_symlink_roots(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    consume = manager.consume_root
    consume.rmdir()
    consume.symlink_to(tmp_path)
    with pytest.raises(UnsupportedHandoffLayout, match="symlink"):
        manager.validate_layout()
    with pytest.raises(UnsupportedHandoffLayout):
        manager.inspect_destination("a/file.pdf")


def test_staged_path_rejects_traversal(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(StorageError):
        manager.staged_path_for("account-a", "../escape")
    with pytest.raises(StorageError):
        manager.account_staging_dir("../escape")
    with pytest.raises(StorageError):
        manager.destination_path("../escape")
    with pytest.raises(StorageError):
        manager.destination_path("/absolute")


async def test_no_partial_file_visible_while_streaming(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    release = asyncio.Event()
    first_chunk = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        yield b"%PDF-partial"
        first_chunk.set()
        await release.wait()

    task = asyncio.create_task(manager.stage_stream("account-a", "doc_1", slow(), max_bytes=100))
    await first_chunk.wait()
    assert list(manager.consume_root.rglob("*")) == []
    release.set()
    part = await task
    manager.discard_part(part)
