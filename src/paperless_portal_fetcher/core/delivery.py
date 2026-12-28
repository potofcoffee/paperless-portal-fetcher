# SPDX-License-Identifier: GPL-3.0-or-later
"""Validated staging and atomic no-clobber filesystem delivery."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import unicodedata
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from .errors import (
    CapacityExceeded,
    DestinationConflict,
    FetcherError,
    InvalidDocument,
    StorageError,
    UnsupportedHandoffLayout,
)

_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._ -]")
_MAX_STEM = 110
_MAX_EXTENSION = 16

_UNSUPPORTED_LINK_ERRNOS = frozenset(
    {
        errno.EXDEV,
        errno.EOPNOTSUPP,
        errno.ENOTSUP,
        errno.ENOSYS,
        errno.EMLINK,
    }
)
_CAPACITY_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT})


@dataclass(frozen=True)
class LayoutStatus:
    staging_path: Path
    consume_path: Path
    device: int


@dataclass(frozen=True)
class StagedPart:
    path: Path
    digest: str
    size_bytes: int


@dataclass(frozen=True)
class DestinationSnapshot:
    exists: bool
    digest: str | None = None
    size_bytes: int | None = None


@dataclass(frozen=True)
class PublishResult:
    status: str  # "published" or "reconciled"


class DeliveryManager:
    """Handles private staging, validation helpers and atomic publication."""

    def __init__(self, handoff_dir: Path) -> None:
        self.handoff_dir = handoff_dir
        self.staging_root = handoff_dir / "staging"
        self.consume_root = handoff_dir / "consume"

    @staticmethod
    def identity_suffix(
        account_id: str, adapter_id: str, remote_id: str, revision: str | None
    ) -> str:
        material = f"{account_id}\0{adapter_id}\0{remote_id}\0{revision or ''}".encode()
        return hashlib.sha256(material).hexdigest()[:16]

    @staticmethod
    def sanitize_filename(filename: str) -> str:
        normalized = unicodedata.normalize("NFKC", filename)
        basename = normalized.replace("\\", "/").split("/")[-1]
        cleaned = _FILENAME_UNSAFE.sub("_", basename)
        cleaned = cleaned.replace("\x00", "").strip(" .")
        if not cleaned or set(cleaned) <= {"_", ".", " "}:
            cleaned = "document"
        if len(cleaned) > _MAX_STEM + _MAX_EXTENSION:
            cleaned = cleaned[: _MAX_STEM + _MAX_EXTENSION]
        return cleaned

    @classmethod
    def output_filename(
        cls,
        filename: str,
        *,
        account_id: str,
        adapter_id: str,
        remote_id: str,
        revision: str | None,
    ) -> str:
        safe = cls.sanitize_filename(filename)
        suffix = cls.identity_suffix(account_id, adapter_id, remote_id, revision)
        path = Path(safe)
        extension = path.suffix
        if len(extension) > _MAX_EXTENSION or extension in {".", ".."}:
            extension = ""
        stem = safe[: -len(extension)] if extension else safe
        stem = stem.strip(" .") or "document"
        stem = stem[: max(1, _MAX_STEM - len(suffix) - 1)].rstrip(" .") or "document"
        return f"{stem}-{suffix}{extension}"

    @staticmethod
    def _validate_relative_path(relative: str) -> tuple[str, ...]:
        if not relative or relative.startswith("/") or "\\" in relative:
            raise StorageError("invalid relative handoff path")
        components = relative.split("/")
        for component in components:
            if component in {"", ".", ".."} or "\x00" in component:
                raise StorageError("invalid relative handoff path")
        return tuple(components)

    def _check_root_directory(self, path: Path, label: str) -> os.stat_result:
        try:
            lstat = path.lstat()
        except FileNotFoundError as exc:
            raise UnsupportedHandoffLayout(f"{label} directory is missing") from exc
        except OSError as exc:
            raise StorageError(f"{label} directory is not accessible") from exc
        if stat.S_ISLNK(lstat.st_mode):
            raise UnsupportedHandoffLayout(f"{label} directory must not be a symlink")
        if not stat.S_ISDIR(lstat.st_mode):
            raise UnsupportedHandoffLayout(f"{label} path is not a directory")
        return os.stat(path)

    def validate_layout(self) -> LayoutStatus:
        """Verify staging and consume are separate, writable directories on one filesystem."""

        self._check_root_directory(self.handoff_dir, "handoff")
        staging_stat = self._check_root_directory(self.staging_root, "staging")
        consume_stat = self._check_root_directory(self.consume_root, "consume")
        if staging_stat.st_dev != consume_stat.st_dev:
            raise UnsupportedHandoffLayout(
                "staging and consume directories must share one filesystem"
            )
        resolved_staging = self.staging_root.resolve()
        resolved_consume = self.consume_root.resolve()
        if resolved_staging == resolved_consume:
            raise UnsupportedHandoffLayout("staging and consume directories must differ")
        if resolved_staging.is_relative_to(resolved_consume) or resolved_consume.is_relative_to(
            resolved_staging
        ):
            raise UnsupportedHandoffLayout("staging must be outside the Paperless consume tree")
        if not os.access(self.staging_root, os.W_OK | os.X_OK):
            raise StorageError("staging directory is not writable")
        if not os.access(self.consume_root, os.W_OK | os.X_OK):
            raise StorageError("consume directory is not writable")

        probe_a = self.staging_root / f".probe-{uuid.uuid4().hex}-a"
        probe_b = self.staging_root / f".probe-{uuid.uuid4().hex}-b"
        try:
            fd = os.open(probe_a, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, b"probe")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.link(probe_a, probe_b, follow_symlinks=False)
        except OSError as exc:
            if exc.errno in _UNSUPPORTED_LINK_ERRNOS:
                raise UnsupportedHandoffLayout(
                    "filesystem does not support hard-link publication"
                ) from exc
            raise StorageError("staging hard-link probe failed") from exc
        finally:
            for probe in (probe_a, probe_b):
                try:
                    probe.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        return LayoutStatus(
            staging_path=self.staging_root,
            consume_path=self.consume_root,
            device=staging_stat.st_dev,
        )

    def account_staging_dir(self, account_id: str, *, create: bool = True) -> Path:
        if "/" in account_id or account_id in {"", ".", ".."}:
            raise StorageError("invalid account staging namespace")
        path = self.staging_root / account_id
        if create:
            try:
                path.mkdir(mode=0o700, exist_ok=True)
            except OSError as exc:
                raise StorageError("account staging directory could not be created") from exc
        try:
            lstat = path.lstat()
        except FileNotFoundError:
            return path
        except OSError as exc:
            raise StorageError("account staging directory is not accessible") from exc
        if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISDIR(lstat.st_mode):
            raise UnsupportedHandoffLayout("account staging path must be a real directory")
        try:
            if not path.resolve().is_relative_to(self.staging_root.resolve()):
                raise UnsupportedHandoffLayout("account staging path escapes staging root")
        except OSError as exc:
            raise StorageError("account staging path could not be resolved") from exc
        return path

    def staged_path_for(self, account_id: str, staged_name: str) -> Path:
        if "/" in staged_name or "\\" in staged_name or staged_name in {"", ".", ".."}:
            raise StorageError("invalid staged filename")
        directory = self.account_staging_dir(account_id)
        path = directory / staged_name
        try:
            lstat = path.lstat()
        except FileNotFoundError:
            return path
        except OSError as exc:
            raise StorageError("staged file is not accessible") from exc
        if stat.S_ISLNK(lstat.st_mode):
            raise StorageError("staged file must not be a symlink")
        return path

    async def stage_stream(
        self,
        account_id: str,
        local_id: str,
        chunks: AsyncIterator[bytes],
        *,
        max_bytes: int,
    ) -> StagedPart:
        """Stream bytes into a private .part file, enforcing byte limits and hashing."""

        directory = self.account_staging_dir(account_id)
        part_path = directory / f"{local_id}-{uuid.uuid4().hex}.part"
        try:
            fd = os.open(
                part_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
        except OSError as exc:
            raise StorageError("staging file could not be created") from exc
        digest = hashlib.sha256()
        total = 0
        try:
            try:
                async for chunk in chunks:
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise InvalidDocument("provider returned a non-binary chunk")
                    data = bytes(chunk)
                    if not data:
                        continue
                    total += len(data)
                    if total > max_bytes:
                        raise InvalidDocument("document exceeds configured maximum size")
                    digest.update(data)
                    remaining = memoryview(data)
                    while remaining:
                        try:
                            written = os.write(fd, remaining)
                        except OSError as exc:
                            if exc.errno in _CAPACITY_ERRNOS:
                                raise CapacityExceeded("staging storage capacity exceeded") from exc
                            raise StorageError("staging write failed") from exc
                        if written <= 0:
                            raise StorageError("staging write made no progress")
                        remaining = remaining[written:]
                try:
                    os.fsync(fd)
                except OSError as exc:
                    if exc.errno in _CAPACITY_ERRNOS:
                        raise CapacityExceeded("staging storage capacity exceeded") from exc
                    raise StorageError("staging flush failed") from exc
            finally:
                os.close(fd)
        except FetcherError:
            self._unlink_quietly(part_path)
            raise
        except BaseException:
            self._unlink_quietly(part_path)
            raise
        return StagedPart(path=part_path, digest=digest.hexdigest(), size_bytes=total)

    def promote_staged_part(self, account_id: str, part: StagedPart) -> str:
        """Move a complete validated part to its deterministic private staged name."""

        directory = self.account_staging_dir(account_id)
        local_id = part.path.name.split("-", 1)[0]
        staged_name = f"{local_id}-{part.digest[:16]}.staged"
        target = directory / staged_name
        try:
            os.replace(part.path, target)
            os.chmod(target, 0o600)
            self._fsync_directory(directory)
        except OSError as exc:
            if exc.errno in _CAPACITY_ERRNOS:
                raise CapacityExceeded("staging storage capacity exceeded") from exc
            raise StorageError("staged file could not be finalized") from exc
        return staged_name

    def discard_part(self, part: StagedPart) -> None:
        self._unlink_quietly(part.path)

    def staged_info(self, account_id: str, staged_name: str) -> tuple[int, str] | None:
        path = self.staged_path_for(account_id, staged_name)
        try:
            lstat = path.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StorageError("staged file is not accessible") from exc
        if not stat.S_ISREG(lstat.st_mode):
            raise StorageError("staged file is not a regular file")
        digest = hashlib.sha256()
        total = 0
        try:
            with path.open("rb") as handle:
                while True:
                    block = handle.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    digest.update(block)
        except OSError as exc:
            raise StorageError("staged file could not be read") from exc
        return total, digest.hexdigest()

    def remove_staged(self, account_id: str, staged_name: str) -> None:
        try:
            path = self.staged_path_for(account_id, staged_name)
        except StorageError:
            return
        self._unlink_quietly(path)

    def _ensure_destination_parent(self, components: tuple[str, ...]) -> Path:
        root_stat = self._check_root_directory(self.consume_root, "consume")
        current = self.consume_root
        for component in components:
            candidate = current / component
            try:
                lstat = candidate.lstat()
            except FileNotFoundError:
                try:
                    candidate.mkdir(mode=0o750)
                except FileExistsError:
                    pass
                except OSError as exc:
                    if exc.errno in _CAPACITY_ERRNOS:
                        raise CapacityExceeded("consume directory storage is full") from exc
                    raise StorageError("output directory could not be created") from exc
                try:
                    lstat = candidate.lstat()
                except OSError as exc:
                    raise StorageError("output directory is not accessible") from exc
            except OSError as exc:
                raise StorageError("output directory is not accessible") from exc
            if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISDIR(lstat.st_mode):
                raise UnsupportedHandoffLayout("output path components must be real directories")
            if os.stat(candidate).st_dev != root_stat.st_dev:
                raise UnsupportedHandoffLayout("output directory crosses filesystems")
            current = candidate
        try:
            if not current.resolve().is_relative_to(self.consume_root.resolve()):
                raise UnsupportedHandoffLayout("output path escapes consume root")
        except OSError as exc:
            raise StorageError("output path could not be resolved") from exc
        return current

    def destination_path(self, relative: str, *, create_parents: bool = False) -> Path:
        components = self._validate_relative_path(relative)
        if create_parents:
            directory = self._ensure_destination_parent(components[:-1])
        else:
            directory = self._check_destination_parent(components[:-1])
        return directory / components[-1]

    def _check_destination_parent(self, components: tuple[str, ...]) -> Path:
        root_stat = self._check_root_directory(self.consume_root, "consume")
        current = self.consume_root
        for component in components:
            candidate = current / component
            try:
                lstat = candidate.lstat()
            except FileNotFoundError:
                # The destination cannot exist below a missing safe component.
                return self.consume_root.joinpath(*components)
            except OSError as exc:
                raise StorageError("output directory is not accessible") from exc
            if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISDIR(lstat.st_mode):
                raise UnsupportedHandoffLayout("output path components must be real directories")
            if os.stat(candidate).st_dev != root_stat.st_dev:
                raise UnsupportedHandoffLayout("output directory crosses filesystems")
            current = candidate
        try:
            if not current.resolve().is_relative_to(self.consume_root.resolve()):
                raise UnsupportedHandoffLayout("output path escapes consume root")
        except OSError as exc:
            raise StorageError("output path could not be resolved") from exc
        return current

    def _hash_regular_file(self, path: Path) -> tuple[int, str]:
        lstat = path.lstat()
        if stat.S_ISLNK(lstat.st_mode):
            raise DestinationConflict("destination is a symlink")
        if not stat.S_ISREG(lstat.st_mode):
            raise DestinationConflict("destination is not a regular file")
        digest = hashlib.sha256()
        total = 0
        try:
            with path.open("rb") as handle:
                while True:
                    block = handle.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    digest.update(block)
        except OSError as exc:
            raise StorageError("destination file could not be read") from exc
        return total, digest.hexdigest()

    def inspect_destination(self, relative: str) -> DestinationSnapshot:
        path = self.destination_path(relative)
        try:
            lstat = path.lstat()
        except FileNotFoundError:
            return DestinationSnapshot(exists=False)
        except OSError as exc:
            raise StorageError("destination file is not accessible") from exc
        if stat.S_ISLNK(lstat.st_mode):
            raise DestinationConflict("destination is a symlink")
        if not stat.S_ISREG(lstat.st_mode):
            raise DestinationConflict("destination is not a regular file")
        size, digest = self._hash_regular_file(path)
        return DestinationSnapshot(exists=True, digest=digest, size_bytes=size)

    def publish_staged(
        self,
        account_id: str,
        staged_name: str,
        destination_relpath: str,
        *,
        expected_digest: str,
        expected_size: int,
    ) -> PublishResult:
        """Atomically publish staged bytes without overwriting any destination."""

        staged_path = self.staged_path_for(account_id, staged_name)
        try:
            staged_lstat = staged_path.lstat()
        except FileNotFoundError as exc:
            raise StorageError("staged file is missing") from exc
        if stat.S_ISLNK(staged_lstat.st_mode) or not stat.S_ISREG(staged_lstat.st_mode):
            raise StorageError("staged file must be a regular file")
        if staged_lstat.st_size != expected_size:
            raise StorageError("staged file size does not match pending record")

        destination = self.destination_path(destination_relpath, create_parents=True)
        snapshot = self.inspect_destination(destination_relpath)
        if snapshot.exists:
            if snapshot.digest == expected_digest and snapshot.size_bytes == expected_size:
                return PublishResult(status="reconciled")
            raise DestinationConflict("destination already exists with different content")

        try:
            os.link(staged_path, destination, follow_symlinks=False)
        except FileExistsError:
            snapshot = self.inspect_destination(destination_relpath)
            if snapshot.exists and snapshot.digest == expected_digest:
                return PublishResult(status="reconciled")
            raise DestinationConflict("destination already exists with different content") from None
        except OSError as exc:
            if exc.errno in _UNSUPPORTED_LINK_ERRNOS:
                raise UnsupportedHandoffLayout(
                    "filesystem does not support atomic no-clobber publication"
                ) from exc
            if exc.errno in _CAPACITY_ERRNOS:
                raise CapacityExceeded("consume storage capacity exceeded") from exc
            raise StorageError("atomic document publication failed") from exc

        try:
            os.chmod(destination, 0o640, follow_symlinks=False)
            self._fsync_file(destination)
            self._fsync_directory(destination.parent)
        except OSError as exc:
            raise StorageError("published file metadata could not be flushed") from exc
        return PublishResult(status="published")

    def cleanup_unreferenced(self, account_id: str, referenced_names: set[str]) -> int:
        directory = self.account_staging_dir(account_id, create=False)
        try:
            entries = list(os.scandir(directory))
        except FileNotFoundError:
            return 0
        except OSError as exc:
            raise StorageError("staging directory could not be scanned") from exc
        removed = 0
        for entry in entries:
            if entry.name in referenced_names:
                continue
            try:
                lstat = os.lstat(entry.path)
                if stat.S_ISDIR(lstat.st_mode):
                    continue
                os.unlink(entry.path)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise StorageError("stale staging file could not be removed") from exc
        return removed

    @staticmethod
    def _fsync_file(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        flags = os.O_RDONLY | os.O_DIRECTORY
        try:
            fd = os.open(path, flags)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except OSError:
            return
