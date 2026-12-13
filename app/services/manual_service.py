"""マニュアルの登録(検証→保存→解析→ベクトル化→DB保存)・一覧・削除。"""
import sqlite3
import uuid
from datetime import date, timedelta
from pathlib import Path

from app.chunking import split_sections
from app.config import get_settings
from app.db import vector_store
from app.db.database import get_connection
from app.parsers import ParseError, parse_file
from app.services import department_service, ocr
from app.services.embedding import EmbeddingError, embed_texts


class ManualError(Exception):
    """利用者に見せてよいエラー。status_code は HTTP の応答コード。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


MAX_CATEGORY = 30
REVIEW_ALERT_DAYS = 30  # 見直し期限の何日前から「もうすぐ期限」として知らせるか
MAX_OLD_VERSIONS = 5  # 差し替え前の古い版を、マニュアルごとに何版まで残すか(超えたら古い順に元ファイルごと消す)


def normalize_category(category: str | None) -> str:
    """前後の空白を除く。空なら「未分類」。長すぎる場合はエラー。"""
    c = (category or "").strip()
    if len(c) > MAX_CATEGORY:
        raise ManualError(f"分類は{MAX_CATEGORY}文字以内で入力してください。")
    return c


def validate_upload(filename: str, data: bytes) -> str:
    """形式とサイズを検証し、拡張子(ドットなし・小文字)を返す。"""
    s = get_settings()
    ext = Path(filename or "").suffix.lower().lstrip(".")
    allowed = [e.strip() for e in s.allowed_extensions.split(",")]
    if ext not in allowed:
        raise ManualError(f"未対応のファイル形式です。対応形式: {', '.join(allowed)}")
    if not data:
        raise ManualError("空のファイルです。")
    if len(data) > s.max_upload_mb * 1024 * 1024:
        raise ManualError(f"ファイルサイズが上限({s.max_upload_mb}MB)を超えています。", 413)
    return ext


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d.pop("stored_path", None)
    d.pop("user_id", None)
    return d


def _prune_versions(conn: sqlite3.Connection, manual_id: int) -> list[str]:
    """古い版が MAX_OLD_VERSIONS を超えた分を、古い順にDBから消す。消す元ファイルのパスを返す(コミット後に削除する)。"""
    rows = conn.execute(
        "SELECT id, stored_path FROM manual_versions WHERE manual_id=? ORDER BY version DESC", (manual_id,)
    ).fetchall()
    extra = rows[MAX_OLD_VERSIONS:]
    for r in extra:
        conn.execute("DELETE FROM manual_versions WHERE id=?", (r["id"],))
    return [r["stored_path"] for r in extra]


def embedding_input(display_name: str, text: str) -> str:
    """ベクトル化に使う文章。ファイル名(拡張子なし)を前に付けて、どの資料の話かを検索に反映させる。
    保存する本文・出典の表示は元の文章のまま(ベクトル化にだけ使う)。"""
    return f"【{Path(display_name).stem}】\n{text}"


def _chunk_and_embed(stored: Path, display_name: str) -> tuple[list[str], list[list[float]], list[dict]]:
    """ファイルを解析して分割し、ベクトル化する。(texts, embeddings, metadatas) を返す。"""
    sections = parse_file(stored, ocr_page=ocr.get_ocr(), max_ocr_pages=get_settings().ocr_max_pages)
    chunks = split_sections(sections)
    texts = [c.text for c in chunks]
    metas = []
    for c in chunks:
        m = {"filename": display_name}
        if c.page is not None:  # Chroma は None を保存できない
            m["page"] = c.page
        metas.append(m)
    return texts, embed_texts([embedding_input(display_name, t) for t in texts]), metas


def reindex_all() -> list[dict]:
    """登録済み(ready)の全マニュアルを、今の方式で作り直す。元ファイルから再解析・再ベクトル化する(OpenAIの料金がかかる)。
    1件ごとに差し替えるので、失敗したマニュアルは元のまま残る。戻り値は [{id, filename, ok, message}]。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, user_id, filename, stored_path FROM manuals WHERE status='ready' ORDER BY id"
        ).fetchall()
    results = []
    for r in rows:
        try:
            texts, embeddings, metas = _chunk_and_embed(Path(r["stored_path"]), r["filename"])
            if not texts:
                raise ParseError("文章を取り出せませんでした。")
            vector_store.replace_chunks(r["id"], r["user_id"], texts, embeddings, metas)
            with get_connection() as conn:
                conn.execute("UPDATE manuals SET chunk_count=? WHERE id=?", (len(texts), r["id"]))
            results.append({"id": r["id"], "filename": r["filename"], "ok": True, "message": f"{len(texts)}件"})
        except Exception as e:  # noqa: BLE001 - 1件の失敗で全体を止めない
            results.append({"id": r["id"], "filename": r["filename"], "ok": False, "message": str(e) or type(e).__name__})
    return results


