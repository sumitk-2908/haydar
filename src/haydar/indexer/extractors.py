"""
Text extraction module for Haydar indexer.
"""

import hashlib
import logging
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import chardet
import docx
import pypdf

from haydar.config import (
    CACHE_DIR,
    CODE_EXTENSIONS,
    IMAGE_EXTENSIONS,
    TEXT_EXTENSIONS,
)
from haydar.indexer.supervisor import supervise
from haydar.ocr import TesseractStatus, detect_tesseract

logger = logging.getLogger(__name__)

MAX_PAGES = 500
MAX_TEXT = 4 * 1024 * 1024
MAX_PIXELS = 24_000_000
OCR_SECONDS = 12


class _Parts(list[str]):
    length = 0

    def append(self, value: str) -> None:
        self.length += len(value) + 1
        if self.length > MAX_TEXT:
            raise ValueError("Expanded document exceeds the text budget")
        super().append(value)



class Disposition(Enum):
    """What happened to a file, recorded rather than inferred.

    The distinction that matters most is ``OCR_DEFERRED`` vs ``EMPTY``: an image
    Haydar could not read because OCR is unavailable is *not* an image that
    contained no text. Only the latter is finished work.
    """

    CONTENT = "content"
    EMPTY = "empty"
    UNCHANGED = "unchanged"
    UNSUPPORTED = "unsupported"
    TOO_LARGE = "too_large"
    OCR_DEFERRED = "ocr_deferred"
    TRANSIENT_ERROR = "transient_error"
    PERMANENT_ERROR = "permanent_error"


@dataclass
class ExtractedContent:
    """Dataclass holding the extracted text and associated metadata."""
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExtractionOutcome:
    """A typed extraction result: never a bare ``None`` the caller must guess at."""

    disposition: Disposition
    content: ExtractedContent | None = None
    detail: str = ""
    # Set for images so a later OCR upgrade can schedule an image-only refresh.
    ocr_engine_version: str = ""

    @property
    def text(self) -> str:
        return self.content.text if self.content is not None else ""

    @property
    def is_complete(self) -> bool:
        """Whether this outcome may be cached as finished work for this version."""
        return self.disposition in (
            Disposition.CONTENT,
            Disposition.EMPTY,
            Disposition.UNSUPPORTED,
        )


# Upper bound for the on-disk extraction cache (CACHE_DIR/*.txt). When the total
# size exceeds this, the oldest entries (by mtime) are evicted until it fits.
EXTRACTION_CACHE_MAX_BYTES = 512 * 1024 * 1024  # 512 MB


def prune_extraction_cache(max_bytes: int = EXTRACTION_CACHE_MAX_BYTES) -> int:
    """Evict oldest cached extraction files until the cache fits ``max_bytes``.

    Returns the number of bytes freed. Safe to call when the cache dir does not
    exist. Intended to run at ``init``/``reindex`` boundaries, not per-file.
    """
    if not CACHE_DIR.is_dir():
        return 0

    try:
        entries = []
        total = 0
        for path in CACHE_DIR.glob("*.txt"):
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size

        if total <= max_bytes:
            return 0

        freed = 0
        # Oldest first.
        for _mtime, size, path in sorted(entries, key=lambda e: e[0]):
            if total - freed <= max_bytes:
                break
            try:
                path.unlink()
                freed += size
            except OSError:
                continue

        if freed:
            logger.info("Pruned extraction cache: freed %d bytes", freed)
        return freed
    except Exception as e:
        logger.warning("Failed to prune extraction cache: %s", e)
        return 0

def _extract_pdf(filepath: Path) -> ExtractedContent | None:
    try:
        reader = pypdf.PdfReader(filepath)
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    return None
            except Exception:
                logger.warning(f"Failed to decrypt PDF (empty password failed): {filepath}")
                return None

        if len(reader.pages) > MAX_PAGES:
            return None
        text_parts = _Parts()
        for page in reader.pages:
            text_parts.append(page.extract_text(extraction_mode="layout") or "")

        return ExtractedContent(
            text="\n".join(text_parts),
            metadata={"page_count": len(reader.pages)}
        )
    except Exception as e:
        logger.warning(f"Failed to extract PDF {filepath}: {e}")
        return None


