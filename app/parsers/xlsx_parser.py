"""Excel(.xlsx)のシートごとにセルの文字を取り出す。page にはシート番号(1始まり)を入れる。"""
from pathlib import Path

from openpyxl import load_workbook

from app.parsers.base import ParsedSection, ParseError


def parse_xlsx(path: Path) -> list[ParsedSection]:
    try:
        wb = load_workbook(path, read_only=True, data_only=True)  # 数式は保存済みの計算結果を読む
    except Exception as e:
        raise ParseError("Excelファイルを開けませんでした。壊れているかパスワード付きの可能性があります。") from e
    sections: list[ParsedSection] = []
    try:
        for no, ws in enumerate(wb.worksheets, start=1):
            if ws.sheet_state != "visible":
                continue
            lines = []
            for row in ws.iter_rows(values_only=True):
                cells = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if cells:
                    lines.append(" | ".join(cells))
            if lines:
                sections.append(ParsedSection(text=f"【シート: {ws.title}】\n" + "\n".join(lines), page=no))
    finally:
        wb.close()
    return sections
