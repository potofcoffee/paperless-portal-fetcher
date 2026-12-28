# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic synthetic PDF generation for the fixture adapter."""

from __future__ import annotations

import io
from functools import lru_cache


def _escape_pdf_text(text: str) -> str:
    cleaned = text.encode("latin-1", errors="replace").decode("latin-1")
    return cleaned.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(text: str = "Fixture document") -> bytes:
    """Return a minimal, deterministic, valid single-page PDF 1.4 document."""

    escaped = _escape_pdf_text(text)
    stream_text = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("latin-1")
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        (
            f"<< /Length {len(stream_text)} >>\nstream\n".encode("ascii")
            + stream_text
            + b"endstream"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii"))
        output.extend(body)
        output.extend(b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(output)


@lru_cache(maxsize=32)
def make_encrypted_pdf(text: str = "Fixture encrypted document") -> bytes:
    """Return a synthetic password-protected PDF that cannot be published."""

    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(io.BytesIO(make_pdf(text)))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(
        user_password="synthetic-fixture-user",  # noqa: S106 - synthetic fixture only
        owner_password="synthetic-fixture-owner",  # noqa: S106 - synthetic fixture only
    )
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()
