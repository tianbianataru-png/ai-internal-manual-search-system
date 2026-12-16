"""操作ログの閲覧(管理者のみ)。"""
import csv
import io
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from fastapi.responses import Response

from app.api.deps import require_admin
from app.core.csv_util import cell
from app.schemas.audit import AuditLogOut
from app.services import audit_service

router = APIRouter(prefix="/api/audit", tags=["audit"], dependencies=[Depends(require_admin)])


def _check(action: str | None, date_from: str | None, date_to: str | None) -> None:
    if action and action not in audit_service.ACTIONS:
        raise HTTPException(status_code=400, detail="操作の種類が正しくありません。")
    for d in (date_from, date_to):
        if d:
            try:
                datetime.strptime(d, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(status_code=400, detail="日付は YYYY-MM-DD で指定してください。")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="期間の開始日が終了日より後になっています。")


@router.get("", response_model=list[AuditLogOut])
def list_logs(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0), action: str | None = None,
              username: str | None = None, date_from: str | None = None, date_to: str | None = None,
              keyword: str | None = None):
    _check(action, date_from, date_to)
    return audit_service.list_logs(limit, offset, action, username, date_from, date_to, keyword)


@router.get("/verify")
def verify_logs():
    """ログが書き換え・削除されていないかを確かめる(ハッシュのつながりの検証)。"""
    return audit_service.verify()


@router.get("/export.csv")
def export_logs(action: str | None = None, username: str | None = None, date_from: str | None = None,
                date_to: str | None = None, keyword: str | None = None):
    """操作ログをCSVでダウンロード(絞り込み可。新しい順で最大5000件)。"""
    _check(action, date_from, date_to)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["日時", "操作", "ユーザー", "内容", "IPアドレス"])
    for r in audit_service.list_logs(5000, 0, action, username, date_from, date_to, keyword):
        w.writerow([r["created_at"], r["action"], cell(r["username"]), cell(r["detail"]), r["ip"]])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=audit.csv"})
