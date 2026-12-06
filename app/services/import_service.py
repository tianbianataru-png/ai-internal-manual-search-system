"""自動取り込み(共有フォルダ監視)。

IMPORT_DIR のフォルダ(サブフォルダ含む)を定期的に調べて、
- 新しいファイル → マニュアルとして登録
- 内容が変わったファイル → 登録済みのマニュアルを更新(古い版は版管理に残る)
する。元のファイルは変更・削除しない(コピーを取り込む)。

ルール:
- 直下のサブフォルダ名が分類になる(フォルダ直下のファイルは未分類)。同じ名前の部署があれば、その部署だけが見られるマニュアルになる。
  分類・部署は新規登録のときだけ付ける(あとで管理者が変えた分類・部署は上書きしない)。
- フォルダからファイルが消えても、マニュアルは削除しない(画面に「ファイルなし」と出す)。
- 管理者が画面からマニュアルを削除したら、そのファイルが変更されるまで取り込み直さない。
- 失敗したファイルは、ファイルが変更されるまで自動では再試行しない(料金のむだ遣いを防ぐ。画面の「失敗分も再試行」で再試行できる)。
- 更新から IMPORT_SETTLE_SECONDS 秒たっていないファイルは、コピー途中かもしれないので次回に回す。
"""
import hashlib
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from app.config import get_settings
from app.db.database import get_connection
from app.services import audit_service, manual_service
from app.services.manual_service import ManualError

log = logging.getLogger(__name__)

_scan_lock = threading.Lock()
_last: dict | None = None  # 直近の取り込み結果(画面表示用。再起動で消える)
ACTOR = "自動取り込み"


