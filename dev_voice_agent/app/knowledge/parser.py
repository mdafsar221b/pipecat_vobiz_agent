"""Multi-format document parser (PDF + OCR, DOCX, DOC, TXT, MD, CSV, XLSX) and smart chunker."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from loguru import logger

SUPPORTED_KNOWLEDGE_EXTENSIONS = frozenset({".pdf", ".docx", ".doc", ".txt", ".md", ".csv", ".xlsx"})


@dataclass
class ExtractedPage:
    page_number: int | None
    text: str


@dataclass
class ParsedDocumentResult:
    pages: list[ExtractedPage]
    ocr_used: bool = False
    full_text: str = ""


def clean_extracted_text(text: str) -> str:
    """Normalize whitespace, line breaks, and control artifacts cleanly."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", " ")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def infer_project_and_category(filename: str, text: str) -> tuple[str, str]:
    """Infer likely Swargaseema project name and document category from filename + text."""
    haystack = f"{filename} {text[:2500]}".lower()
    if "thota" in haystack or "bangla" in haystack:
        project = "Thota Bangla"
    elif "ameya" in haystack:
        project = "Ameya"
    elif "vibhava" in haystack or "shadnagar" in haystack:
        project = "Vibhava"
    else:
        project = "Swargaseema General"

    if any(k in haystack for k in ("price", "rate", "sq yard", "cost", "payment", "tariff", "booking amount")):
        cat = "pricing"
    elif any(k in haystack for k in ("rera", "muda", "dtcp", "approval", "legal", "loan", "icici")):
        cat = "approvals"
    elif any(k in haystack for k in ("park", "clubhouse", "resort", "amenit", "bt road", "water", "infrastructure")):
        cat = "amenities"
    elif any(k in haystack for k in ("construction", "sft", "slab", "pankullu", "thota bangla")):
        cat = "construction"
    elif any(k in haystack for k in ("faq", "question", "answer")):
        cat = "faq"
    elif any(k in haystack for k in ("brochure", "layout", "master plan", "venture")):
        cat = "brochure"
    else:
        cat = "general"

    return project, cat


def _ocr_image_bytes(image_bytes: bytes, *, gemini_api_key: str = "") -> str:
    """Extract text from a rendered page PNG via Gemini Vision OCR when key is configured, else pytesseract."""
    if gemini_api_key and not gemini_api_key.startswith(("your_", "replace_")):
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=gemini_api_key)
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type="image/png"),
                    "Extract all readable text verbatim from this real-estate document image. Preserve tables and numbers accurately.",
                ],
            )
            return (resp.text or "").strip()
        except Exception as exc:
            logger.debug(f"Gemini Vision OCR skipped: {exc}")

    try:
        import pytesseract
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes))
        return (pytesseract.image_to_string(img) or "").strip()
    except Exception:
        return ""


