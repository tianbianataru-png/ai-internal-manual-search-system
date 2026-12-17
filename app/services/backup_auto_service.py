"""バックアップの自動化: 毎日決まった時刻にバックアップを作り、復元できるかを検査し、古いものを整理する。

- 保存先は BACKUP_DIR(空なら data/backups)。サーバー本体とは別のディスク・共有フォルダを指定すると、故障に強くなる。
- できたZIPは、すぐに「復元の試し」(下の verify_backup)にかけ、合格したものだけを保存する。
  試しは本番のデータには触れず、一時フォルダの中でDB・検索データ・元ファイルの揃いを確かめる。
- 古いバックアップは、直近 BACKUP_KEEP_DAILY 個と、直近 BACKUP_KEEP_MONTHLY か月分の「月初めの1個」を残して消す。
- 失敗したら、見直し期限の通知と同じ Slack / Teams のWebhook(REVIEW_NOTIFY_*)に知らせる。
- 実行した日時・失敗の理由は app_state に残すので、再起動しても続く。1つのプロセスで動かす前提。
バックアップにはパスワードのハッシュなどの秘密が含まれるので、保存先は管理者だけが読める場所にすること。
"""
import gc
import json
import logging
import re
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from app.config import get_settings
from app.db.database import get_connection
from app.services import audit_service, backup_service, review_notify_service

log = logging.getLogger(__name__)

STATE_KEY = "backup_auto_state"
NAME_RE = re.compile(r"^backup-(\d{8})-(\d{6})\.zip$")
CHECK_INTERVAL_SECONDS = 300
RETRY_AFTER_FAILURE = timedelta(hours=1)  # 失敗したあと、次に自動で試すまでの間隔
PARTIAL_MAX_AGE = timedelta(days=1)

_lock = threading.Lock()


class AutoBackupError(Exception):
    """利用者に見せてよいエラー。"""


def backup_dir() -> Path:
    s = get_settings()
    return Path(s.backup_dir) if s.backup_dir.strip() else s.data_dir / "backups"


def enabled() -> bool:
    return get_settings().backup_auto_enabled


# ---- 状態 ----
def _get_state() -> dict:
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM app_state WHERE key=?", (STATE_KEY,)).fetchone()
    try:
        return json.loads(row["value"]) if row else {}
    except ValueError:
        return {}


def _update_state(**kw) -> None:
    state = _get_state()
    state.update(kw)
    with get_connection() as conn:
        conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (STATE_KEY, json.dumps(state, ensure_ascii=False)))


def _fmt(dt: datetime | None) -> str | None:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


def _parse_dt(v) -> datetime | None:
    try:
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


# ---- 復元の試し ----
def verify_backup(zip_path: Path) -> dict:
    """バックアップZIPが復元できる状態かを、本番のデータに触れずに確かめる。

    確かめること: ZIPが壊れていない / DBが開けて整合性がある / 検索データを一時フォルダに書き戻せて件数が合う /
    DBが指す元ファイルが入っている(欠けは警告。元ファイルがなくてもDB・検索データは復元できるので、保存は止めない)。
    戻り値: {ok, problems, warnings, users, manuals, files, chunks}
    """
    problems: list[str] = []
    warnings: list[str] = []
    info = {"users": 0, "manuals": 0, "files": 0, "chunks": 0}
    tmp = Path(tempfile.mkdtemp(prefix="backup_verify_"))
    try:
        if not zipfile.is_zipfile(zip_path):
            return {"ok": False, "problems": ["ZIPファイルとして読み込めません。"], "warnings": [], **info}
        with zipfile.ZipFile(zip_path) as z:
            bad = z.testzip()
            if bad:
                return {"ok": False, "problems": [f"ZIPの中のファイルが壊れています: {bad}"], "warnings": [], **info}
            try:
                backup_service._safe_members(z)
            except backup_service.BackupError as e:
                return {"ok": False, "problems": [str(e)], "warnings": [], **info}
            names = set(z.namelist())
            if not {"manifest.json", "app.db", "chunks.json"} <= names:
                return {"ok": False, "problems": ["バックアップの形式が正しくありません(必要なファイルがありません)。"], "warnings": [], **info}
            manifest = json.loads(z.read("manifest.json"))
            if manifest.get("format") != backup_service.FORMAT_VERSION:
                return {"ok": False, "problems": ["対応していない形式のバックアップです。"], "warnings": [], **info}
            uploads = {Path(n).name for n in names if n.startswith("uploads/") and not n.endswith("/")}
            info["files"] = len(uploads)

            # DB: 開けて、整合性があり、指している元ファイルが揃っているか
            db = tmp / "app.db"
            db.write_bytes(z.read("app.db"))
            with closing(sqlite3.connect(db)) as conn:
                conn.row_factory = sqlite3.Row
                res = conn.execute("PRAGMA integrity_check").fetchone()[0]
                if res != "ok":
                    problems.append(f"DBの整合性に問題があります({res})。")
                info["users"] = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                info["manuals"] = conn.execute("SELECT COUNT(*) FROM manuals").fetchone()[0]
                missing = [Path(r[0]).name for r in conn.execute("SELECT stored_path FROM manuals UNION SELECT stored_path FROM manual_versions")
                           if Path(r[0]).name not in uploads]
            if missing:
                warnings.append(f"元ファイルが{len(missing)}件、バックアップに入っていません(例: {missing[0]})。サーバー上で元ファイルが失われている可能性があります。")

            # 検索データ: 一時フォルダのChromaに実際に書き戻して、件数が合うか
            chunks = json.loads(z.read("chunks.json").decode("utf-8"))
            info["chunks"] = len(chunks["ids"])
            if info["chunks"] != manifest.get("chunks"):
                problems.append("検索データの件数が、記録(manifest)と合いません。")
            try:
                _trial_restore_chunks(chunks, tmp / "chroma")
            except Exception as e:  # noqa: BLE001
                problems.append(f"検索データを書き戻せませんでした({type(e).__name__})。")
    except Exception as e:  # noqa: BLE001  壊れたZIPなど。理由の型だけ残す
        log.exception("バックアップの検査で予期しないエラー")
        problems.append(f"検査中にエラーが起きました({type(e).__name__})。")
    finally:
        gc.collect()
        shutil.rmtree(tmp, ignore_errors=True)
    return {"ok": not problems, "problems": problems, "warnings": warnings, **info}


