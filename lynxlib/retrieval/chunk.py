"""Heading-aware Markdown chunking.

Each chunk stays under its section heading and carries the heading path ("Admissions", "Fees").
Within a section, paragraphs (and whole tables) are packed together up to the size limit; a block
that is still too big is split by lines, then by words. Short sibling sections (a list of
departments, say) are merged under their parent heading while they fit. Plain text works too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")  # [text](url) -> text, in headings
MAX_HEADING_CHARS = 150
IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")  # images keep only their alt text: the URL is noise


@dataclass(frozen=True)
class TextChunk:
    text: str
    headings: tuple[str, ...]
    tokens: int


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)  # ~4 characters per token for English; only a size guide


def _split(block: str, limit: int) -> list[str]:
    """A block cut into pieces under limit tokens: by lines, then by words for a giant line."""
    if _tokens(block) <= limit:
        return [block]
    if "\n" in block:
        return _pack(block.split("\n"), limit, "\n")
    words, size = block.split(), limit * 4
    pieces: list[str] = []
    current = ""
    for word in words:
        if current and len(current) + len(word) + 1 > size:
            pieces.append(current)
            current = word
        else:
            current = f"{current} {word}" if current else word
    return [*pieces, current] if current else pieces


def _pack(blocks: list[str], limit: int, sep: str = "\n\n") -> list[str]:
    pieces: list[str] = []
    current = ""
    for block in blocks:
        for part in _split(block, limit):
            if current and _tokens(current + sep + part) > limit:
                pieces.append(current)
                current = part
            else:
                current = current + sep + part if current else part
    return [*pieces, current] if current else pieces


def _merge_peers(chunks: list[TextChunk], limit: int) -> list[TextChunk]:
    """Join consecutive small chunks of sibling sections.

    The merged chunk keeps the parent path and each section's own heading as its first line, so
    nothing is lost.
    """
    # Each group: the parent path, the text led by each section's heading, the original chunks.
    groups: list[tuple[tuple[str, ...], list[str], list[TextChunk]]] = []
    for chunk in chunks:
        parent, own = chunk.headings[:-1], "\n".join([*chunk.headings[-1:], chunk.text])
        if groups and chunk.headings:
            prev_parent, texts, members = groups[-1]
            if (
                members[0].headings
                and prev_parent == parent
                and _tokens("\n\n".join([*texts, own])) <= limit
            ):
                texts.append(own)
                members.append(chunk)
                continue
        groups.append((parent, [own], [chunk]))
    merged: list[TextChunk] = []
    for parent, texts, members in groups:
        text = "\n\n".join(texts)
        merged.append(members[0] if len(members) == 1 else TextChunk(text, parent, _tokens(text)))
    return merged


def chunk_text(text: str, *, max_tokens: int = 512) -> list[TextChunk]:
    """Cut Markdown or plain text into chunks of about `max_tokens` tokens at most."""
    chunks: list[TextChunk] = []
    path: list[tuple[int, str]] = []  # (level, heading)
    lines: list[str] = []

    def flush() -> None:
        blocks = [b.strip() for b in "\n".join(lines).split("\n\n") if b.strip()]
        headings = tuple(h for _, h in path)
        chunks.extend(TextChunk(t, headings, _tokens(t)) for t in _pack(blocks, max_tokens))
        lines.clear()

    for line in IMAGE.sub(r"\1", text).splitlines():
        match = HEADING.match(line)
        # Some pages wrap whole paragraphs in <h4>; that is body text, not a section title.
        if match and len(match.group(2)) <= MAX_HEADING_CHARS:
            flush()
            level = len(match.group(1))
            title = LINK.sub(r"\1", match.group(2)).strip()
            path = [(lvl, h) for lvl, h in path if lvl < level] + [(level, title)]
        else:
            lines.append(line)
    flush()
    return _merge_peers(chunks, max_tokens)
