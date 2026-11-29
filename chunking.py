"""Split Markdown into bounded excerpts."""

import re


HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def chunk_markdown(markdown: str, limit: int = 1600) -> list[tuple[str, str]]:
    """Split on ATX headings and paragraph breaks outside fenced code."""
    if limit < 1:
        raise ValueError("Chunk size must be positive.")
    chunks = []
    heading = ""
    fence = ""
    lines: list[str] = []
    paragraph_breaks = []

    def flush():
        body = "\n".join(lines).strip("\n")
        start = 0
        while len(body) - start > limit:
            end = start + limit
            lower = start + limit // 2
            split = next((p for p in reversed(paragraph_breaks) if lower < p <= end), -1)
            if split < 0:
                split = max(body.rfind("\n", lower, end), body.rfind(" ", lower, end))
            split = split if split > start else end
            part = body[start:split].strip("\n")
            if part.strip():
                chunks.append((heading, part))
            start = split
            while start < len(body) and body[start] == "\n":
                start += 1
        if body[start:].strip():
            chunks.append((heading, body[start:]))
        lines.clear()
        paragraph_breaks.clear()

    offset = 0
    for line in markdown.splitlines():
        marker = FENCE.match(line)
        section = HEADING.match(line) if not fence else None
        if section:
            flush()
            heading = section[1][:200]
            offset = 0
            continue
        if marker:
            token, rest = marker.groups()
            if not fence:
                fence = token
            elif token.startswith(fence) and not rest.strip():
                fence = ""
        if not fence and not line.strip() and lines:
            paragraph_breaks.append(offset - 1)
        if line or lines:
            lines.append(line)
            offset += len(line) + 1
    flush()
    return chunks