def parse_document_bytes(
    *,
    filename: str,
    content: bytes,
    gemini_api_key: str = "",
    ocr_fn: Callable[[bytes], str] | None = None,
) -> ParsedDocumentResult:
    """Extract cleaned pages from PDF, DOCX, DOC, TXT, MD, CSV, or XLSX bytes."""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_KNOWLEDGE_EXTENSIONS:
        raise ValueError(
            f"Unsupported document extension '{ext}'. Supported: {sorted(SUPPORTED_KNOWLEDGE_EXTENSIONS)}"
        )

    pages: list[ExtractedPage] = []
    ocr_used = False

    if ext == ".pdf":
        fitz_mod = None
        try:
            import fitz as _fitz  # type: ignore[import-untyped]
            if hasattr(_fitz, "open"):
                fitz_mod = _fitz
        except Exception:
            fitz_mod = None

        if fitz_mod is not None:
            doc = fitz_mod.open(stream=content, filetype="pdf")
            try:
                for idx, page in enumerate(doc, start=1):
                    txt = clean_extracted_text(page.get_text("text") or "")
                    if len(txt) < 25 and (page.get_images(full=False) or len(txt) == 0):
                        pix = page.get_pixmap(dpi=150)
                        img_bytes = pix.tobytes("png")
                        ocr_txt = (
                            ocr_fn(img_bytes)
                            if ocr_fn is not None
                            else _ocr_image_bytes(img_bytes, gemini_api_key=gemini_api_key)
                        )
                        if ocr_txt:
                            txt = clean_extracted_text(ocr_txt)
                            ocr_used = True
                    if txt:
                        pages.append(ExtractedPage(page_number=idx, text=txt))
            finally:
                doc.close()
        else:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(content))
            for idx, page in enumerate(reader.pages, start=1):
                txt = clean_extracted_text(page.extract_text() or "")
                if len(txt) < 25:
                    ocr_txt = ""
                    # Check embedded images on the page first; fall back to full page bytes for OCR hook
                    img_payload = b""
                    try:
                        imgs = list(getattr(page, "images", []) or [])
                        if imgs:
                            img_payload = bytes(imgs[0].data)
                    except Exception:
                        img_payload = b""
                    if ocr_fn is not None:
                        ocr_txt = ocr_fn(img_payload or content)
                    elif gemini_api_key and not gemini_api_key.startswith(("your_", "replace_")):
                        if img_payload:
                            ocr_txt = _ocr_image_bytes(img_payload, gemini_api_key=gemini_api_key)
                        else:
                            try:
                                from google import genai
                                from google.genai import types

                                client = genai.Client(api_key=gemini_api_key)
                                resp = client.models.generate_content(
                                    model="gemini-2.5-flash",
                                    contents=[
                                        types.Part.from_bytes(data=content, mime_type="application/pdf"),
                                        f"Extract readable text from page {idx} verbatim.",
                                    ],
                                )
                                ocr_txt = (resp.text or "").strip()
                            except Exception:
                                ocr_txt = ""
                    if ocr_txt:
                        txt = clean_extracted_text(ocr_txt)
                        ocr_used = True
                if txt:
                    pages.append(ExtractedPage(page_number=idx, text=txt))

    elif ext == ".docx":
        import docx

        d = docx.Document(io.BytesIO(content))
        parts: list[str] = []
        for para in d.paragraphs:
            t = para.text.strip()
            if t:
                parts.append(t)
        for tbl in d.tables:
            for row in tbl.rows:
                cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        combined = clean_extracted_text("\n".join(parts))
        if combined:
            pages.append(ExtractedPage(page_number=1, text=combined))

    elif ext == ".doc":
        # Try clean UTF-8/UTF-16 decoding first, then readable ASCII/Unicode runs for legacy .doc binaries
        decoded = ""
        for enc in ("utf-8", "utf-16-le", "latin-1"):
            try:
                candidate = content.decode(enc, errors="ignore")
                runs = re.findall(r"[A-Za-z0-9\u0900-\u097F\u0C00-\u0C7F][^\x00-\x08\x0b\x0c\x0e-\x1f]{4,}", candidate)
                if runs:
                    joined = clean_extracted_text("\n".join(runs))
                    if len(joined) > len(decoded):
                        decoded = joined
            except Exception:
                continue
        if decoded:
            pages.append(ExtractedPage(page_number=1, text=decoded))

    elif ext in (".txt", ".md"):
        text = ""
        for enc in ("utf-8", "utf-8-sig", "latin-1"):
            try:
                text = content.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        cleaned = clean_extracted_text(text)
        if cleaned:
            pages.append(ExtractedPage(page_number=1, text=cleaned))

    elif ext == ".csv":
        text = content.decode("utf-8-sig", errors="replace")
        reader = list(csv.reader(io.StringIO(text)))
        if reader:
            headers = [h.strip() for h in reader[0]]
            lines: list[str] = []
            for r_idx, row in enumerate(reader[1:], start=1):
                pairs = [
                    f"{headers[i] if i < len(headers) and headers[i] else f'col_{i+1}'}: {val.strip()}"
                    for i, val in enumerate(row)
                    if val and val.strip()
                ]
                if pairs:
                    lines.append(f"Row {r_idx}: " + " | ".join(pairs))
            if not lines and headers:
                lines.append(" | ".join(headers))
            cleaned = clean_extracted_text("\n".join(lines))
            if cleaned:
                pages.append(ExtractedPage(page_number=1, text=cleaned))

    elif ext == ".xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        try:
            for s_idx, sheet_name in enumerate(wb.sheetnames, start=1):
                ws = wb[sheet_name]
                rows_iter = list(ws.iter_rows(values_only=True))
                if not rows_iter:
                    continue
                headers = [str(c).strip() if c is not None else "" for c in rows_iter[0]]
                lines = [f"[Sheet: {sheet_name}]"]
                for r_idx, row in enumerate(rows_iter[1:], start=1):
                    pairs = [
                        f"{headers[i] if i < len(headers) and headers[i] else f'col_{i+1}'}: {str(val).strip()}"
                        for i, val in enumerate(row)
                        if val is not None and str(val).strip()
                    ]
                    if pairs:
                        lines.append(f"Row {r_idx}: " + " | ".join(pairs))
                cleaned = clean_extracted_text("\n".join(lines))
                if cleaned:
                    pages.append(ExtractedPage(page_number=s_idx, text=cleaned))
        finally:
            wb.close()

    full_text = "\n\n".join(p.text for p in pages if p.text).strip()
    return ParsedDocumentResult(pages=pages, ocr_used=ocr_used, full_text=full_text)


def chunk_pages(
    pages: list[ExtractedPage],
    *,
    chunk_size: int = 650,
    chunk_overlap: int = 100,
) -> list[tuple[int | None, str]]:
    """Split extracted pages into overlapping semantic chunks respecting paragraph/sentence bounds."""
    out: list[tuple[int | None, str]] = []
    safe_size = max(150, chunk_size)
    safe_overlap = max(0, min(chunk_overlap, safe_size // 2))

    for page in pages:
        text = page.text.strip()
        if not text:
            continue
        if len(text) <= safe_size:
            out.append((page.page_number, text))
            continue

        paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
        buf = ""
        for para in paragraphs:
            if len(buf) + len(para) + 2 <= safe_size:
                buf = f"{buf}\n\n{para}".strip() if buf else para
                continue

            if buf:
                out.append((page.page_number, buf))
                tail = buf[-safe_overlap:] if safe_overlap > 0 else ""
                buf = f"{tail}\n{para}".strip() if tail else para
            else:
                buf = para

            while len(buf) > safe_size:
                split_at = buf.rfind(" ", 0, safe_size)
                if split_at < safe_size // 2:
                    split_at = safe_size
                piece = buf[:split_at].strip()
                if piece:
                    out.append((page.page_number, piece))
                rem_start = max(0, split_at - safe_overlap)
                buf = buf[rem_start:].strip()
                if len(buf) <= split_at:
                    # Guarantee forward progress
                    buf = buf[split_at:].strip()

        if buf:
            out.append((page.page_number, buf))

    return out
