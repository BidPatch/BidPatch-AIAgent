"""Read explicit filing windows in document order, without inventing a time for a date."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone

from .citations import contains_quote
from .notice_loader import SEOUL_TIME


_SUBJECTS = {
    "price": r"(?:가격\s*(?:입찰(?:서)?|투찰|제안서)|전자\s*(?:입찰(?!특별)|투찰))",
    "proposal": r"(?:기술\s*)?제안서",
    "joint": r"(?:공동\s*수급(?:\s*표준)?\s*)?협정서",
    "registration": r"(?:(?:입찰\s*)?참가\s*)?자격\s*등록",
    "documents": r"(?:입찰|제출)\s*서류",
}
_SUBJECT_PATTERN = re.compile("|".join(f"(?P<{k}>{v})" for k, v in _SUBJECTS.items()))
_ELECTRONIC = re.compile(r"전자|나라장터|G2B|온라인", re.I)
_VISIT = re.compile(r"방문|현장\s*(?:제출|접수)")
_MANUAL = re.compile(r"수기|서면|밀봉")
# Restrict the text *between* the last subject and a timestamp. Evaluation,
# opening, and registration start times cannot serve as submission deadlines.
_END_LABEL = re.compile(
    r"(?:제출|접수|마감|기한|기간|등록|입찰|투찰|일시|종료|시한|기일|방법|전자|방문|온라인|수기|"
    r"나라장터|G2B|가격|직접|및|은|는|일|[·.\-:：()\[\]|])*$"
)
_OTHER_ROLE = re.compile(r"개시|시작|개찰|평가|심사|설명회|계약기간|사업기간")
_CLOCK = (
    r"(?:(?P<period>오전|오후)\s*)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2})(?::(?P<second>\d{2}))?"
    r"|\s*시(?:\s*(?P<minutes_ko>\d{1,2})\s*분)?(?:\s*(?P<seconds_ko>\d{1,2})\s*초)?)"
    r"(?:\s*(?P<offset>Z|UTC|KST|[+-]\d{2}:[0-5]\d))?"
)
_TIME_ONLY = re.compile(_CLOCK)
_DATE_TIME = re.compile(
    r"(?<![\d./-])(?:(?P<year>\d{4})\s*(?:[./-]|년)\s*)?"
    r"(?P<month>\d{1,2})\s*(?:[./-]|월)\s*(?P<day>\d{1,2})(?!\d)"
    r"(?:\s*(?:일|\.))?(?:\s*\(\s*[월화수목금토일](?:요일)?\s*\))?"
    rf"(?:\s*[,T|]?\s*{_CLOCK})?"
)
_RANGE = re.compile(r"\s*(?:\(\s*(?:개시|시작)\s*\)\s*)?(?:[~∼～]|부터|\s-\s)\s*")
_BAD_TIME = re.compile(r"(?:\d|:\d|\s*[+-]\d\d:|[T ]\d+:)")
_SECTION = re.compile(r"^(.*?)(?:\s*본문)?\s*문단\s*\d+|^(.*?)\s*\d+행")


@dataclass(frozen=True)
class FilingDate:
    subject: str | None
    location: str
    field_text: str
    literal: str
    # None means an invalid clock. A date has no associated clock.
    value: datetime | date | None
    start_at: datetime | date | None = None
    channel: str = "unspecified"
    scope_location: str | None = None
    heading: str = ""
    precision: str = "minute"
    # Offset in the whitespace-normalized source, not the abridged quote.
    end_offset: int = 0


def filing_subjects(title: str, document_names: list[str]) -> set[str]:
    """Search hints only. A title alone is not evidence that a deadline applies."""
    return {m.lastgroup for m in _SUBJECT_PATTERN.finditer(title)} or {
        m.lastgroup for name in document_names for m in _SUBJECT_PATTERN.finditer(name)
    }


def filing_channel(text: str) -> str:
    electronic, visit, manual = _ELECTRONIC.search(text), _VISIT.search(text), _MANUAL.search(text)
    if electronic and not (visit or manual):
        return "electronic"
    if not electronic and (visit or manual):
        return "visit" if visit else "manual"
    return "unspecified"


def _timestamp(day: re.Match, clock: re.Match, year: str) -> datetime | date:
    if clock["hour"] is None:
        return date(int(year), int(day["month"]), int(day["day"]))
    hour = int(clock["hour"])
    if clock["period"]:
        if not 1 <= hour <= 12:
            raise ValueError("오전·오후 표기의 시각을 확인해 주세요.")
        hour = hour % 12 + (12 if clock["period"] == "오후" else 0)
    minute = int(clock["minute"] or clock["minutes_ko"] or 0)
    second = int(clock["second"] or clock["seconds_ko"] or 0)
    zone = SEOUL_TIME
    offset = clock["offset"]
    if offset in {"Z", "UTC"}:
        zone = timezone.utc
    elif offset and offset != "KST":
        delta = timedelta(hours=int(offset[1:3]), minutes=int(offset[4:]))
        zone = timezone(delta if offset[0] == "+" else -delta)
    return datetime(int(year), int(day["month"]), int(day["day"]), hour, minute, second,
                    tzinfo=zone).astimezone(SEOUL_TIME)


def _calendar(value: date) -> date:
    return value.date() if isinstance(value, datetime) else value


def _interval(text: str, first: re.Match, location: str) -> FilingDate | None:
    """Parse only an explicit year or one inherited from the same window."""
    if not first["year"]:
        return None
    day = clock = first
    separator = _RANGE.match(text, first.end())
    if separator:
        last = _DATE_TIME.match(text, separator.end())
        if last:
            day = clock = last
        elif first["hour"] and (last := _TIME_ONLY.match(text, separator.end())):
            clock = last
        elif text[separator.start():separator.end()].strip() == "부터":
            return None  # commencement only
        else:
            return FilingDate(None, location, text[first.start():], text[first.start():], None)
    field = text[first.start():clock.end()]
    literal = field if day is first else day.group()
    start = None
    try:
        if _BAD_TIME.match(text, clock.end()) or _RANGE.match(text, clock.end()):
            raise ValueError
        value = _timestamp(day, clock, day["year"] or first["year"])
        if separator:
            start = _timestamp(first, first, first["year"])
            if (start > value if type(start) is type(value) else _calendar(start) > _calendar(value)):
                raise ValueError
    except (ValueError, OverflowError):
        value = None
    precision = ("date" if not clock["hour"] else "second" if clock["second"] or clock["seconds_ko"]
                 else "minute" if clock["minute"] or clock["minutes_ko"] else "hour")
    return FilingDate(None, location, field, literal, value, start, precision=precision)


def cites_time(quote: str, literal: str) -> bool:
    """Allow a full endpoint or an unambiguous month/day + time excerpt."""
    if contains_quote(quote, literal):
        return True
    match = _DATE_TIME.fullmatch(quote)
    return bool(match and match["hour"] and literal.endswith(quote) and contains_quote(literal, quote))


def _section(location: str) -> str:
    match = _SECTION.search(location)
    return (match[1] or match[2] or "").strip() if match else ""


def _label(text: str) -> tuple[str, ...]:
    words = "".join(text.split())
    matches = list(_SUBJECT_PATTERN.finditer(words))
    if not matches:
        return ()
    suffix = words[matches[-1].end():]
    if _OTHER_ROLE.search(suffix) or not _END_LABEL.fullmatch(suffix):
        return ()
    # Multiple subjects can share one schedule only when actually co-labelled.
    tasks = [matches[-1].lastgroup]
    for left, right in zip(reversed(matches[:-1]), reversed(matches[1:])):
        if not re.fullmatch(r"(?:및|[·ㆍ,/와과])(?:수기|방문)?", words[left.end():right.start()]):
            break
        tasks.append(left.lastgroup)
    return tuple(dict.fromkeys(reversed(tasks)))


def _line_dates(
    line: str, location: str, heading: str, heading_location: str, offset: int,
) -> Iterator[FilingDate]:
    stop = 0
    opening_field = None
    for match in _DATE_TIME.finditer(line):
        if match.start() < stop or not match["year"]:
            continue
        prefix = line[stop:match.start()].strip()
        date_field = _interval(line, match, location)
        if date_field is None:
            stop = match.end()
            continue
        stop = match.start() + len(date_field.field_text)
        scope, scope_location = prefix, location
        tasks = _label(prefix)
        if not tasks:
            opening = re.sub(r"(?:시작|개시)(?:일시|일)?\s*[:：|]?\s*$", "", prefix)
            if opening != prefix and _label(opening):
                heading, heading_location = opening, location
                opening_field = date_field
                continue
            # An adjacent heading may be followed by a numbered generic field.
            generic = re.sub(r"^[\d.\-()※·:：|,;/]+", "", "".join(prefix.split()))
            if not _END_LABEL.fullmatch(generic):
                heading, opening_field = "", None
                continue
            if heading and (not prefix or generic or not prefix.strip("-|: ")):
                scope, scope_location = heading, heading_location
                tasks = _label(heading)
                if opening_field and re.search(r"마감|종료", generic):
                    date_field = replace(date_field, start_at=opening_field.value,
                                         field_text=line[line.index(opening_field.field_text):stop])
            elif not re.search(r"마감|기한|제출|접수", generic):
                continue
        if (not date_field.start_at and re.match(r"\s*\(?\s*(?:시작|개시|개찰|평가)", line[stop:])):
            continue
        tail = re.match(r"\s*(?:까지)?\s*(?:[\[(][^\])]*[\])]|\|[^|]*)", line[stop:])
        channel = filing_channel(scope + " " + (tail[0] if tail and not _DATE_TIME.search(tail[0]) else ""))
        for task in tasks or (None,):
            yield replace(date_field, subject=task, channel=channel, scope_location=scope_location,
                          heading=scope, end_offset=offset + len(" ".join(line[:stop].split())))
        heading, opening_field = "", None


def filing_dates(blocks: Iterable[tuple[str, str]]) -> Iterator[FilingDate]:
    """Yield only closing times. Start, evaluation and opening labels never become deadlines.

    Supply a single file in its original order. Headings are consumed by the next
    line only. The table or section must match and an intervening label wins.
    """
    lines = []
    for location, text in blocks:
        offset = 0
        for line in text.splitlines() or [""]:
            lines.append((location, line.strip(), offset))
            if line.strip():
                offset += len(" ".join(line.split())) + 1
    for index, (location, line, offset) in enumerate(lines):
        if not line or not re.search(r"\d{4}\s*[./년-]", line):
            continue
        previous, heading, _ = lines[index - 1] if index else ("", "", 0)
        if _section(previous) != _section(location):
            heading = ""
        columns, cells = heading.split("|"), line.split("|")
        if len(columns) > 1 and len(columns) == len(cells) and not _DATE_TIME.search(heading):
            # A horizontal table may list distinct tasks as column titles.
            task_columns = any(_label(column) for column in columns)
            end_column = any("마감" in column for column in columns) and _label(cells[0])
            if task_columns or end_column:
                start = 0
                opening = next((value.strip() for key, value in zip(columns, cells)
                                if "개시" in key or "시작" in key), None)
                day = _DATE_TIME.fullmatch(opening) if opening else None
                first = _interval(opening, day, location) if day else None
                for column, cell in zip(columns, cells):
                    prefix = line[:start] + cell[:len(cell) - len(cell.lstrip())]
                    base = offset + len(" ".join(prefix.split())) + int(bool(prefix) and prefix[-1].isspace())
                    if task_columns and _label(column):
                        yield from _line_dates(cell.strip(), location, column.strip(), previous, base)
                    elif end_column and "마감" in column:
                        for field in _line_dates(cell.strip(), location, cells[0], location, base):
                            yield replace(field, start_at=first.value, field_text=line) if first else field
                    start += len(cell) + 1
                continue
        if not _label(heading):
            heading = ""
        for field in _line_dates(line, location, heading, previous, offset):
            # An immediately adjacent method/place field can disambiguate an
            # otherwise unspecified channel, e.g. a joint agreement on G2B.
            if field.channel == "unspecified" and index + 1 < len(lines):
                following, method, _ = lines[index + 1]
                if _section(following) == _section(location) and re.match(
                    r"[-·\s]*(?:장\s*소|(?:제출|접수)?\s*방\s*법)\s*[:：]", method
                ):
                    field = replace(field, channel=filing_channel(method))
            yield field


def mentions_superseded_time(text: str, old: date | None, new: date | None, *, start: bool) -> bool:
    """Look only at current filing language, not contract history or past performance."""
    if old is None or new is None or old == new:
        return False
    for match in _DATE_TIME.finditer(text):
        if not match["year"] and not match["hour"] and "월" not in match[0]:
            continue
        try:
            value = _timestamp(match, match, match["year"] or str(old.year))
        except (ValueError, OverflowError):
            continue
        if isinstance(value, datetime):
            if value != old:
                continue
        elif value != _calendar(old) or value == _calendar(new):
            continue
        left, right = text[:match.start()].rstrip(), text[match.end():].lstrip()
        context = re.split(r"[。!?\n]|\.\s+", left)[-1][-35:]
        if re.search(r"실적|경력|계약기간|과거|종전|기존|변경\s*전", context) or re.match(
            r"(?:기준\s*)?(?:실적|경력|이전|과거)", right
        ):
            continue
        if start and (re.match(r"부터|[~∼～]|시작|개시", right) or re.search(r"시작|개시|(?:제출|접수)기간", context)):
            return True
        if not start and (re.match(r"까지|마감|종료", right) or re.search(r"마감|기한|종료|[~∼～]", context)):
            return True
    return False
