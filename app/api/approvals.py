"""回答の承認(管理者のみ)。「要承認」のマニュアルを出典にした回答を、確認して承認・却下する。"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.services import approval_service, asker_notify_service, audit_service
from app.services.approval_service import ApprovalError

router = APIRouter(prefix="/api/approvals", tags=["approvals"])


class DecisionIn(BaseModel):
    comment: str = Field("", max_length=approval_service.MAX_COMMENT)


def _http(e: ApprovalError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=str(e))


@router.get("")
def list_approvals(status: str = Query("pending", description="pending / approved / rejected / all"), admin: dict = Depends(require_admin)):
    return approval_service.list_items(status)


@router.get("/count")
def count(admin: dict = Depends(require_admin)):
    return {"pending": approval_service.pending_count()}


@router.post("/{history_id}/approve")
def approve(history_id: int, body: DecisionIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        item = approval_service.decide(history_id, True, admin, body.comment)
    except ApprovalError as e:
        raise _http(e)
    audit_service.record("answer_approve", request, user=admin, detail=f"質問: {item['question'][:60]}({item['username']})")
    asker_notify_service.approval_decided(history_id, admin)
    return item


@router.post("/{history_id}/reject")
def reject(history_id: int, body: DecisionIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        item = approval_service.decide(history_id, False, admin, body.comment)
    except ApprovalError as e:
        raise _http(e)
    audit_service.record("answer_reject", request, user=admin, detail=f"質問: {item['question'][:60]}({item['username']})")
    asker_notify_service.approval_decided(history_id, admin)
    return item
