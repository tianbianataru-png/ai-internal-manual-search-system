import pymupdf
import pytest
from docx import Document

from app.parsers import ParseError, parse_file


def test_txt_utf8_and_cp932(tmp_path):
    a = tmp_path / "a.txt"
    a.write_text("有給休暇の申請方法", encoding="utf-8")
    b = tmp_path / "b.txt"
    b.write_bytes("経費精算の手順".encode("cp932"))
    assert parse_file(a)[0].text == "有給休暇の申請方法"
    assert parse_file(b)[0].text == "経費精算の手順"


def test_docx_paragraph_and_table(tmp_path):
    p = tmp_path / "a.docx"
    d = Document()
    d.add_paragraph("第1章 総則")
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text = "項目"
    t.rows[0].cells[1].text = "内容"
    d.save(p)
    text = parse_file(p)[0].text
    assert "第1章 総則" in text and "項目 | 内容" in text


def test_pdf_pages(tmp_path):
    p = tmp_path / "a.pdf"
    doc = pymupdf.open()
    for s in ("page one", "page two"):
        doc.new_page().insert_text((72, 72), s)
    doc.save(p)
    secs = parse_file(p)
    assert [s.page for s in secs] == [1, 2]
    assert "page two" in secs[1].text


def test_errors(tmp_path):
    empty = tmp_path / "e.txt"
    empty.write_text("   ")
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    other = tmp_path / "x.xlsx"
    other.write_text("x")
    for f in (empty, bad, other):
        with pytest.raises(ParseError):
            parse_file(f)


def _scan_pdf(tmp_path, pages):
    """pages: 各ページの文字(None なら文字の無い=スキャン相当のページ)。"""
    p = tmp_path / "scan.pdf"
    doc = pymupdf.open()
    for t in pages:
        pg = doc.new_page()
        if t:
            pg.insert_text((72, 72), t)
    doc.save(p)
    return p


def test_scanned_pdf_without_ocr_explains(tmp_path):
    with pytest.raises(ParseError, match="OCR"):
        parse_file(_scan_pdf(tmp_path, [None]))


def test_scanned_pages_are_read_by_ocr_and_keep_page_numbers(tmp_path):
    seen = []

    def fake_ocr(png):
        assert png[:8] == b"\x89PNG\r\n\x1a\n"  # 画像(PNG)が渡される
        seen.append(png)
        return "  スキャンの文字  "

    secs = parse_file(_scan_pdf(tmp_path, ["text page", None, "text page 3", None]), ocr_page=fake_ocr)
    assert [(s.page, s.text) for s in secs] == [
        (1, "text page"), (2, "スキャンの文字"), (3, "text page 3"), (4, "スキャンの文字")
    ]
    assert len(seen) == 2  # 文字が取れたページはOCRしない


def test_ocr_returning_nothing_is_an_error_and_page_limit(tmp_path):
    with pytest.raises(ParseError, match="読み取れない"):
        parse_file(_scan_pdf(tmp_path, [None]), ocr_page=lambda png: "")
    calls = []
    with pytest.raises(ParseError, match="上限"):
        parse_file(_scan_pdf(tmp_path, [None, None, None]), ocr_page=lambda png: calls.append(1) or "x", max_ocr_pages=2)
    assert calls == []  # 上限を超えるときはOCRを始めない(料金を使わない)


def _docx_with_images(tmp_path, sizes, alpha=False):
    from docx.shared import Inches

    doc = Document()
    doc.add_paragraph("本文です")
    for i, (w, h) in enumerate(sizes):
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, w, h), alpha)
        pix.clear_with(40 * (i + 1))  # 画像ごとに中身を変える(重複扱いにならないように)
        png = tmp_path / f"img{i}.png"
        pix.save(str(png))
        doc.add_picture(str(png), width=Inches(1))
    path = tmp_path / "m.docx"
    doc.save(str(path))
    return path


def test_docx_images_are_read_by_ocr_and_small_ones_skipped(tmp_path):
    path = _docx_with_images(tmp_path, [(200, 200), (300, 150), (20, 20)])
    got = []
    secs = parse_file(path, ocr_page=lambda png: got.append(png) or f"画像の文字{len(got)}")
    assert len(got) == 2  # 20x20のアイコンは対象外
    assert "本文です" in secs[0].text and "画像の文字1" in secs[0].text and "画像の文字2" in secs[0].text
    assert secs[0].page is None


def test_docx_images_ignored_without_ocr(tmp_path):
    path = _docx_with_images(tmp_path, [(200, 200)])
    assert parse_file(path)[0].text == "本文です"


def test_docx_image_limit(tmp_path):
    path = _docx_with_images(tmp_path, [(200, 200), (210, 210), (220, 220)])
    with pytest.raises(ParseError, match="上限"):
        parse_file(path, ocr_page=lambda png: "x", max_ocr_pages=2)


def test_docx_transparent_png_and_gray_image_are_read(tmp_path):
    path = _docx_with_images(tmp_path, [(200, 200)], alpha=True)
    assert "x" in parse_file(path, ocr_page=lambda png: "x")[0].text


def test_xlsx_sheets_become_sections_and_hidden_skipped(tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "経費"
    ws.append(["項目", "上限"])
    ws.append(["交通費", 5000])
    wb.create_sheet("空")
    h = wb.create_sheet("非表示")
    h["A1"] = "秘密"
    h.sheet_state = "hidden"
    p = tmp_path / "a.xlsx"
    wb.save(p)
    secs = parse_file(p)
    assert len(secs) == 1 and secs[0].page == 1
    assert "経費" in secs[0].text and "交通費 | 5000" in secs[0].text
    assert "秘密" not in secs[0].text


def test_pptx_slides_with_table_and_notes(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "入社手続き"
    s1.placeholders[1].text = "初日に書類を提出する"
    s1.notes_slide.notes_text_frame.text = "人事部へ"
    s2 = prs.slides.add_slide(prs.slide_layouts[6])
    t = s2.shapes.add_table(1, 2, Inches(1), Inches(1), Inches(4), Inches(1)).table
    t.cell(0, 0).text = "休暇"
    t.cell(0, 1).text = "20日"
    prs.slides.add_slide(prs.slide_layouts[6])  # 空スライドは無視
    p = tmp_path / "a.pptx"
    prs.save(p)
    secs = parse_file(p)
    assert [s.page for s in secs] == [1, 2]
    assert "初日に書類を提出する" in secs[0].text and "[ノート] 人事部へ" in secs[0].text
    assert "休暇 | 20日" in secs[1].text


def test_broken_xlsx_and_pptx_raise_parse_error(tmp_path):
    for name in ("b.xlsx", "b.pptx"):
        p = tmp_path / name
        p.write_bytes(b"not a zip")
        with pytest.raises(ParseError):
            parse_file(p)
