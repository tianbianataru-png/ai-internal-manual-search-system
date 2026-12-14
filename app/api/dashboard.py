"""利用状況ダッシュボード(管理者のみ)。"""
from fastapi import APIRouter, Depends, Query

from app.api.deps import require_admin
from app.services import dashboard_service

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"], dependencies=[Depends(require_admin)])


@router.get("")
def dashboard(days: int = Query(30, description="集計する期間(日)。7 / 30 / 90")):
    return dashboard_service.summary(days)
