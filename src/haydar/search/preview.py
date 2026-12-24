"""Bounded, read-only text previews for search results."""

from pathlib import Path

from haydar.config import DOCUMENT_EXTENSIONS

_TEXT_LIMIT = 128 * 1024
_DOCUMENT_LIMIT = 20 * 1024 * 1024


def load_text_preview(path: Path) -> tuple[str, str]:
    """Return a display status and plain text, leaving file errors to the caller.

    Limit raw text by bytes and extracted PDF/DOCX text by characters.
    Keyword results can include text files outside the indexer's extension list.
    """
    if path.suffix.lower() in DOCUMENT_EXTENSIONS:
        if path.stat().st_size > _DOCUMENT_LIMIT:
            return "Document exceeds the 20 MB preview limit.", ""
        from haydar.indexer.extractors import extract_text

        content = extract_text(path)
        if not content or not content.text.strip():
            return "No readable text in this document.", ""
        text = content.text
        truncated = len(text) > _TEXT_LIMIT
    else:
        with path.open("rb") as stream:
            raw = stream.read(_TEXT_LIMIT + 1)
        truncated = len(raw) > _TEXT_LIMIT
        raw = raw[:_TEXT_LIMIT]
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            import chardet

            encoding = chardet.detect(raw[:10240])["encoding"] or "utf-8"
            text = raw.decode(encoding, errors="replace")
        if "\x00" in text:
            return "Binary file. Text preview unavailable.", ""
        if not text.strip():
            return "This file contains no visible text.", ""
    return ("Partial text preview" if truncated else "Text preview"), text[:_TEXT_LIMIT]
