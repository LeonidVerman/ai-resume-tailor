"""DOCX → PDF conversion, shared by all engines so the PDF always matches the DOCX."""
from __future__ import annotations

import tempfile
from pathlib import Path


def docx_to_pdf_bytes(docx: bytes, method: str = "subprocess") -> bytes:
    """Convert DOCX bytes to PDF bytes.

    ``method`` is passed to ``tailor.docx.pdf.docx_to_pdf``: ``subprocess``
    (local LibreOffice), ``docker`` (LibreOffice image) or ``local`` (xhtml2pdf,
    lower fidelity).
    """
    from tailor.docx.pdf import docx_to_pdf

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        docx_path = Path(tmp) / "document.docx"
        docx_path.write_bytes(docx)
        docx_to_pdf(str(docx_path), method=method)
        return docx_path.with_suffix(".pdf").read_bytes()