def register_manual(filename: str, data: bytes, user_id: int, category: str = "",
                    department_ids: list[int] | None = None) -> dict:
    """マニュアルを登録する(user_id は登録した管理者)。解析に失敗した場合も記録を残し、status='error' で返す。
    department_ids を渡すと、マニュアルの作成と同時に閲覧できる部署を設定する(検索できるようになる前に制限がかかる)。"""
    ext = validate_upload(filename, data)
    category = normalize_category(category)
    s = get_settings()
    s.upload_dir.mkdir(parents=True, exist_ok=True)
    stored = s.upload_dir / f"{uuid.uuid4().hex}.{ext}"
    stored.write_bytes(data)
    display_name = Path(filename).name

    with get_connection() as conn:
        manual_id = conn.execute(
            "INSERT INTO manuals(user_id, filename, stored_path, file_type, file_size, category) VALUES (?,?,?,?,?,?)",
            (user_id, display_name, str(stored), ext, len(data), category),
        ).lastrowid
        for did in department_ids or []:
            conn.execute("INSERT INTO manual_departments(manual_id, department_id) VALUES (?,?)", (manual_id, did))

    status, chunk_count, error = "ready", 0, None
    try:
        texts, embeddings, metas = _chunk_and_embed(stored, display_name)
        vector_store.add_chunks(manual_id, user_id, texts, embeddings, metas)
        chunk_count = len(texts)
    except (ParseError, EmbeddingError) as e:
        status, error = "error", str(e)
    except Exception:
        status, error = "error", "予期しないエラーが発生しました。"
    if status == "error":
        vector_store.delete_manual(manual_id)  # 中途半端なデータを残さない

    with get_connection() as conn:
        conn.execute(
            "UPDATE manuals SET status=?, chunk_count=?, error_message=? WHERE id=?",
            (status, chunk_count, error, manual_id),
        )
        row = conn.execute("SELECT * FROM manuals WHERE id=?", (manual_id,)).fetchone()
    return department_service.attach_to_manuals([_row_to_dict(row)])[0]


def _remove_file(path) -> None:
    """ファイルを消す。消せなくても(使用中など)本来の処理は失敗にしない。"""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def update_manual(manual_id: int, filename: str, data: bytes, user_id: int) -> tuple[dict, str]:
    """登録済みマニュアルを新しいファイルで差し替える(IDはそのまま)。

    新しいファイルの解析とベクトル化が成功してから入れ替えるので、失敗しても元のマニュアルは変わらない。
    解析に失敗して「エラー」状態になっていたマニュアルの再登録にも使える。
    戻り値は (更新後の情報, 差し替え前のファイル名)。
    """
    ext = validate_upload(filename, data)
    with get_connection() as conn:
        old = conn.execute("SELECT * FROM manuals WHERE id=?", (manual_id,)).fetchone()
    if old is None:
        raise ManualError("マニュアルが見つかりません。", 404)

    s = get_settings()
    s.upload_dir.mkdir(parents=True, exist_ok=True)
    stored = s.upload_dir / f"{uuid.uuid4().hex}.{ext}"
    stored.write_bytes(data)
    display_name = Path(filename).name
    try:
        try:
            texts, embeddings, metas = _chunk_and_embed(stored, display_name)
        except ParseError as e:
            raise ManualError(f"ファイルを解析できませんでした: {e}")
        except EmbeddingError as e:
            raise ManualError(str(e), 502)
        if not texts:
            raise ManualError("ファイルから文章を取り出せませんでした。")
        try:
            vector_store.replace_chunks(manual_id, user_id, texts, embeddings, metas)
        except Exception:
            raise ManualError("検索データの更新に失敗しました。もう一度お試しください。", 500)
        with get_connection() as conn:
            # 差し替え前の版は、元ファイルごと「古い版」として残す(エラー状態だった版は、使えないので残さない)
            keep_old = old["status"] == "ready"
            if keep_old:
                conn.execute(
                    "INSERT INTO manual_versions(manual_id, version, user_id, filename, stored_path, file_type, file_size, uploaded_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (manual_id, old["version"], old["user_id"], old["filename"], old["stored_path"], old["file_type"],
                     old["file_size"], old["updated_at"] or old["created_at"]),
                )
            conn.execute(
                "UPDATE manuals SET user_id=?, filename=?, stored_path=?, file_type=?, file_size=?,"
                " status='ready', chunk_count=?, error_message=NULL, version=version+1,"
                " updated_at=datetime('now','localtime') WHERE id=?",
                (user_id, display_name, str(stored), ext, len(data), len(texts), manual_id),
            )
            pruned = _prune_versions(conn, manual_id)
            row = conn.execute("SELECT * FROM manuals WHERE id=?", (manual_id,)).fetchone()
    except Exception:
        _remove_file(stored)  # 失敗したら、保存した新ファイルは残さない
        raise
    if not keep_old:
        _remove_file(old["stored_path"])
    for path in pruned:
        _remove_file(path)
    return department_service.attach_to_manuals([_row_to_dict(row)])[0], old["filename"]


