"""PowerPoint(.pptx)のスライドごとに文字・表・ノートを取り出す。page にはスライド番号を入れる。"""
from pathlib import Path

from pptx import Presentation

from app.parsers.base import ParsedSection, ParseError


def _shape_texts(shapes) -> list[str]:
    out: list[str] = []
    for sh in shapes:
        if sh.shape_type == 6:  # グループ化された図形
            out += _shape_texts(sh.shapes)
        elif sh.has_text_frame:
            t = sh.text_frame.text.strip()
            if t:
                out.append(t)
        elif getattr(sh, "has_table", False) and sh.has_table:
            for row in sh.table.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    out.append(" | ".join(cells))
    return out


def parse_pptx(path: Path) -> list[ParsedSection]:
    try:
        prs = Presentation(str(path))
    except Exception as e:
        raise ParseError("PowerPointファイルを開けませんでした。壊れているかパスワード付きの可能性があります。") from e
    sections: list[ParsedSection] = []
    for no, slide in enumerate(prs.slides, start=1):
        parts = _shape_texts(slide.shapes)
        if slide.has_notes_slide:
            note = slide.notes_slide.notes_text_frame.text.strip() if slide.notes_slide.notes_text_frame else ""
            if note:
                parts.append(f"[ノート] {note}")
        if parts:
            sections.append(ParsedSection(text=f"【スライド {no}】\n" + "\n".join(parts), page=no))
    return sections