def _extract_docx(filepath: Path) -> ExtractedContent | None:
    try:
        with zipfile.ZipFile(filepath) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 64 << 20:
                return None
        doc = docx.Document(str(filepath))
        text_parts = _Parts()

        # Headers
        for section in doc.sections:
            for header_para in section.header.paragraphs:
                text_parts.append(header_para.text)

        # Body paragraphs
        for para in doc.paragraphs:
            text_parts.append(para.text)

        # Tables
        for table in doc.tables:
            if hasattr(table, 'iter_inner_content'):
                for content in table.iter_inner_content():
                    text_parts.append(getattr(content, 'text', ''))
            else:
                for row in table.rows:
                    for cell in row.cells:
                        text_parts.append(cell.text)

        # Footers
        for section in doc.sections:
            for footer_para in section.footer.paragraphs:
                text_parts.append(footer_para.text)

        return ExtractedContent(
            text="\n".join(t for t in text_parts if t.strip()),
            metadata={}
        )
    except Exception as e:
        logger.warning(f"Failed to extract DOCX {filepath}: {e}")
        return None


def _extract_text(filepath: Path) -> ExtractedContent | None:
    try:
        with filepath.open("rb") as stream:
            raw = stream.read(MAX_TEXT * 4 + 1)
        if len(raw) > MAX_TEXT * 4:
            return None
        sample = raw[:10240]
        result = chardet.detect(sample)
        encoding = result['encoding']
        confidence = result['confidence']

        if not encoding or confidence < 0.5:
            encoding = 'utf-8'

        text = raw.decode(encoding, errors='replace')
        return ExtractedContent(
            text=text,
            metadata={"encoding": encoding}
        )
    except Exception as e:
        logger.warning(f"Failed to extract text {filepath}: {e}")
        return None


def _extract_image(filepath: Path) -> ExtractionOutcome:
    """OCR an image, distinguishing "no OCR available" from "no text found"."""
    info = detect_tesseract()
    if info.status is not TesseractStatus.FOUND:
        logger.debug("Image OCR unavailable (%s): %s", info.status.value, filepath)
        # Deferral, not completion. This file stays eligible so a later one-click
        # OCR install can index it without a full reindex.
        return ExtractionOutcome(
            disposition=Disposition.OCR_DEFERRED,
            detail=info.status.value,
        )

    engine_version = f"tesseract-{info.version}" if info.version else "tesseract"
    try:
        import pytesseract
        from PIL import Image

        with Image.open(filepath) as image:
            if image.width * image.height > MAX_PIXELS:
                return ExtractionOutcome(Disposition.TOO_LARGE, detail="Image exceeds pixel budget")

        if info.path:
            pytesseract.pytesseract.tesseract_cmd = info.path
        text = pytesseract.image_to_string(str(filepath), lang="eng", timeout=OCR_SECONDS)
    except pytesseract.TesseractNotFoundError:
        logger.warning("Tesseract OCR engine became unavailable during extraction.")
        return ExtractionOutcome(
            disposition=Disposition.OCR_DEFERRED, detail="engine_disappeared"
        )
    except Exception as exc:
        logger.exception("Failed to extract image %s", filepath)
        return ExtractionOutcome(
            disposition=Disposition.TRANSIENT_ERROR,
            detail=str(exc)[:200],
            ocr_engine_version=engine_version,
        )

    if len(text) > MAX_TEXT:
        return ExtractionOutcome(Disposition.TOO_LARGE)
    if not text.strip():
        # OCR ran and genuinely found nothing. That is a finished result, and it
        # is tagged with the engine version so an upgrade can revisit it.
        return ExtractionOutcome(
            disposition=Disposition.EMPTY,
            content=ExtractedContent(text="", metadata={}),
            ocr_engine_version=engine_version,
        )
    return ExtractionOutcome(
        disposition=Disposition.CONTENT,
        content=ExtractedContent(text=text, metadata={"ocr": engine_version}),
        ocr_engine_version=engine_version,
    )


