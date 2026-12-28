# SPDX-License-Identifier: GPL-3.0-or-later
"""PDF validation tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from paperless_portal_fetcher.adapters.fixture.pdf import make_encrypted_pdf, make_pdf
from paperless_portal_fetcher.core.errors import DocumentBlocked, InvalidDocument
from paperless_portal_fetcher.core.pdf import validate_pdf


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def test_valid_pdf_passes(tmp_path: Path) -> None:
    payload = make_pdf("Synthetic content")
    path = _write(tmp_path, "valid.pdf", payload)
    validate_pdf(path, size_bytes=len(payload))


def test_invalid_variants_are_rejected(tmp_path: Path) -> None:
    valid = make_pdf("Truncated fixture")
    cases = {
        "empty.pdf": b"",
        "html.pdf": b"<html><body>Login required</body></html>",
        "malformed.pdf": b"%PDF-1.4\nincomplete",
        "truncated.pdf": valid[: len(valid) // 2],
        "noeof.pdf": valid[: valid.rfind(b"%%EOF")],
        "nopages.pdf": b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n",
    }
    for name, payload in cases.items():
        path = _write(tmp_path, name, payload)
        with pytest.raises(InvalidDocument):
            validate_pdf(path, size_bytes=len(payload))


def test_encrypted_pdf_is_blocked_without_decryption(tmp_path: Path) -> None:
    payload = make_encrypted_pdf("Sensitive synthetic")
    path = _write(tmp_path, "encrypted.pdf", payload)
    with pytest.raises(DocumentBlocked) as exc_info:
        validate_pdf(path, size_bytes=len(payload))
    assert exc_info.value.reason == "encrypted_pdf"


def test_missing_file_is_not_treated_as_valid(tmp_path: Path) -> None:
    with pytest.raises(InvalidDocument):
        validate_pdf(tmp_path / "missing.pdf", size_bytes=100)
