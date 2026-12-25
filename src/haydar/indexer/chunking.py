"""Window the original decoded string using the embedding model's tokenizer."""

import re
from collections.abc import Callable

Offsets = Callable[[str], list[tuple[int, int]]]


def windows(
    text: str,
    chunk_size: int,
    overlap: int,
    offsets: Offsets | None = None,
    *,
    stop=lambda: False,
) -> list[dict]:
    size = chunk_size
    if type(size) is not int or type(overlap) is not int or not 0 <= overlap < size:
        raise ValueError(
            "chunk_overlap must be nonnegative and smaller than chunk_size"
        )
    chunks = []
    base = 0
    total_bytes = 0
    while base < len(text):
        # Limit tokenizer memory even on minified code or a single enormous word.
        if stop():
            raise InterruptedError("Chunking stopped")
        block = text[base : base + 16384]
        spans = (
            offsets(block)
            if offsets
            else [m.span() for m in re.finditer(r"\S+", block)]
        )
        i = 0
        while i < len(spans):
            if stop():
                raise InterruptedError("Chunking stopped")
            j = min(i + size, len(spans))
            start = spans[i][0]
            end = spans[j - 1][1]
            # A continuation piece can tokenize differently at a new boundary.
            if offsets and i:
                while (extra := len(offsets(block[start:end])) - size) > 0:
                    j -= extra
                    if j <= i:
                        raise ValueError("Token budget cannot fit a single span")
                    end = spans[j - 1][1]
            total_bytes += len(block[start:end].encode())
            if len(chunks) >= 16384 or total_bytes > 32 << 20:
                raise ValueError("Document exceeds the chunk budget")
            chunks.append(
                dict(
                    text=block[start:end], start_char=base + start, end_char=base + end
                )
            )
            if j == len(spans):
                break
            i = max(i + 1, j - overlap)
            while i < j and spans[i][0] == start:
                i += 1
        # Repeat the last partial window across block boundaries.
        advance = len(block)
        if base + advance < len(text) and spans:
            resume = spans[max(0, len(spans) - overlap)][0] if overlap else len(block)
            if resume >= len(block) // 2:
                advance = resume
        base += advance
    return chunks
