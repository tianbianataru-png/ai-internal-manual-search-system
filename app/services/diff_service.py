"""マニュアルの版どうしの差分(どこが変わったか)を作る。保存済みの元ファイルを読み直して比べる(OpenAIは使わない)。"""
import difflib
import re
from pathlib import Path

from app.db.database import get_connection
from app.parsers import ParseError, parse_file
from app.services.manual_service import ManualError

CONTEXT = 2          # 変更箇所の前後に残す変更なしの行数
MAX_UNITS = 20000    # 比べる文の数の上限(これを超える巨大な資料は比べない)
_SPLIT = re.compile(r"(?<=。)")


def _version_path(manual_id: int, version: int) -> tuple[Path, str]:
    """指定した版(現在の版を含む)の元ファイルのパスとファイル名。"""
    with get_connection() as conn:
        cur = conn.execute("SELECT version, filename, stored_path FROM manuals WHERE id=?", (manual_id,)).fetchone()
        if cur is None:
            raise ManualError("マニュアルが見つかりません。", 404)
        if cur["version"] == version:
            row = cur
        else:
            row = conn.execute("SELECT filename, stored_path FROM manual_versions WHERE manual_id=? AND version=?",
                               (manual_id, version)).fetchone()
    if row is None or not Path(row["stored_path"]).is_file():
        raise ManualError(f"版{version}が見つかりません。", 404)
    return Path(row["stored_path"]), row["filename"]


def _units(path: Path) -> list[tuple[str, int | None]]:
    """ファイルを「文・行」の並びにする(空行は除く)。(本文, ページ) のリスト。"""
    try:
        sections = parse_file(path)  # OCRは使わない(料金がかからない)
    except ParseError as e:
        raise ManualError(f"{path.name} を読み取れないため、比べられません。({e})", 422)
    out = []
    for s in sections:
        for line in s.text.splitlines():
            for part in _SPLIT.split(line):
                part = part.strip()
                if part:
                    out.append((part, s.page))
    if len(out) > MAX_UNITS:
        raise ManualError("資料が大きすぎるため、比べられません。", 413)
    return out


def _segments(old: str, new: str) -> tuple[list[dict], list[dict]]:
    """1行の中で、変わった部分だけを分けて返す(旧, 新)。"""
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    a, b = [], []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            a.append({"text": old[i1:i2], "changed": False})
            b.append({"text": new[j1:j2], "changed": False})
        else:
            if i2 > i1:
                a.append({"text": old[i1:i2], "changed": True})
            if j2 > j1:
                b.append({"text": new[j1:j2], "changed": True})
    return a, b


def _row(kind: str, text: str, page, segments=None) -> dict:
    return {"kind": kind, "text": text, "page": page, "segments": segments or [{"text": text, "changed": kind != "same"}]}


def diff_versions(manual_id: int, from_version: int, to_version: int) -> dict:
    """from_version → to_version の差分。rows は same(変更なし)/ add(追加)/ del(削除)/ skip(省略した変更なしの区間)。"""
    old_path, old_name = _version_path(manual_id, from_version)
    new_path, new_name = _version_path(manual_id, to_version)
    old, new = _units(old_path), _units(new_path)
    sm = difflib.SequenceMatcher(None, [t for t, _ in old], [t for t, _ in new], autojunk=False)

    full: list[dict] = []
    added = removed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            full += [_row("same", t, p) for t, p in new[j1:j2]]
            continue
        dels, adds = old[i1:i2], new[j1:j2]
        removed += len(dels)
        added += len(adds)
        if len(dels) == len(adds):  # 同じ数なら1対1で対応させ、行の中の変更箇所を示す
            for (ot, op), (nt, np_) in zip(dels, adds):
                sa, sb = _segments(ot, nt)
                full.append(_row("del", ot, op, sa))
                full.append(_row("add", nt, np_, sb))
        else:
            full += [_row("del", t, p) for t, p in dels]
            full += [_row("add", t, p) for t, p in adds]

    # 変更の前後 CONTEXT 行だけ残し、あとは省略する
    keep = [False] * len(full)
    for i, r in enumerate(full):
        if r["kind"] != "same":
            for k in range(max(0, i - CONTEXT), min(len(full), i + CONTEXT + 1)):
                keep[k] = True
    rows: list[dict] = []
    skipped = 0
    for r, k in zip(full, keep):
        if k:
            if skipped:
                rows.append({"kind": "skip", "count": skipped})
                skipped = 0
            rows.append(r)
        else:
            skipped += 1
    if skipped:
        rows.append({"kind": "skip", "count": skipped})
    return {
        "manual_id": manual_id, "from_version": from_version, "to_version": to_version,
        "from_filename": old_name, "to_filename": new_name,
        "added": added, "removed": removed, "changed": bool(added or removed), "rows": rows,
    }
