"""PDF からページ単位でテキストを取り出す。

文字が取れないページ(スキャンした画像のページ)は、ocr_page が渡されていれば OCR で読み取る。
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import pymupdf

from app.parsers.base import ParsedSection, ParseError

OCR_DPI = 150  # OCR用に画像化するときの解像度(高いほど正確だが、画像が大きく遅く高くなる)
OCR_WORKERS = 4  # OCRを同時に進めるページ数

OcrFunc = Callable[[bytes], str]  # PNG画像のバイト列 → 読み取った文字


def parse_pdf(path: Path, ocr_page: OcrFunc | None = None, max_ocr_pages: int = 30) -> list[ParsedSection]:
    try:
        # ファイルを直接開くと、壊れたPDFのとき Windows でファイルが開いたまま残り削除できなくなる。
        # そのため中身を読み込んでから開く。
        doc = pymupdf.open(stream=path.read_bytes(), filetype="pdf")
    except Exception as e:
        raise ParseError("PDFを開けませんでした。破損しているか、PDFではない可能性があります。") from e
    with doc:
        if doc.needs_pass:
            raise ParseError("パスワード付きPDFは読み込めません。")
        texts: dict[int, str] = {}
        scanned: list[int] = []  # 文字が取れなかったページ(1始まり)
        for i, page in enumerate(doc, start=1):
            text = page.get_text().strip()
            if text:
                texts[i] = text
            else:
                scanned.append(i)

        if scanned and ocr_page is not None:
            if len(scanned) > max_ocr_pages:
                raise ParseError(
                    f"スキャンされたページが{len(scanned)}ページあり、OCRの上限({max_ocr_pages}ページ)を超えています。"
                    "ファイルを分割して登録してください。"
                )
            images = [doc[i - 1].get_pixmap(dpi=OCR_DPI).tobytes("png") for i in scanned]
            with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
                for i, text in zip(scanned, pool.map(ocr_page, images)):
                    if text.strip():
                        texts[i] = text.strip()
    return [ParsedSection(text=texts[i], page=i) for i in sorted(texts)]