def list_versions(manual_id: int) -> list[dict]:
    """版の一覧(新しい版が先)。先頭が現在の版(current=True)。古い版はダウンロード・復元できる。"""
    with get_connection() as conn:
        cur = conn.execute("SELECT * FROM manuals WHERE id=?", (manual_id,)).fetchone()
        if cur is None:
            raise ManualError("マニュアルが見つかりません。", 404)
        olds = conn.execute(
            "SELECT v.*, u.username FROM manual_versions v LEFT JOIN users u ON u.id = v.user_id"
            " WHERE v.manual_id=? ORDER BY v.version DESC", (manual_id,)
        ).fetchall()
        cur_user = conn.execute("SELECT username FROM users WHERE id=?", (cur["user_id"],)).fetchone()
    out = [{
        "version": cur["version"], "current": True, "filename": cur["filename"], "file_size": cur["file_size"],
        "uploaded_at": cur["updated_at"] or cur["created_at"], "username": cur_user["username"] if cur_user else "",
    }]
    out += [{
        "version": r["version"], "current": False, "filename": r["filename"], "file_size": r["file_size"],
        "uploaded_at": r["uploaded_at"], "username": r["username"] or "",
    } for r in olds]
    return out


def get_version_file(manual_id: int, version: int) -> tuple[Path, str]:
    """古い版の元ファイルのパスと、そのファイル名。"""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT filename, stored_path FROM manual_versions WHERE manual_id=? AND version=?", (manual_id, version)
        ).fetchone()
    if row is None or not Path(row["stored_path"]).is_file():
        raise ManualError("その版が見つかりません。", 404)
    return Path(row["stored_path"]), row["filename"]


def restore_version(manual_id: int, version: int, user_id: int) -> tuple[dict, str, int]:
    """古い版の内容に戻す。戻した内容は「新しい版」として登録され(版番号は増える)、今の版は古い版として残る。
    戻り値は (更新後の情報, 戻す前のファイル名, 戻した版の番号)。"""
    path, name = get_version_file(manual_id, version)
    data = path.read_bytes()
    manual, old_name = update_manual(manual_id, name, data, user_id)
    return manual, old_name, version


def set_category(manual_id: int, category: str) -> tuple[str, str]:
    """分類を変更する(検索データは変えない)。戻り値は (ファイル名, 新しい分類)。"""
    category = normalize_category(category)
    with get_connection() as conn:
        row = conn.execute("SELECT filename FROM manuals WHERE id=?", (manual_id,)).fetchone()
        if row is None:
            raise ManualError("マニュアルが見つかりません。", 404)
        conn.execute("UPDATE manuals SET category=? WHERE id=?", (category, manual_id))
    return row["filename"], category


def set_review_due(manual_id: int, review_due: str | None) -> tuple[str, str | None]:
    """見直し期限(YYYY-MM-DD)を設定する。空・Noneで解除。戻り値は (ファイル名, 新しい期限)。"""
    value = (review_due or "").strip()
    if value:
        try:
            value = date.fromisoformat(value).isoformat()
        except ValueError:
            raise ManualError("期限は YYYY-MM-DD の形式で入力してください。")
    with get_connection() as conn:
        row = conn.execute("SELECT filename FROM manuals WHERE id=?", (manual_id,)).fetchone()
        if row is None:
            raise ManualError("マニュアルが見つかりません。", 404)
        conn.execute("UPDATE manuals SET review_due=? WHERE id=?", (value or None, manual_id))
    return row["filename"], value or None


