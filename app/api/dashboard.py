"""利用状況ダッシュボード(管理者のみ)。"""
from fastapi import APIRouter, Depends, Query

from app.api.deps import require_admin
from fastapi import HTTPException

from app.services import dashboard_service, weekly_report_service

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"], dependencies=[Depends(require_admin)])


@router.get("")
def dashboard(days: int = Query(30, description="集計する期間(日)。7 / 30 / 90")):
    return dashboard_service.summary(days)


@router.get("/weekly-report")
def weekly_report_status():
    """週次レポートの設定状況(通知先・送信時期・最後に送った日時)。"""
    return weekly_report_service.status()


@router.post("/weekly-report/send")
def weekly_report_send():
    """週次レポートを今すぐ送る(通知先は見直し期限の通知と同じ)。"""
    try:
        return weekly_report_service.send(by="管理者(手動)")
    except weekly_report_service.ReportError as e:
        raise HTTPException(status_code=400, detail=str(e))
