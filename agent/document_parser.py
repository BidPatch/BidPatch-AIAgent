"""Extract text and stable source locations from stored notice documents."""

from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile, is_zipfile

from .analysis import DocumentBlock
from .hwp_parser import is_hwp5_container, parse_hwp
from .hwpx_parser import parse_hwpx
from .xlsx_parser import parse_xlsx


SUPPORTED_EXTENSIONS = frozenset({".pdf", ".docx", ".hwpx", ".hwp", ".xlsx"})
_HANGUL_EXTENSIONS = frozenset({".hwp", ".hwpx"})
_SUPPORTED_FORMAT_MESSAGE = "PDF, DOCX, HWP, HWPX, XLSX 파일을 읽을 수 있습니다."
_PDF_PAINT_OPERATORS = frozenset({
    b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"sh",
    b"Do", b"INLINE IMAGE", b"Tj", b"TJ", b"'", b'"',
})


class DocumentParseError(ValueError):
    """A document cannot provide usable text for analysis."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _is_hwpx_archive(archive: ZipFile) -> bool:
    names = set(archive.namelist())
    if "mimetype" in names:
        try:
            if archive.read("mimetype").strip() == b"application/hwp+zip":
                return True
        except KeyError:
            pass
    return "Contents/content.hpf" in names or any(
        name.startswith("Contents/section") and name.endswith(".xml") for name in names
    )


def sniff_document_format(data: bytes) -> str | None:
    """Identify a supported document format from its container signature."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if is_zipfile(BytesIO(data)):
        try:
            with ZipFile(BytesIO(data)) as archive:
                names = set(archive.namelist())
                if "word/document.xml" in names:
                    return "docx"
                if "xl/workbook.xml" in names:
                    return "xlsx"
                if _is_hwpx_archive(archive):
                    return "hwpx"
        except BadZipFile:
            return None
    if is_hwp5_container(data):
        return "hwp"
    return None


def _resolve_format(data: bytes, file_name: str) -> str:
    suffix = Path(file_name).suffix.lower()
    if suffix and suffix not in SUPPORTED_EXTENSIONS:
        raise DocumentParseError("UNSUPPORTED_DOCUMENT_FORMAT", _SUPPORTED_FORMAT_MESSAGE)
    sniffed = sniff_document_format(data)
    if not suffix:
        if sniffed is None:
            raise DocumentParseError("UNSUPPORTED_DOCUMENT_FORMAT", _SUPPORTED_FORMAT_MESSAGE)
        return sniffed
    if suffix in _HANGUL_EXTENSIONS and sniffed in {"hwp", "hwpx"}:
        return sniffed
    if sniffed == suffix.lstrip("."):
        return sniffed
    return suffix.lstrip(".")


def parse_document(
    data: bytes, file_name: str, *, require_pdf_text_on_content_pages: bool = False
) -> list[DocumentBlock]:
    """Extract PDF, DOCX, HWP, HWPX or XLSX blocks with stable source locations."""
    fmt = _resolve_format(data, file_name)

    try:
        if fmt == "pdf":
            blocks = _parse_pdf(BytesIO(data), require_pdf_text_on_content_pages)
        elif fmt == "docx":
            blocks = _parse_docx(BytesIO(data))
        elif fmt == "hwpx":
            blocks = parse_hwpx(data)
        elif fmt == "xlsx":
            blocks = parse_xlsx(data)
        else:
            blocks = parse_hwp(data)
    except DocumentParseError:
        raise
    except ImportError as exc:
        raise DocumentParseError("DOCUMENT_PARSER_UNAVAILABLE", "문서 추출 패키지를 설치해 주세요.") from exc
    except Exception as exc:
        raise DocumentParseError("DOCUMENT_PARSE_FAILED", "문서 형식이 올바른지 확인해 주세요.") from exc

    if not blocks:
        raise DocumentParseError("DOCUMENT_TEXT_UNAVAILABLE", "추출할 수 있는 본문 텍스트를 찾지 못했습니다.")
    return blocks


def _pdf_has_image(reader, contents, resources, active: set[int]) -> bool:
    """Follow only painted XObjects, resolving resources within each Form."""
    from pypdf.generic import ContentStream

    if contents is None:
        return False
    objects = resources.get_object().get("/XObject") if resources else None
    objects = objects.get_object() if objects else {}
    for args, operator in contents.operations:
        if operator == b"INLINE IMAGE":
            return True
        if operator != b"Do":
            continue
        if not args or args[0] not in objects:
            return True  # The referenced content was not available for inspection.
        target = objects[args[0]].get_object()
        if target.get("/Subtype") != "/Form" or id(target) in active:
            return True
        if _pdf_has_image(reader, ContentStream(target, reader), target.get("/Resources", resources),
                          active | {id(target)}):
            return True
    return False


