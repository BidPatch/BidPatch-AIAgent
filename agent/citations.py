"""Match quotations to their positions in a source block, allowing whitespace changes."""

import re
from collections.abc import Iterator


# No boundary between digits, or on either side of a separator within a
# quantity, version, amount or clock. Sentence punctuation remains legal.
_INSIDE_NUMBER = re.compile(r"(?<=\d)(?=[.,:．，：]?\d)|(?<=\d[.,:．，：])(?=\d)")
_SHARED_TEXT = re.compile(r"[^\W_]{2}|\d")


def _spans(text: str, excerpt: str) -> Iterator[tuple[int, int]]:
    quote = " ".join(excerpt.split())
    if not quote:
        return
    start = text.find(quote)
    while start != -1:
        end = start + len(quote)
        if not _INSIDE_NUMBER.match(text, start) and not _INSIDE_NUMBER.match(text, end):
            yield start, end
        start = text.find(quote, start + 1)


def contains_quote(source: str | None, excerpt: str) -> bool:
    """Require at least one occurrence that does not cut through a number."""
    return source is not None and next(_spans(" ".join(source.split()), excerpt), None) is not None


def quotes_overlap(source: str, left: str, right: str) -> bool:
    """Require a single identifiable passage with a substantive common span."""
    text = " ".join(source.split())
    start, end = 0, len(text)
    for excerpt in (left, right):
        matches = _spans(text, excerpt)
        span = next(matches, None)
        if span is None or next(matches, None) is not None:
            return False
        start = max(start, span[0])
        end = min(end, span[1])
    # Since both edges already satisfy numeric boundaries, any digit in the
    # intersection belongs to an entire number (e.g. "3" or "2.2").
    return _SHARED_TEXT.search(text[start:end]) is not None
