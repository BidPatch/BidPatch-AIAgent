"""Rebuild the four tiny synthetic, text-only PDFs shipped with the Spring test."""
from pathlib import Path


def text(label: str) -> tuple[str, str]:
    term = "무상으로 " if label in ("001", "D") else ""
    clause = f"웹 접근성 미준수 항목을 하자보수 기간 내에 {term}시정"
    if label in ("000", "001"):
        return "입찰공고 · 제출 요건", clause + "하는 계획을 기술제안서 5.1항에 명시하여 제출해야 한다."
    if label in ("C", "D"):
        return "기술제안서 5.1", clause + "합니다."
    raise ValueError(label)


def pdf(label: str) -> bytes:
    title, body = text(label)
    # UniKS maps UTF-16BE text to the standard Korean CID font. The explicit
    # ToUnicode map keeps extraction independent of locally installed fonts.
    codes = sorted({f"{ord(c):04X}" for c in title + body})
    mapping = "\n".join(f"<{c}> <{c}>" for c in codes)
    cmap = f"""/CIDInit /ProcSet findresource begin
12 dict begin begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /CP9-UCS def /CMapType 2 def
1 begincodespacerange <0000> <FFFF> endcodespacerange
{len(codes)} beginbfchar
{mapping}
endbfchar endcmap CMapName currentdict /CMap defineresource pop end end
"""
    def stream(data: str) -> str:
        return f"<< /Length {len(data)} >>\nstream\n{data}endstream"

    content = (f"BT /F1 16 Tf 42 775 Td <{title.encode('utf-16-be').hex()}> Tj "
               f"/F1 10 Tf 0 -40 Td <{body.encode('utf-16-be').hex()}> Tj ET\n")
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 640 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >>",
        "<< /Type /Font /Subtype /Type0 /BaseFont /HYSMyeongJo-Medium /Encoding /UniKS-UCS2-H "
        "/DescendantFonts [5 0 R] /ToUnicode 7 0 R >>",
        "<< /Type /Font /Subtype /CIDFontType0 /BaseFont /HYSMyeongJo-Medium "
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (Korea1) /Supplement 1 >> /FontDescriptor 8 0 R /DW 1000 >>",
        stream(content), stream(cmap),
        "<< /Type /FontDescriptor /FontName /HYSMyeongJo-Medium /Flags 6 /FontBBox [-11 -207 1000 950] "
        "/ItalicAngle 0 /Ascent 880 /Descent -120 /CapHeight 720 /StemV 80 >>",
    ]
    data = "%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n{obj}\nendobj\n"
    start = len(data)
    data += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    data += "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    data += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n"
    return data.encode("ascii")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    root = parser.parse_args().directory
    root.mkdir(parents=True, exist_ok=False)
    for key in ("000", "001", "C", "D"):
        (root / f"{key}.pdf").write_bytes(pdf(key))