def file_identity(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def extraction_hash(path: Path) -> str:
    version = "extract-v2:" + path.suffix.lower()
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        info = detect_tesseract()
        version += f":eng:{info.status.value}:{info.version}:{info.path}"
    digest = hashlib.sha256(version.encode() + b"\0")
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_cache(path: Path, text: str, engine: str) -> None:
    data = text.encode()
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".extract-", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(hashlib.sha256(data).hexdigest().encode() + b"\n")
            stream.write(engine.encode() + b"\n")
            stream.write(data)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def extract(
    filepath: Path, file_hash: str | None = None, *, refresh_ocr: bool = False
) -> ExtractionOutcome:
    """Extract a file's text and report a typed disposition.

    This is the form the indexing engine uses: every outcome is explicit, so a
    caller can never confuse "OCR is not installed" with "this file is empty".

    ``refresh_ocr`` bypasses the extraction-text cache for images. The cache is
    keyed by file content, which is exactly wrong for a re-OCR: the bytes are
    unchanged, but the engine that reads them is new, so a cache hit would
    return the old engine's text and leave the image eligible forever.
    """
    ext = filepath.suffix.lower()
    is_image = ext in IMAGE_EXTENSIONS

    cache_path = None
    before = file_identity(filepath) if file_hash else None
    if file_hash and re.fullmatch("[0-9a-f]{64}", file_hash):
        cache_path = CACHE_DIR / f"{file_hash}.txt"
        if cache_path.exists() and not (refresh_ocr and is_image):
            try:
                if cache_path.stat().st_size > 4 * MAX_TEXT + 1024:
                    raise ValueError("Oversized cached text")
                checksum, engine, data = cache_path.read_bytes().split(b"\n", 2)
                text = data.decode()
                if hashlib.sha256(data).hexdigest().encode() == checksum and len(text) <= MAX_TEXT:
                    return ExtractionOutcome(
                        disposition=Disposition.CONTENT,
                        content=ExtractedContent(text=text, metadata={"cached": True}),
                        ocr_engine_version=engine.decode(),
                    )
            except (OSError, ValueError):
                logger.debug("Ignoring unreadable extraction cache for %s", filepath)

    if is_image or ext in {".pdf", ".docx"}:
        try:
            if is_image:
                outcome = supervise(_extract_image, filepath)
            else:
                parser = _extract_pdf if ext == ".pdf" else _extract_docx
                outcome = _wrap(supervise(parser, filepath))
        except (OSError, RuntimeError, ValueError) as exc:
            return ExtractionOutcome(Disposition.TRANSIENT_ERROR, detail=str(exc))
    elif ext in TEXT_EXTENSIONS or ext in CODE_EXTENSIONS:
        outcome = _wrap(_extract_text(filepath))
    else:
        logger.debug("Unsupported extension %s for %s", ext, filepath)
        return ExtractionOutcome(disposition=Disposition.UNSUPPORTED)

    if outcome.disposition is Disposition.CONTENT and cache_path is not None:
        try:
            if before == file_identity(filepath) and extraction_hash(filepath) == file_hash:
                _write_cache(cache_path, outcome.text, outcome.ocr_engine_version or "")
        except OSError as e:
            # A cache miss next run is cheap; failing the file would not be.
            logger.warning("Failed to write extraction cache for %s: %s", filepath, e)

    return outcome


def _wrap(result: ExtractedContent | None) -> ExtractionOutcome:
    """Adapt a legacy ``None``-on-failure extractor to a typed outcome."""
    if result is None:
        return ExtractionOutcome(disposition=Disposition.PERMANENT_ERROR)
    if len(result.text) > MAX_TEXT:
        return ExtractionOutcome(Disposition.TOO_LARGE)
    if not result.text.strip():
        return ExtractionOutcome(disposition=Disposition.EMPTY, content=result)
    return ExtractionOutcome(disposition=Disposition.CONTENT, content=result)


def extract_text(filepath: Path, file_hash: str | None = None) -> ExtractedContent | None:
    """Dispatch text extraction based on file extension.

    Compatibility wrapper around :func:`extract` for callers that only need the
    content. Prefer :func:`extract` in new code: this signature cannot express
    the difference between a deferral and an empty file.
    """
    outcome = extract(filepath, file_hash=file_hash)
    return outcome.content
