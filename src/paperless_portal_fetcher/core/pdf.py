# SPDX-License-Identifier: GPL-3.0-or-later
"""PDF-only document validation for delivery v1."""

from __future__ import annotations

import logging
from pathlib import Path

from pypdf import PdfReader

from .errors import DocumentBlocked, InvalidDocument

_MIN_PDF_BYTES = 16
_TAIL_SEARCH_BYTES = 2048


def validate_pdf(path: Path, *, size_bytes: int) -> None:
    """Validate a complete, unencrypted PDF without modifying its bytes.

    Raises:
        DocumentBlocked: valid-looking encrypted PDF requiring a password.
        InvalidDocument: empty, truncated, HTML, encrypted-malformed or malformed PDF.
    """

    if size_bytes < _MIN_PDF_BYTES:
        raise InvalidDocument("document is empty or too small")
    try:
        with path.open("rb") as handle:
            header = handle.read(16)
            if not header.startswith(b"%PDF-"):
                raise InvalidDocument("document does not have a PDF signature")
            handle.seek(0, 2)
            file_size = handle.tell()
            handle.seek(max(0, file_size - _TAIL_SEARCH_BYTES))
            tail = handle.read(_TAIL_SEARCH_BYTES)
            if b"%%EOF" not in tail:
                raise InvalidDocument("PDF is incomplete")
            handle.seek(0)
            pypdf_logger = logging.getLogger("pypdf")
            old_level = pypdf_logger.level
            pypdf_logger.setLevel(logging.CRITICAL)
            try:
                reader = PdfReader(handle, strict=True)
                if reader.is_encrypted:
                    raise DocumentBlocked("encrypted_pdf")
                pages = len(reader.pages)
                if pages <= 0:
                    raise InvalidDocument("PDF has no pages")
                _ = reader.pages[0]
            finally:
                pypdf_logger.setLevel(old_level)
    except (DocumentBlocked, InvalidDocument):
        raise
    except OSError as exc:
        raise InvalidDocument("document could not be read for validation") from exc
    except Exception as exc:
        raise InvalidDocument("malformed PDF document") from exc