def _parse_pdf(content: BytesIO, require_text_on_content_pages: bool) -> list[DocumentBlock]:
    from pypdf import PdfReader

    reader = PdfReader(content)
    if reader.is_encrypted:
        raise DocumentParseError("ENCRYPTED_DOCUMENT", "암호화된 PDF를 열 수 없습니다.")

    blocks = []
    for number, page in enumerate(reader.pages, start=1):
        page_text = page.extract_text().strip()
        page_contents = page.get_contents()
        if page_text:
            # Embedded scans can coexist with a machine-readable page number.
            has_image = _pdf_has_image(reader, page_contents, page.get("/Resources"), set())
            blocks.append(DocumentBlock(locator=f"{number}쪽", text=page_text, has_unreadable_content=has_image))
        elif require_text_on_content_pages:
            if page_contents is not None and any(
                operator in _PDF_PAINT_OPERATORS for _, operator in page_contents.operations
            ):
                raise DocumentParseError(
                    "DOCUMENT_TEXT_UNAVAILABLE",
                    f"PDF {number}쪽의 내용을 텍스트로 읽을 수 없습니다.",
                )
    return blocks


def _hidden_run_checker(document, w: str):
    """Resolve Word's vanish toggle in styles and its explicit override on a run."""
    styles = document.styles.element
    by_id = {style.get(w + "styleId"): style for style in styles.findall(w + "style")}
    off = {"0", "false", "off"}
    defaults = {
        style.get(w + "type"): key for key, style in by_id.items()
        if style.get(w + "default", "0") not in off
    }

    def vanish(node):
        flag = node.find(w + "rPr/" + w + "vanish")
        return None if flag is None else flag.get(w + "val", "1") not in off

    default_props = styles.find(w + "docDefaults/" + w + "rPrDefault")
    default_hidden = default_props is not None and bool(vanish(default_props))
    # A document may define hundreds of styles but never use hidden text.
    has_style_vanish = styles.find(".//" + w + "vanish") is not None
    toggles = {}

    def style_toggle(style_id):
        if style_id in toggles:
            return toggles[style_id]
        seen = set()
        key, toggle = style_id, False
        while key in by_id:
            if key in seen:
                return None  # Invalid inheritance. Do not trust this run as visible text.
            seen.add(key)
            style = by_id[key]
            if vanish(style):
                toggle = not toggle
            parent = style.find(w + "basedOn")
            if parent is None:
                break
            key = parent.get(w + "val")
        toggles[style_id] = toggle
        return toggle

    def is_hidden(run):
        explicit = vanish(run)
        if explicit is not None:
            return explicit
        if not has_style_vanish:
            return False
        hidden = default_hidden
        for kind, container, property_tag in (
            ("table", next(run.iterancestors(w + "tbl"), None), "tbl"),
            ("paragraph", next(run.iterancestors(w + "p"), None), "p"),
            ("character", run, "r"),
        ):
            if container is None:
                continue
            ref = container.find(w + property_tag + "Pr/" + w + property_tag + "Style")
            toggle = style_toggle(ref.get(w + "val") if ref is not None else defaults.get(kind))
            if toggle is None:
                return True
            if toggle:
                hidden = not hidden
        return hidden

    return is_hidden