def _trial_restore_chunks(chunks: dict, path: Path) -> None:
    import chromadb

    client = chromadb.PersistentClient(path=str(path))
    try:
        col = client.get_or_create_collection(name="manual_chunks", metadata={"hnsw:space": "cosine"})
        n = len(chunks["ids"])
        for i in range(0, n, backup_service.BATCH):
            sl = slice(i, i + backup_service.BATCH)
            col.add(ids=chunks["ids"][sl], documents=chunks["documents"][sl],
                    metadatas=chunks["metadatas"][sl], embeddings=chunks["embeddings"][sl])
        if col.count() != n:
            raise RuntimeError("件数が合いません")
    finally:
        try:
            client._system.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            from chromadb.api.shared_system_client import SharedSystemClient
            SharedSystemClient.clear_system_cache()
        except Exception:  # noqa: BLE001
            pass


# ---- 一覧・整理 ----
def _created_at(name: str) -> datetime | None:
    m = NAME_RE.match(name)
    return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S") if m else None


def list_backups() -> list[dict]:
    """保存先のバックアップ(新しい順)。"""
    d = backup_dir()
    if not d.is_dir():
        return []
    rows = []
    for p in d.iterdir():
        dt = _created_at(p.name)
        if dt and p.is_file():
            rows.append({"name": p.name, "created_at": _fmt(dt), "size": p.stat().st_size, "_dt": dt})
    rows.sort(key=lambda r: r["_dt"], reverse=True)
    for r in rows:
        del r["_dt"]
    return rows


def prune(now: datetime | None = None) -> list[str]:
    """古いバックアップを消す。残すのは、直近 BACKUP_KEEP_DAILY 個と、直近 BACKUP_KEEP_MONTHLY か月分の月初めの1個。消した名前を返す。"""
    s = get_settings()
    d = backup_dir()
    if not d.is_dir():
        return []
    now = now or datetime.now()
    for p in d.glob("*.partial"):  # 途中で止まった作りかけを片付ける
        try:
            if now - datetime.fromtimestamp(p.stat().st_mtime) > PARTIAL_MAX_AGE:
                p.unlink()
        except OSError:
            pass
    items = sorted(((dt, p.name) for p in d.iterdir() if p.is_file() and (dt := _created_at(p.name))), reverse=True)
    keep = {name for _, name in items[: max(1, s.backup_keep_daily)]}
    first_of_month: dict[str, str] = {}
    for dt, name in sorted(items):  # 古い順に見て、各月の最初の1個
        first_of_month.setdefault(dt.strftime("%Y%m"), name)
    for month in sorted(first_of_month, reverse=True)[: max(0, s.backup_keep_monthly)]:
        keep.add(first_of_month[month])
    removed = []
    for _, name in items:
        if name not in keep:
            try:
                (d / name).unlink()
                removed.append(name)
            except OSError:
                log.exception("古いバックアップを消せませんでした: %s", name)
    return removed


# ---- 実行 ----
def _notify_failure(reason: str) -> None:
    """失敗を、見直し期限の通知と同じ Slack / Teams に知らせる(通知先がなければ何もしない)。"""
    for channel, url in review_notify_service._urls().items():
        if not url.lower().startswith("https://"):
            continue
        title, lines = "自動バックアップに失敗しました", [reason, "管理画面の「バックアップ」タブで状態を確認してください。"]
        try:
            review_notify_service._post(url, review_notify_service._slack_payload(title, lines) if channel == "Slack"
                                        else review_notify_service._teams_payload(title, lines))
        except Exception:  # noqa: BLE001  通知の失敗でバックアップ処理を止めない(URLは秘密なので出さない)
            log.warning("バックアップ失敗の通知を送れませんでした(%s)", channel)


