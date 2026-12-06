"""自動取り込み(共有フォルダ監視)の状況と手動実行(管理者のみ)。設定は .env の IMPORT_DIR。"""
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.api.deps import require_admin
from app.services import import_service

router = APIRouter(prefix="/api/imports", tags=["imports"], dependencies=[Depends(require_admin)])


class ScanIn(BaseModel):
    retry_failed: bool = False


@router.get("")
def get_status():
    return {**import_service.status(), "sources": import_service.list_sources()}


@router.post("/scan")
async def scan_now(body: ScanIn | None = None):
    """今すぐ取り込みフォルダを調べる(retry_failed=true で、失敗したファイルも再試行する)。"""
    try:
        return await run_in_threadpool(import_service.scan, bool(body and body.retry_failed))
    except import_service.ImportError_ as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
