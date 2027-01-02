"""
Text per page from a PDF (ADR 0052): pdfplumber, which lays characters out
by position, so a table's row (a control, its test, the result) reads as
one line, where a reader that follows the content stream can give the
table column by column. pypdf only tells an encrypted file apart. No OCR:
scanned PDFs have no text.
"""

import io
import re

import pdfplumber
from pypdf import PdfReader

PDF_MAGIC = b"%PDF-"


class DocumentTextError(ValueError):
    """The file can't be read as a PDF with text in it."""


def is_pdf(data: bytes) -> bool:
    # The header may follow a little junk; readers accept it in the first 1 KiB
    return PDF_MAGIC in data[:1024]


def extract_pages(data: bytes) -> list[str]:
    """One string per page, whitespace tidied. Raises DocumentTextError."""
    try:
        if PdfReader(io.BytesIO(data)).is_encrypted:
            raise DocumentTextError("the PDF is password-protected")
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            pages = []
            for page in pdf.pages:
                pages.append(_tidy(page.extract_text() or ""))
                page.close()  # frees the page's parsed objects as it goes
    except DocumentTextError:
        raise
    except Exception as e:  # pypdf and pdfminer raise many types for a broken file
        raise DocumentTextError(
            f"the PDF could not be read ({type(e).__name__})"
        ) from e
    if not any(pages):
        raise DocumentTextError(
            "the PDF has no extractable text (scanned PDFs need OCR, not supported yet)"
        )
    return pages


def _tidy(text: str) -> str:
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)