def review_alerts(today: date | None = None) -> dict:
    """見直し期限が切れている / もうすぐ切れるマニュアルを返す(期限の近い順)。"""
    today = today or date.today()
    limit = (today + timedelta(days=REVIEW_ALERT_DAYS)).isoformat()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, filename, category, review_due FROM manuals "
            "WHERE review_due IS NOT NULL AND review_due <= ? ORDER BY review_due, id", (limit,)).fetchall()
    overdue, soon = [], []
    for r in rows:
        days_left = (date.fromisoformat(r["review_due"]) - today).days
        item = {**dict(r), "days_left": days_left}
        (overdue if days_left < 0 else soon).append(item)
    return {"overdue": overdue, "soon": soon, "alert_days": REVIEW_ALERT_DAYS}


def _add_months(d: date, months: int) -> date:
    """d の months か月後(月末を超える日は、その月の末日にする)。"""
    idx = d.year * 12 + (d.month - 1) + months
    year, month = divmod(idx, 12)
    month += 1
    last = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    return date(year, month, min(d.day, last))


def mark_reviewed(manual_id: int, months: int, today: date | None = None) -> tuple[str, str]:
    """「見直し完了」: 次の見直し期限を、今日から months か月後にする。戻り値は (ファイル名, 新しい期限)。"""
    if not 1 <= months <= 60:
        raise ManualError("期間は1〜60か月で指定してください。")
    due = _add_months(today or date.today(), months).isoformat()
    return set_review_due(manual_id, due)[0], due


def stale_warnings(sources: list[dict], today: date | None = None) -> list[dict]:
    """回答の出典のうち、見直し期限を過ぎているマニュアルを返す(内容が古い可能性があるため、利用者に注意を出す)。
    {manual_id, manual_name, review_due}。出典の並び順で、同じマニュアルは1件。"""
    ids = list(dict.fromkeys(s["manual_id"] for s in sources if s.get("manual_id") is not None))
    if not ids:
        return []
    today_s = (today or date.today()).isoformat()
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT id, filename, review_due FROM manuals WHERE review_due IS NOT NULL AND review_due < ? "
            f"AND id IN ({','.join('?' * len(ids))})", [today_s, *ids]).fetchall()
    by_id = {r["id"]: r for r in rows}
    return [{"manual_id": i, "manual_name": by_id[i]["filename"], "review_due": by_id[i]["review_due"]}
            for i in ids if i in by_id]


def manual_ids_in_category(category: str) -> list[int]:
    """指定した分類の、検索できる状態のマニュアルIDを返す。"""
    with get_connection() as conn:
        rows = conn.execute("SELECT id FROM manuals WHERE category=? AND status='ready'", (category,)).fetchall()
    return [r["id"] for r in rows]


def list_manuals(for_user_id: int | None = None) -> list[dict]:
    """マニュアルの一覧。for_user_id を渡すと、そのユーザーが見られるものだけ(管理者は全部。部署の制限は department_service)。
    登録・削除は管理者だけ(API側で制限)。"""
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM manuals ORDER BY id DESC").fetchall()
    out = department_service.attach_to_manuals([_row_to_dict(r) for r in rows])
    if for_user_id is not None:
        allowed = department_service.accessible_manual_ids(for_user_id)
        if allowed is not None:
            out = [m for m in out if m["id"] in set(allowed)]
    return out


def get_file(manual_id: int) -> tuple[Path, str]:
    """ダウンロード用に、保存されているファイルのパスと元のファイル名を返す。"""
    with get_connection() as conn:
        row = conn.execute("SELECT filename, stored_path FROM manuals WHERE id=?", (manual_id,)).fetchone()
    if row is None or not Path(row["stored_path"]).is_file():
        raise ManualError("マニュアルが見つかりません。", 404)
    return Path(row["stored_path"]), row["filename"]


def delete_manual(manual_id: int) -> None:
    """ファイル・検索データ・DB記録をすべて削除する。"""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT stored_path FROM manuals WHERE id=?", (manual_id,)
        ).fetchone()
        if row is None:
            raise ManualError("マニュアルが見つかりません。", 404)
        old_paths = [r["stored_path"] for r in conn.execute(
            "SELECT stored_path FROM manual_versions WHERE manual_id=?", (manual_id,))]
        vector_store.delete_manual(manual_id)
        conn.execute("DELETE FROM manual_versions WHERE manual_id=?", (manual_id,))
        conn.execute("DELETE FROM manuals WHERE id=?", (manual_id,))
    Path(row["stored_path"]).unlink(missing_ok=True)
    for path in old_paths:
        _remove_file(path)