def run_backup(trigger: str = "auto") -> dict:
    """バックアップを作り、検査に合格したら保存して古いものを整理する。trigger は auto / manual。

    戻り値: {ok, name, size, verify, removed, error}
    """
    if not _lock.acquire(blocking=False):
        raise AutoBackupError("バックアップを作成中です。終わるまでお待ちください。")
    now = datetime.now()
    d = backup_dir()
    name = f"backup-{now.strftime('%Y%m%d-%H%M%S')}.zip"
    partial = d / f"{name}.partial"
    who = "システム" if trigger == "auto" else "管理者(手動)"
    error = ""
    result: dict = {}
    try:
        _update_state(last_attempt=now.isoformat(timespec="seconds"))
        try:
            d.mkdir(parents=True, exist_ok=True)
            backup_service.create_backup(partial)
            verify = verify_backup(partial)
            if not verify["ok"]:
                error = "検査に合格しませんでした: " + " ".join(verify["problems"])
            else:
                partial.replace(d / name)
        except Exception as e:  # noqa: BLE001
            log.exception("自動バックアップに失敗しました")
            verify = {"ok": False, "problems": [], "warnings": [], "users": 0, "manuals": 0, "files": 0, "chunks": 0}
            error = f"作成できませんでした({type(e).__name__}: {str(e)[:100]})。"
        if error:
            partial.unlink(missing_ok=True)
            _update_state(last_error=error, last_error_at=now.isoformat(timespec="seconds"))
            _notify_failure(error)
            audit_service.record("backup_auto", username=who, detail=f"失敗: {error}"[:200])
            return {"ok": False, "name": "", "size": 0, "verify": verify, "removed": [], "error": error}
        removed = prune(now)
        size = (d / name).stat().st_size
        _update_state(last_success=now.isoformat(timespec="seconds"), last_error="", last_error_at="", last_name=name)
        audit_service.record("backup_auto", username=who,
                             detail=f"{name}({size // 1024}KB・資料{verify['manuals']}件・検索データ{verify['chunks']}件・検査OK)"
                             + (f" / 古い{len(removed)}個を整理" if removed else "") + (f" / 警告{len(verify['warnings'])}件" if verify["warnings"] else ""))
        result = {"ok": True, "name": name, "size": size, "verify": verify, "removed": removed, "error": ""}
        return result
    finally:
        _lock.release()


def is_due(now: datetime | None = None) -> bool:
    """今、自動バックアップを作る時期か(毎日 BACKUP_HOUR 時以降、その日の分がまだなら)。"""
    now = now or datetime.now()
    state = _get_state()
    scheduled = now.replace(hour=min(23, max(0, get_settings().backup_hour)), minute=0, second=0, microsecond=0)
    if now < scheduled:
        scheduled -= timedelta(days=1)
    last_ok = _parse_dt(state.get("last_success"))
    if last_ok and last_ok >= scheduled:
        return False
    last_try = _parse_dt(state.get("last_attempt"))
    if state.get("last_error") and last_try and now - last_try < RETRY_AFTER_FAILURE:
        return False  # 失敗が続いても、5分ごとに連続して試さない
    return True


def next_run(now: datetime | None = None) -> datetime | None:
    if not enabled():
        return None
    now = now or datetime.now()
    if is_due(now):
        return now
    scheduled = now.replace(hour=min(23, max(0, get_settings().backup_hour)), minute=0, second=0, microsecond=0)
    return scheduled if scheduled > now else scheduled + timedelta(days=1)


def status() -> dict:
    s = get_settings()
    st = _get_state()
    nxt = next_run()
    return {
        "enabled": s.backup_auto_enabled,
        "dir": str(backup_dir()),
        "hour": s.backup_hour,
        "keep_daily": s.backup_keep_daily,
        "keep_monthly": s.backup_keep_monthly,
        "last_success": _fmt(_parse_dt(st.get("last_success"))),
        "last_error": st.get("last_error") or "",
        "last_error_at": _fmt(_parse_dt(st.get("last_error_at"))),
        "next_run": _fmt(nxt),
        "notify_channels": list(review_notify_service._urls()),
        "backups": list_backups(),
    }


def resolve_file(name: str) -> Path:
    """保存先の中のバックアップのパス。名前の形が違う・ファイルがなければ AutoBackupError(パスの細工を防ぐ)。"""
    if not NAME_RE.match(name or ""):
        raise AutoBackupError("バックアップの名前が正しくありません。")
    p = backup_dir() / name
    if not p.is_file():
        raise AutoBackupError("バックアップが見つかりません。")
    return p


# ---- 定期実行 ----
_stop = threading.Event()
_thread: threading.Thread | None = None


def _loop() -> None:
    _stop.wait(60)  # 起動直後は少し待つ
    while not _stop.is_set():
        try:
            if is_due():
                run_backup("auto")
        except AutoBackupError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("自動バックアップで予期しないエラー")
        _stop.wait(CHECK_INTERVAL_SECONDS)


def start_background() -> None:
    """BACKUP_AUTO_ENABLED=true なら、定期的に調べるスレッドを始める(1プロセスだけで動かすこと)。"""
    global _thread
    if not enabled() or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="backup-auto", daemon=True)
    _thread.start()


def stop_background() -> None:
    _stop.set()
