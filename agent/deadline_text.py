"""Parse explicit filing times consistently in notices and submitted evidence."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .citations import contains_quote
from .notice_loader import SEOUL_TIME


_SUBJECTS = {
    "proposal": r"(?:기술\s*)?제안서",
    "price": r"가격\s*(?:입찰(?:서)?|투찰)",
    "joint": r"(?:공동\s*수급(?:\s*표준)?\s*)?협정서",
    "documents": r"(?:입찰|제출)\s*서류",
}
_SUBJECT = "|".join(f"(?P<{kind}>{pattern})" for kind, pattern in _SUBJECTS.items())
_SUBJECT_PATTERN = re.compile(_SUBJECT)
# A labelled column may follow another filing in the same row. Don't attach
# an unlabelled date to an earlier heading across unrelated lines or files.
_LABEL = re.compile(
    rf"(?<![가-힣a-zA-Z])(?:(?:{_SUBJECT})\s*(?:\|\s*)?)?"
    r"(?:(?:제출|접수)\s*(?:마감\s*(?:일시|일|기한)?|기한|기간|일시)?|마감\s*(?:일시|일|기한)?|기한)"
    r"\s*(?:은|는|[:：|])?\s*(?=\d|$)"
)
_CLOCK = (
    r"(?:(?P<period>오전|오후)\s*)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2}))?"
    r"|\s*시(?:\s*(?P<minutes_ko>\d{1,2})\s*분)?(?:\s*(?P<seconds_ko>\d{1,2})\s*초)?)"
    r"(?:\s*(?P<offset>Z|[+-]\d{2}:[0-5]\d))?"
)
_TIME_ONLY = re.compile(_CLOCK)
_DATE_TIME = re.compile(
    r"(?:(?P<year>\d{4})\s*(?:[./-]|년)\s*)?"
    r"(?P<month>\d{1,2})\s*(?:[./-]|월)\s*(?P<day>\d{1,2})\s*(?:일|\.)?"
    rf"(?:\s*\([월화수목금토일](?:요일)?\))?(?:\s*[,T|]?\s*{_CLOCK})?"
)
_RANGE = re.compile(r"\s*(?:[~∼～]|부터)\s*")
_END_NOTE = re.compile(
    r"(?:까지[가-힣 ]*|입니다|임|[,;]\s*방법\s*[:：][가-힣 ]+)?"
    r"\s*(?:[\[(][가-힣 ·]+(?:\d+층)?[\])])?\.?$"
)
_DATED_CLOCK = re.compile(r"^\d{4}\s*[년./-].*?\d\s*[:시]")


@dataclass(frozen=True)
class FilingDate:
    subject: str | None
    location: str
    field_text: str
    literal: str
    # A bare date does not imply midnight. None means an explicit but invalid clock.
    value: datetime | date | None


def filing_subjects(title: str, document_names: list[str]) -> set[str]:
    """Use the item label first. Supporting documents may have other deadlines."""
    return {m.lastgroup for m in _SUBJECT_PATTERN.finditer(title)} or {
        m.lastgroup for name in document_names for m in _SUBJECT_PATTERN.finditer(name)
    }


def _timestamp(day: re.Match, clock: re.Match, year: str) -> datetime:
    hour = int(clock["hour"] or 0)
    if clock["period"]:
        if not 1 <= hour <= 12:
            raise ValueError("오전·오후 표기의 시각을 확인해 주세요.")
        hour = hour % 12 + (12 if clock["period"] == "오후" else 0)
    minute = int(clock["minute"] or clock["minutes_ko"] or 0)
    second = int(clock["second"] or clock["seconds_ko"] or 0)
    zone = SEOUL_TIME
    offset = clock["offset"]
    if offset == "Z":
        zone = timezone.utc
    elif offset:
        delta = timedelta(hours=int(offset[1:3]), minutes=int(offset[4:]))
        zone = timezone(delta if offset[0] == "+" else -delta)
    return datetime(int(year), int(day["month"]), int(day["day"]), hour, minute, second,
                    tzinfo=zone).astimezone(SEOUL_TIME)


def _parse_end(text: str) -> tuple[datetime | date, str] | None:
    """Resolve a full value or the end of one interval, retaining literal evidence."""
    parts = [_END_NOTE.sub("", part.strip()).rstrip() for part in _RANGE.split(text)]
    if len(parts) > 2:
        return None
    start = _DATE_TIME.fullmatch(parts[0]) if len(parts) == 2 else None
    if len(parts) == 2 and start is None:
        return None
    day = clock = _DATE_TIME.fullmatch(parts[-1])
    literal = parts[-1]
    if not day and start and start["hour"]:
        day, clock = start, _TIME_ONLY.fullmatch(parts[-1])
        literal = _END_NOTE.sub("", text).rstrip()
    if not day or not clock:
        return None
    year = day["year"] or (start["year"] if start else None)
    if not year:
        return None
    try:
        end = _timestamp(day, clock, year)
        if start and _timestamp(start, start, start["year"] or year) > end:
            return None
    except (ValueError, OverflowError):
        return None
    return (end if clock["hour"] else end.date()), literal


def cites_time(quote: str, literal: str) -> bool:
    """Allow a full endpoint or an unambiguous month/day + time excerpt."""
    if contains_quote(quote, literal):
        return True
    match = _DATE_TIME.fullmatch(quote)
    return bool(match and match["hour"] and literal.endswith(quote) and contains_quote(literal, quote))


def filing_dates(blocks: Iterable[tuple[str, str]]) -> Iterator[FilingDate]:
    """Yield dates per labelled field, in document order. Use one call per file."""
    pending = None
    for location, text in blocks:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            labels = list(_LABEL.finditer(line))
            fields = []
            for index, label in enumerate(labels):
                stop = labels[index + 1].start() if index + 1 < len(labels) else len(line)
                subject = label.lastgroup or (pending if index == 0 else None)
                fields.append((subject, line[label.end():stop]))
            if not labels and pending is not None:
                fields.append((pending, line))
            pending = None
            for subject, raw in fields:
                # The next table column may be the time paired with a date.
                # Keep the original separator in the literal for evidence checks.
                cells = raw.split("|", 2)
                day = _DATE_TIME.fullmatch(cells[0].strip())
                if len(cells) > 1 and day and not day["hour"] and _TIME_ONLY.match(cells[1].strip()):
                    raw = "|".join(cells[:2])
                else:
                    raw = cells[0]
                raw = raw.strip().rstrip(";,·/").strip()
                if not raw:
                    pending = subject
                    continue
                parsed = _parse_end(raw)
                if parsed:
                    value, literal = parsed
                    yield FilingDate(subject, location, raw, literal, value)
                elif _DATED_CLOCK.match(raw):
                    yield FilingDate(subject, location, raw, raw, None)
