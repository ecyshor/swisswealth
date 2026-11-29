"""Small helpers shared by the PDF importers: Swiss number/date parsing, text extraction, optional OCR."""

from __future__ import annotations

import io
import re
import shutil
import subprocess
from datetime import date
from decimal import Decimal, InvalidOperation

# 1'234.56  1’234.56  1 234.56  -1'234.56  +0.12  1'234.56-
MONEY = r"[-+]?\d[\d'’‘`´]*(?:\.\d+)?-?"
_APOS = "'’‘`´   "
_DATE_RE = re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})")


def parse_money(s: str) -> Decimal:
    t = s.strip()
    neg = t.endswith("-") or t.startswith("-")
    t = t.strip("+-")
    for ch in _APOS:
        t = t.replace(ch, "")
    try:
        v = Decimal(t)
    except InvalidOperation as e:
        raise ValueError(f"not a number: {s!r}") from e
    return -v if neg else v


def parse_date(s: str) -> date:
    m = _DATE_RE.search(s)
    if not m:
        raise ValueError(f"not a date: {s!r}")
    d, mo, y = (int(x) for x in m.groups())
    return date(y, mo, d)


def is_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-"


def pdf_pages(data: bytes, max_pages: int | None = None) -> list[str]:
    """Text of each page (text layer only)."""
    import pdfplumber

    out: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for i, page in enumerate(pdf.pages):
            if max_pages is not None and i >= max_pages:
                break
            out.append(page.extract_text() or "")
    return out


def ocr_pages(data: bytes, langs: str = "eng+deu+fra") -> list[str]:
    """OCR each page with the `tesseract` binary (scanned PDFs). Raises RuntimeError if it is not installed."""
    exe = shutil.which("tesseract")
    if exe is None:
        raise RuntimeError("this PDF is a scan without a text layer and 'tesseract' (OCR) is not installed")
    import pdfplumber

    out: list[str] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            buf = io.BytesIO()
            page.to_image(resolution=300).original.save(buf, "PNG")
            r = subprocess.run([exe, "stdin", "stdout", "-l", langs, "--psm", "6"], input=buf.getvalue(),
                               capture_output=True, timeout=120, check=False)
            if r.returncode != 0:
                raise RuntimeError("tesseract failed: " + r.stderr.decode(errors="replace")[:200])
            out.append(r.stdout.decode("utf-8", errors="replace"))
    return out


def text_or_ocr_pages(data: bytes) -> tuple[list[str], bool]:
    """(pages, used_ocr). Falls back to OCR when the PDF has no text layer."""
    pages = pdf_pages(data)
    if any(p.strip() for p in pages):
        return pages, False
    return ocr_pages(data), True