class ImportError_(Exception):
    """利用者に見せてよいエラー。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def import_root() -> Path | None:
    d = (get_settings().import_dir or "").strip()
    return Path(d) if d else None


def status() -> dict:
    root = import_root()
    s = get_settings()
    return {
        "enabled": root is not None,
        "directory": str(root) if root else "",
        "directory_exists": bool(root and root.is_dir()),
        "interval_minutes": s.import_interval_minutes,
        "last_scan": _last,
    }


def _list_files(root: Path, allowed: set[str]) -> list[Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if name.startswith((".", "~$")) or p.suffix.lower().lstrip(".") not in allowed or p.is_symlink():
                continue
            out.append(p)
    return out


def _pick_admin() -> int | None:
    with get_connection() as conn:
        row = conn.execute("SELECT id FROM users WHERE role='admin' AND disabled=0 ORDER BY id LIMIT 1").fetchone()
    return row["id"] if row else None


def _folder_settings(rel: str) -> tuple[str, list[int]]:
    """直下のサブフォルダ名から (分類, 部署ID) を決める。"""
    parts = rel.split("/")
    if len(parts) < 2:
        return "", []
    folder = parts[0]
    try:
        category = manual_service.normalize_category(folder)
    except ManualError:  # 長すぎるフォルダ名は分類にしない
        category = ""
    with get_connection() as conn:
        d = conn.execute("SELECT id FROM departments WHERE name = ?", (folder,)).fetchone()  # 大文字小文字は区別しない(NOCASE)
    return category, [d["id"]] if d else []


def _save(conn, rel: str, manual_id: int | None, h: str, status_: str, message: str) -> None:
    conn.execute(
        "INSERT INTO import_sources(rel_path, manual_id, file_hash, status, message) VALUES (?,?,?,?,?)"
        " ON CONFLICT(rel_path) DO UPDATE SET manual_id=excluded.manual_id, file_hash=excluded.file_hash,"
        " status=excluded.status, message=excluded.message, imported_at=datetime('now','localtime')",
        (rel, manual_id, h, status_, message[:300]))


def _log(rel: str, text: str) -> None:
    audit_service.record("manual_import", username=ACTOR, detail=f"{rel}({text})")


def scan(retry_failed: bool = False) -> dict:
    """取り込みフォルダを1回調べる。同時に2つは動かさない(動いていれば 409)。"""
    global _last
    root = import_root()
    if root is None:
        raise ImportError_("自動取り込みは無効です。.env の IMPORT_DIR にフォルダを設定してください。")
    if not root.is_dir():
        raise ImportError_(f"取り込みフォルダが見つかりません: {root}")
    if not _scan_lock.acquire(blocking=False):
        raise ImportError_("取り込みを実行中です。しばらくしてからお試しください。", 409)
    try:
        result = _scan(root, retry_failed)
    finally:
        _scan_lock.release()
    result["at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _last = result
    return result


def _scan(root: Path, retry_failed: bool) -> dict:
    s = get_settings()
    allowed = {e.strip() for e in s.allowed_extensions.split(",")}
    r = {"found": 0, "added": 0, "updated": 0, "unchanged": 0, "failed": 0, "waiting": 0, "errors": []}
    admin_id = _pick_admin()
    if admin_id is None:
        raise ImportError_("管理者のユーザーがいないため取り込めません。")
    max_bytes = s.max_upload_mb * 1024 * 1024
    seen: set[str] = set()
    now = time.time()

    files = _list_files(root, allowed)
    r["found"] = len(files)  # 取り込み対象(対応する拡張子)のファイル数
    for path in files:
        rel = path.relative_to(root).as_posix()
        seen.add(rel)
        try:
            st = path.stat()
            if now - st.st_mtime < s.import_settle_seconds:
                r["waiting"] += 1
                continue
            too_big = st.st_size > max_bytes
            data = b"" if too_big else path.read_bytes()
            h = f"big:{st.st_size}" if too_big else hashlib.sha256(data).hexdigest()
        except OSError as e:
            r["failed"] += 1
            r["errors"].append(f"{rel}: 読み取れません({type(e).__name__})")
            continue

        with get_connection() as conn:
            row = conn.execute("SELECT * FROM import_sources WHERE rel_path=?", (rel,)).fetchone()
        same = row is not None and row["file_hash"] == h
        if same and not (retry_failed and row["status"] == "error" and row["manual_id"] is not None):
            r["unchanged"] += 1
            continue
        try:
            kind = _import_one(rel, path.name, data, h, too_big, row, admin_id)
        except Exception as e:  # noqa: BLE001 - 1件の失敗で全体を止めない
            log.exception("自動取り込みに失敗: %s", rel)
            kind, msg = "failed", f"予期しないエラー({type(e).__name__})"
            r["errors"].append(f"{rel}: {msg}")
        else:
            if kind == "failed":
                r["errors"].append(f"{rel}: {_last_message(rel)}")
        r[kind] += 1
    return r


def _last_message(rel: str) -> str:
    with get_connection() as conn:
        row = conn.execute("SELECT message FROM import_sources WHERE rel_path=?", (rel,)).fetchone()
    return row["message"] if row else ""


def _import_one(rel: str, name: str, data: bytes, h: str, too_big: bool, row, admin_id: int) -> str:
    """1ファイルを登録/更新して記録する。戻り値は added / updated / failed。"""
    if too_big:
        return _fail(rel, None, h, f"ファイルサイズが上限({get_settings().max_upload_mb}MB)を超えています。")
    manual_id = row["manual_id"] if row else None
    if manual_id is not None:
        with get_connection() as conn:
            if conn.execute("SELECT 1 FROM manuals WHERE id=?", (manual_id,)).fetchone() is None:
                manual_id = None
    if manual_id is not None:  # 登録済みのファイル → 更新(失敗の再試行もここ)
        try:
            manual_service.update_manual(manual_id, name, data, admin_id)
        except ManualError as e:
            return _fail(rel, manual_id, h, str(e))
        with get_connection() as conn:
            _save(conn, rel, manual_id, h, "ok", "")
        _log(rel, "更新")
        return "updated"

    # 新規。ファイルの移動・名前変更なら、同じ内容の「ファイルがなくなった記録」を引き継ぐ
    moved = _find_moved(rel, h)
    if moved is not None:
        with get_connection() as conn:
            conn.execute("DELETE FROM import_sources WHERE rel_path=?", (rel,))
            conn.execute("UPDATE import_sources SET rel_path=? WHERE id=?", (rel, moved))
        _log(rel, "移動・名前変更を検出。登録済みのマニュアルのまま")
        return "updated"
    category, dept_ids = _folder_settings(rel)
    try:
        manual = manual_service.register_manual(name, data, admin_id, category, dept_ids)
    except ManualError as e:
        return _fail(rel, None, h, str(e))
    if manual["status"] == "error":
        return _fail(rel, manual["id"], h, manual.get("error_message") or "解析に失敗しました。")
    with get_connection() as conn:
        _save(conn, rel, manual["id"], h, "ok", "")
    _log(rel, "新規登録" + (f"・分類: {category}" if category else "") + (f"・部署で制限" if dept_ids else ""))
    return "added"


def _find_moved(rel: str, h: str) -> int | None:
    root = import_root()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, rel_path FROM import_sources WHERE file_hash=? AND manual_id IS NOT NULL AND rel_path<>?",
            (h, rel)).fetchall()
    for r in rows:
        if root is not None and not (root / r["rel_path"]).exists():
            return r["id"]
    return None


def _fail(rel: str, manual_id: int | None, h: str, message: str) -> str:
    with get_connection() as conn:
        _save(conn, rel, manual_id, h, "error", message)
    _log(rel, f"失敗: {message}"[:150])
    return "failed"


def list_sources() -> list[dict]:
    """取り込みの記録の一覧(新しい順)。state: ok / error / missing(フォルダからファイルが消えた) / deleted(マニュアルを削除済み)。"""
    root = import_root()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT i.rel_path, i.manual_id, i.status, i.message, i.imported_at, m.filename FROM import_sources i"
            " LEFT JOIN manuals m ON m.id = i.manual_id ORDER BY i.imported_at DESC, i.id DESC").fetchall()
    out = []
    for r in rows:
        if r["status"] == "error":
            state = "error"
        elif r["manual_id"] is None:
            state = "deleted"
        elif root is not None and not (root / r["rel_path"]).exists():
            state = "missing"
        else:
            state = "ok"
        out.append({"rel_path": r["rel_path"], "manual_id": r["manual_id"], "manual_name": r["filename"] or "",
                    "state": state, "message": r["message"], "imported_at": r["imported_at"]})
    return out


# ---- 定期実行 ----
_stop = threading.Event()
_thread: threading.Thread | None = None


def _loop() -> None:
    _stop.wait(10)  # 起動直後は少し待つ
    while not _stop.is_set():
        try:
            scan()
        except ImportError_ as e:
            log.warning("自動取り込みをスキップ: %s", e)
        except Exception:  # noqa: BLE001
            log.exception("自動取り込みで予期しないエラー")
        _stop.wait(max(1, get_settings().import_interval_minutes) * 60)


def start_background() -> None:
    """IMPORT_DIR が設定されていれば、定期的に取り込むスレッドを始める(1プロセスだけで動かすこと)。"""
    global _thread
    if import_root() is None or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="auto-import", daemon=True)
    _thread.start()


def stop_background() -> None:
    _stop.set()
