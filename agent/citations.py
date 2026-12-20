"""Match quotations to their positions in a source block, allowing whitespace changes."""

import re
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .analysis import DocumentBlock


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


def number_boundary(text: str, offset: int) -> bool:
    return _INSIDE_NUMBER.match(text, offset) is None


def contains_quote(source: str | None, excerpt: str, block: "DocumentBlock | None" = None) -> bool:
    """Only the delivered slice is quotable, but its edges belong to the original."""
    if source is None or (block is not None and source != block.text):
        return False
    text = " ".join(source.split())
    if block is None or (block.start_offset == 0 and block.end_offset == len(block.original_text)):
        return next(_spans(text, excerpt), None) is not None
    # A separator at the very edge of the slice may be part of a number.
    # Include the two-character lookaround on either side, never in the search.
    left = block.start_offset + len(source) - len(source.lstrip())
    right = block.start_offset + len(source.rstrip())
    before = block.original_text[max(0, left - 2):left]
    context = before + text + block.original_text[right:right + 2]
    return any(number_boundary(context, len(before) + start) and number_boundary(context, len(before) + end)
               for start, end in _spans(text, excerpt))


def remap_previous_location(
    blocks: Iterable["DocumentBlock"], location: str, excerpt: str,
) -> str | None:
    """For known older HWP data only, scoped by caller to one verified original."""
    candidates = [b for b in blocks if (b.previous_locator or b.locator) == location]
    if len(candidates) != 1:
        return None
    block, = candidates
    return block.locator if contains_quote(block.text, excerpt, block) else None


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
