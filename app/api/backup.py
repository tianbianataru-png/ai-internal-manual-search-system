"""バックアップのダウンロード(管理者のみ)。復元はサーバーを止めてコマンドで行う(README参照)。"""
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.api.deps import require_admin
from app.services import audit_service, backup_auto_service, backup_service

router = APIRouter(prefix="/api/backup", tags=["backup"])


@router.get("/download")
def download_backup(request: Request, admin: dict = Depends(require_admin)):
    """DB・元ファイル・検索データをまとめたZIPを作ってダウンロードさせる。"""
    tmp = Path(tempfile.mkdtemp(prefix="backup_"))
    name = f"backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    try:
        manifest = backup_service.create_backup(tmp / name)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(status_code=500, detail="バックアップの作成に失敗しました。")
    audit_service.record("backup", request, user=admin, detail=f"元ファイル{manifest['files']}件・検索データ{manifest['chunks']}件")
    return FileResponse(tmp / name, media_type="application/zip", filename=name,
                        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True))


# ---- 自動バックアップ(保存先に溜まったバックアップの確認・今すぐ実行・復元の試し) ----
@router.get("/auto")
def auto_status(admin: dict = Depends(require_admin)):
    return backup_auto_service.status()


@router.post("/auto/run")
def auto_run(admin: dict = Depends(require_admin)):
    """今すぐバックアップを作って、復元の試しまで行う(時間がかかることがある)。"""
    try:
        return backup_auto_service.run_backup("manual")
    except backup_auto_service.AutoBackupError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/auto/verify/{name}")
def auto_verify(name: str, request: Request, admin: dict = Depends(require_admin)):
    """保存してあるバックアップを、復元できるか試す(本番のデータには触れない)。"""
    try:
        path = backup_auto_service.resolve_file(name)
    except backup_auto_service.AutoBackupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    r = backup_auto_service.verify_backup(path)
    audit_service.record("backup_verify", request, user=admin, detail=f"{name}: {'合格' if r['ok'] else '不合格'}")
    return r


@router.get("/auto/files/{name}")
def auto_download(name: str, request: Request, admin: dict = Depends(require_admin)):
    try:
        path = backup_auto_service.resolve_file(name)
    except backup_auto_service.AutoBackupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    audit_service.record("backup", request, user=admin, detail=f"保存済みの {name} をダウンロード")
    return FileResponse(path, media_type="application/zip", filename=name)
