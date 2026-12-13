"""Extract text and stable source locations from stored notice documents."""

from io import BytesIO
from pathlib import Path

from .analysis import DocumentBlock


_PDF_PAINT_OPERATORS = frozenset({
    b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"sh",
    b"Do", b"INLINE IMAGE", b"Tj", b"TJ", b"'", b'"',
})


class DocumentParseError(ValueError):
    """A document cannot provide usable text for analysis."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def parse_document(
    data: bytes, file_name: str, *, require_pdf_text_on_content_pages: bool = False
) -> list[DocumentBlock]:
    """Extract PDF page text or DOCX body paragraphs and table rows."""
    suffix = Path(file_name).suffix.lower()
    if suffix not in {".pdf", ".docx"}:
        raise DocumentParseError("UNSUPPORTED_DOCUMENT_FORMAT", "PDF와 DOCX 파일을 읽을 수 있습니다.")

    try:
        content = BytesIO(data)
        blocks = _parse_pdf(content, require_pdf_text_on_content_pages) if suffix == ".pdf" else _parse_docx(content)
    except DocumentParseError:
        raise
    except ImportError as exc:
        raise DocumentParseError("DOCUMENT_PARSER_UNAVAILABLE", "문서 추출 패키지를 설치해 주세요.") from exc
    except Exception as exc:
        raise DocumentParseError("DOCUMENT_PARSE_FAILED", "문서 형식이 올바른지 확인해 주세요.") from exc

    if not blocks:
        raise DocumentParseError("DOCUMENT_TEXT_UNAVAILABLE", "추출할 수 있는 본문 텍스트를 찾지 못했습니다.")
    return blocks


def _parse_pdf(content: BytesIO, require_text_on_content_pages: bool) -> list[DocumentBlock]:
    from pypdf import PdfReader

    reader = PdfReader(content)
    if reader.is_encrypted:
        raise DocumentParseError("ENCRYPTED_DOCUMENT", "암호화된 PDF를 열 수 없습니다.")

    blocks = []
    for number, page in enumerate(reader.pages, start=1):
        page_text = page.extract_text().strip()
        if page_text:
            blocks.append(DocumentBlock(locator=f"{number}쪽", text=page_text))
        elif require_text_on_content_pages:
            page_contents = page.get_contents()
            if page_contents is not None and any(
                operator in _PDF_PAINT_OPERATORS for _, operator in page_contents.operations
            ):
                raise DocumentParseError(
                    "DOCUMENT_TEXT_UNAVAILABLE",
                    f"PDF {number}쪽의 내용을 텍스트로 읽을 수 없습니다.",
                )
    return blocks


def _parse_docx(content: BytesIO) -> list[DocumentBlock]:
    from docx import Document
    from docx.table import _Cell, _Row
    from docx.text.paragraph import Paragraph

    def cell_text(cell: _Cell) -> str:
        parts = []
        for element in cell.iter_inner_content():
            if isinstance(element, Paragraph):
                parts.append(element.text.strip())
            else:
                parts.extend(row_text(row) for row in element.rows)
        return "\n".join(part for part in parts if part)

    def row_text(row: _Row) -> str:
        # A cell spanning several columns appears once per column in row.cells.
        texts = [cell_text(cell) for cell in dict.fromkeys(row.cells)]
        return " | ".join(texts) if any(texts) else ""

    blocks = []
    paragraph_number = 0
    table_number = 0
    for element in Document(content).iter_inner_content():
        if isinstance(element, Paragraph):
            paragraph_number += 1
            paragraph_text = element.text.strip()
            if paragraph_text:
                blocks.append(DocumentBlock(locator=f"본문 문단 {paragraph_number}", text=paragraph_text))
        else:
            table_number += 1
            for number, row in enumerate(element.rows, start=1):
                text = row_text(row)
                if text:
                    blocks.append(DocumentBlock(locator=f"표 {table_number} {number}행", text=text))
    return blocks
