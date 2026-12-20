"""Extract visible sheets and rows from XLSX spreadsheets."""

from __future__ import annotations

import re
import warnings
from datetime import date, datetime, time
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO

from .analysis import DocumentBlock
from .hwp_parser import OLE2_SIGNATURE


_GAP = "\0"
_TIME_FORMAT_CHARS = frozenset({"h", "H", "s", "S"})
_NUMBER_DISPLAY = re.compile(
    r'(?P<group>#,##)?(?P<integer>0+)(?:\.(?P<fraction>0*#*))?(?P<percent>%)?(?:"(?P<unit>[^"]*)")?'
)


def _is_encrypted_ole2_xlsx(data: bytes) -> bool:
    if not data.startswith(OLE2_SIGNATURE):
        return False
    try:
        import olefile
    except ImportError:
        return False
    try:
        with olefile.OleFileIO(BytesIO(data)) as ole:
            return ole.exists("EncryptedPackage") and ole.exists("EncryptionInfo")
    except Exception:
        return False


def _has_time_format(number_format: str | None) -> bool:
    if not number_format or number_format == "General":
        return False
    cleaned = number_format.split(";", 1)[0]
    in_quotes = False
    for ch in cleaned:
        if ch == '"':
            in_quotes = not in_quotes
        elif not in_quotes and ch in _TIME_FORMAT_CHARS:
            return True
    return False


def _format_value(value: object, number_format: str | None = None) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0 and not _has_time_format(number_format):
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M:%S" if value.second else "%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M:%S" if value.second else "%H:%M")
    if isinstance(value, (int, float)):
        number = Decimal(str(value))
        if not number_format or number_format.casefold() in {"general", "@"}:
            raw = format(number, "f")
            return raw.rstrip("0").rstrip(".") if "." in raw else raw
        display = _NUMBER_DISPLAY.fullmatch(number_format)
        if not display:
            # Complex/conditional displays can change the value and even
            # hide it entirely. Do not pass a guessed rendering as proof.
            return _GAP
        if display["percent"]:
            number *= 100
        fraction = display["fraction"] or ""
        places = len(fraction)
        if number.adjusted() + places > 25 or places > 20:
            return _GAP
        rounded = number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        integer, _, decimal = format(abs(rounded), "f").partition(".")
        integer = integer.zfill(len(display["integer"]))
        if display["group"]:
            integer = format(int(integer), ",")
        decimal = decimal.rstrip("0").ljust(fraction.count("0"), "0")
        text = ("-" if rounded < 0 else "") + integer + ("." + decimal if decimal else "")
        return text + (display["percent"] or "") + (display["unit"] or "")
    return str(value).strip()


def _hidden_columns(ws) -> set[int]:
    from openpyxl.utils import column_index_from_string

    hidden: set[int] = set()
    for key, dim in ws.column_dimensions.items():
        if not dim.hidden:
            continue
        if dim.min is not None and dim.max is not None:
            hidden.update(range(dim.min, dim.max + 1))
        else:
            try:
                hidden.add(column_index_from_string(key))
            except ValueError:
                pass
    return hidden


def parse_xlsx(data: bytes) -> list[DocumentBlock]:
    """Extract visible sheets and rows with stable sheet/row locators."""
    from .document_parser import DocumentParseError

    if _is_encrypted_ole2_xlsx(data):
        raise DocumentParseError("ENCRYPTED_DOCUMENT", "암호화된 XLSX를 열 수 없습니다.")

    from openpyxl import load_workbook

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb_values = load_workbook(BytesIO(data), data_only=True)
        wb_formulas = load_workbook(BytesIO(data), data_only=False)

    blocks: list[DocumentBlock] = []
    incomplete = False

    def add_text(locator: str, text: str) -> None:
        fragments = [part.strip() for part in text.split(_GAP) if part.strip()]
        for index, part in enumerate(fragments, start=1):
            location = f"{locator} · 조각 {index}" if len(fragments) > 1 else locator
            block = DocumentBlock(locator=location, text=part)
            if _GAP in text:
                block.mark_inline_gap()
            blocks.append(block)

    for sheet_name in wb_values.sheetnames:
        ws_val = wb_values[sheet_name]
        if ws_val.sheet_state != "visible":
            continue
        ws_form = wb_formulas[sheet_name]

        if getattr(ws_val, "_images", None) or getattr(ws_val, "_charts", None):
            incomplete = True

        hidden_cols = _hidden_columns(ws_val)
        hidden_rows = {row_idx for row_idx, dim in ws_val.row_dimensions.items() if dim.hidden}

        # Collect only populated coordinates to avoid traversing thousands of empty formatted columns.
        coords_by_row: dict[int, set[int]] = {}
        for row_idx, col_idx in ws_val._cells:
            if row_idx not in hidden_rows and col_idx not in hidden_cols:
                coords_by_row.setdefault(row_idx, set()).add(col_idx)
        for row_idx, col_idx in ws_form._cells:
            if row_idx not in hidden_rows and col_idx not in hidden_cols:
                coords_by_row.setdefault(row_idx, set()).add(col_idx)

        for row_idx in sorted(coords_by_row):
            parts: list[str] = []
            row_has_gap = False
            for col_idx in sorted(coords_by_row[row_idx]):
                cell_val = ws_val._cells.get((row_idx, col_idx))
                cell_form = ws_form._cells.get((row_idx, col_idx))
                raw_val = cell_val.value if cell_val is not None else None
                raw_form = cell_form.value if cell_form is not None else None

                if raw_val is None and isinstance(raw_form, str) and raw_form.startswith("="):
                    incomplete = True
                    row_has_gap = True
                    parts.append(_GAP)
                    continue
                if raw_val is None:
                    continue

                fmt = cell_val.number_format if cell_val is not None else None
                formatted = _format_value(raw_val, fmt)
                if formatted == _GAP:
                    incomplete = True
                    row_has_gap = True
                if formatted:
                    parts.append(formatted)

            if not any(part.replace(_GAP, "").strip() for part in parts):
                continue

            # Join adjacent visible values with " | ", keeping GAP boundaries intact.
            joined: list[str] = []
            for part in parts:
                if part == _GAP:
                    joined.append(_GAP)
                else:
                    if joined and joined[-1] != _GAP:
                        joined.append(" | ")
                    joined.append(part)
            row_text = "".join(joined)
            if row_has_gap and _GAP not in row_text:
                row_text += _GAP
            add_text(f"{sheet_name} {row_idx}행", row_text)

    if blocks and incomplete and not any(block.has_unreadable_content for block in blocks):
        blocks[0].has_unreadable_content = True
    return blocks
