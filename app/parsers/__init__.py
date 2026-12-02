"""拡張子に応じて適切なパーサーを選ぶ入口。"""
from pathlib import Path

from app.parsers.base import ParsedSection, ParseError
from app.parsers.docx_parser import parse_docx
from app.parsers.pdf_parser import parse_pdf
from app.parsers.txt_parser import parse_txt
from app.parsers.xlsx_parser import parse_xlsx
from app.parsers.pptx_parser import parse_pptx

_PARSERS = {".pdf": parse_pdf, ".docx": parse_docx, ".txt": parse_txt, ".xlsx": parse_xlsx, ".pptx": parse_pptx}

__all__ = ["ParsedSection", "ParseError", "parse_file"]


def parse_file(path: Path, ocr_page=None, max_ocr_pages: int = 30) -> list[ParsedSection]:
    """ファイルからテキストを抽出する。テキストが取れなければ ParseError。
    ocr_page(PNG画像 → 文字)を渡すと、PDFの文字が取れないページ(スキャン)と、Wordに貼られた画像をOCRで読み取る。"""
    path = Path(path)
    parser = _PARSERS.get(path.suffix.lower())
    if parser is None:
        raise ParseError(f"未対応のファイル形式です: {path.suffix}")
    sections = parser(path, ocr_page=ocr_page, max_ocr_pages=max_ocr_pages) if parser in (parse_pdf, parse_docx) else parser(path)
    if not sections:
        if ocr_page is None:
            raise ParseError("テキストを取り出せませんでした。画像だけのPDF(スキャン)の読み取り(OCR)は、設定で無効になっています。")
        raise ParseError("テキストを取り出せませんでした。文字が読み取れない画像かもしれません。")
    return sections
