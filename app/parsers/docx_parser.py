"""Word(.docx)から段落と表のテキストを取り出す。

文書に貼り付けられた画像は、ocr_page が渡されていれば OCR で文字を読み取る。
"""
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import pymupdf
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT

from app.parsers.base import ParsedSection, ParseError

OcrFunc = Callable[[bytes], str]  # PNG画像のバイト列 → 読み取った文字
OCR_WORKERS = 4
MIN_IMAGE_SIDE = 100  # これより小さい画像(アイコン・罫線・ロゴ)はOCRしない


def _embedded_pngs(doc) -> list[bytes]:
    """文書内の画像をPNGにして返す(同じ画像は1回だけ。OCRできない形式や小さい画像は除く)。"""
    seen: set[str] = set()
    pngs: list[bytes] = []
    for rel in doc.part.rels.values():
        if rel.reltype != RT.IMAGE or rel.is_external:
            continue
        blob = rel.target_part.blob
        digest = hashlib.sha256(blob).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        try:
            pix = pymupdf.Pixmap(blob)  # png/jpeg/gif/bmp など。EMF/WMFなどは開けないので除く
            if min(pix.width, pix.height) < MIN_IMAGE_SIDE:
                continue
            if pix.colorspace is not None and pix.colorspace.n != 3:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)  # CMYK・グレーをRGBにそろえる(透過はそのまま)
            pngs.append(pix.tobytes("png"))
        except Exception:
            continue
    return pngs


def parse_docx(path: Path, ocr_page: OcrFunc | None = None, max_ocr_pages: int = 30) -> list[ParsedSection]:
    try:
        doc = Document(str(path))
    except Exception as e:
        raise ParseError("Wordファイルを開けませんでした。破損しているか、.docx形式ではない可能性があります。") from e
    lines = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                lines.append(" | ".join(cells))

    if ocr_page is not None:
        images = _embedded_pngs(doc)
        if len(images) > max_ocr_pages:
            raise ParseError(
                f"文書内の画像が{len(images)}枚あり、OCRの上限({max_ocr_pages}枚)を超えています。"
                "ファイルを分割して登録してください。"
            )
        if images:
            with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
                lines += [t.strip() for t in pool.map(ocr_page, images) if t.strip()]
    text = "\n".join(lines)
    return [ParsedSection(text=text)] if text else []