def _parse_docx(content: BytesIO) -> list[DocumentBlock]:
    from docx import Document
    from docx.oxml.ns import nsmap

    w = "{" + nsmap["w"] + "}"
    m = "{" + nsmap["m"] + "}"
    document = Document(content)
    hidden = _hidden_run_checker(document, w)
    mc = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
    wrappers = {w + name for name in ("ins", "moveTo", "customXml", "smartTag", "r", "hyperlink", "fldSimple")}
    unsupported = {w + name for name in (
        "object", "altChunk", "subDoc", "control", "contentPart", "sym", "footnoteReference", "endnoteReference",
    )}
    unsupported.update({
        m + "t", "{" + nsmap["a"] + "}t", "{" + nsmap["a"] + "}blip",
        "{urn:schemas-microsoft-com:vml}imagedata",
    })
    separators = {w + "tab": "\t", w + "ptab": "\t", w + "br": "\n", w + "cr": "\n", w + "noBreakHyphen": "-"}
    block_tags = {w + "p", w + "tbl"}
    box = w + "txbxContent"
    inline_tags = {w + "t", box, m + "oMath", *separators}
    # The same w:tab is formatting metadata inside paragraph properties.
    content_tags = unsupported | {w + "t", w + "drawing", w + "pict", box, m + "oMath"}
    incomplete = False
    # NUL cannot occur in XML. Split on it before constructing any quotable text.
    gap = "\0"

    def skip_unreadable(tags):
        nonlocal incomplete
        incomplete = True
        if tags is inline_tags:
            yield None

    def linear_math(formula):
        # Fractions, superscripts, etc. cannot be safely flattened into an expression.
        parts = []
        for run in formula:
            if run.tag != m + "r" or hidden(run):
                return None
            for child in run:
                if child.tag == m + "t":
                    parts.append(child.text or "")
                elif child.tag not in (m + "rPr", w + "rPr"):
                    return None
        return "".join(parts).strip() or None

    def visible(parent, tags, *, in_shape=False):
        """Walk Word's current content only, stopping at each requested structural boundary."""
        for node in parent:
            tag = node.tag
            if tag in (w + "del", w + "moveFrom"):
                continue
            if tag == w + "tr" and node.find(w + "trPr/" + w + "del") is not None:
                continue
            if tag == w + "tc" and node.find(w + "tcPr/" + w + "cellDel") is not None:
                continue
            if tag == w + "r" and hidden(node):
                if tags is inline_tags and next(node.iterdescendants(*content_tags, *separators), None) is not None:
                    yield None
                continue
            if tag in tags:
                yield node
            elif tag == w + "sdt":
                placeholder = node.find(w + "sdtPr/" + w + "showingPlcHdr")
                if placeholder is not None and placeholder.get(w + "val", "1") not in {"0", "false", "off"}:
                    continue
                body = node.find(w + "sdtContent")
                if body is None:
                    yield from skip_unreadable(tags)
                else:
                    yield from visible(body, tags, in_shape=in_shape)
            elif tag == mc + "AlternateContent":
                # Modern shapes and their compatibility fallbacks often encode the same text twice.
                branches = [n for n in node if n.tag in (mc + "Choice", mc + "Fallback")]
                if not branches:
                    yield from skip_unreadable(tags)
                    continue
                chosen = next((n for n in branches if n.find(".//" + box) is not None), branches[0])
                yield from visible(chosen, tags, in_shape=in_shape)
            elif tag in unsupported:
                yield from skip_unreadable(tags)
            elif tag in (w + "drawing", w + "pict"):
                boxes = list(visible(node, {box}, in_shape=True))
                if not boxes or box not in tags:
                    yield from skip_unreadable(tags)
                else:
                    # A text box does not make a neighbouring image readable.
                    mixed = next(node.iterdescendants(*unsupported), None) is not None
                    if mixed:
                        yield from skip_unreadable(tags)
                    yield from boxes
                    if mixed:
                        yield from skip_unreadable(tags)
            elif tag in wrappers or in_shape:
                yield from visible(node, tags, in_shape=in_shape)
            elif tag in content_tags or next(node.iterdescendants(*content_tags), None) is not None:
                # Unknown wrappers can hide text, formulas or images from ordinary traversal.
                yield from skip_unreadable(tags)

    def paragraph_text(paragraph) -> str:
        nonlocal incomplete
        parts = []
        for node in visible(paragraph, inline_tags):
            if node is None:
                parts.append(gap)
            elif node.tag == m + "oMath":
                expression = linear_math(node)
                if expression is None:
                    incomplete = True
                    parts.append(gap)
                else:
                    parts.append(" " + expression + " ")
            elif node.tag == box:
                parts.append("\n" + container_text(node) + "\n")
            elif node.tag == w + "t":
                parts.append(node.text or "")
            else:
                parts.append(separators[node.tag])
        return "".join(parts).strip()

    def container_text(container) -> str:
        parts = []
        for node in visible(container, block_tags):
            if node.tag == w + "p":
                parts.append(paragraph_text(node))
            else:
                parts.extend(row_text(row) for row in visible(node, {w + "tr"}))
        return "\n".join(part for part in parts if part)

    def row_text(row) -> str:
        # Iterate physical cells once. The high-level row.cells expands merged grid positions.
        texts = [container_text(cell) for cell in visible(row, {w + "tc"})]
        return " | ".join(texts) if any(text.replace(gap, "").strip() for text in texts) else ""

    blocks = []

    def add_text(locator: str, text: str) -> None:
        fragments = [part for part in text.split(gap) if part.strip()]
        for number, part in enumerate(fragments, start=1):
            location = f"{locator} · 조각 {number}" if len(fragments) > 1 else locator
            block = DocumentBlock(locator=location, text=part)
            if gap in text:
                block.mark_inline_gap()
            blocks.append(block)

    def extract(container, label: str) -> None:
        paragraph_number = table_number = 0
        for node in visible(container, block_tags):
            if node.tag == w + "p":
                paragraph_number += 1
                add_text(f"{label or '본문'} 문단 {paragraph_number}", paragraph_text(node))
            else:
                table_number += 1
                prefix = f"{label} " if label else ""
                for number, row in enumerate(visible(node, {w + "tr"}), start=1):
                    add_text(f"{prefix}표 {table_number} {number}행", row_text(row))

    extract(document.element.body, "")
    for index, section in enumerate(document.sections, start=1):
        regions = [(section.header, "머리글"), (section.footer, "바닥글")]
        if section.different_first_page_header_footer:
            regions.extend([(section.first_page_header, "첫쪽 머리글"), (section.first_page_footer, "첫쪽 바닥글")])
        if document.settings.odd_and_even_pages_header_footer:
            regions.extend([(section.even_page_header, "짝수쪽 머리글"), (section.even_page_footer, "짝수쪽 바닥글")])
        for region, name in regions:
            if not region.is_linked_to_previous:
                extract(region._element, f"{index}구역 {name}")
    if blocks and incomplete and not any(block.has_unreadable_content for block in blocks):
        blocks[0].has_unreadable_content = True
    return blocks
