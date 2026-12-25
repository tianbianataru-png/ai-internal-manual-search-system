"""担当者への転送。転送は誰でもできる(自分の質問のみ)。一覧・回答・対応済みは管理者だけ。"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.api.deps import get_current_user, require_admin
from app.services import asker_notify_service, audit_service, escalation_service
from app.services.escalation_service import EscalationError

router = APIRouter(prefix="/api/escalations", tags=["escalations"])


class EscalateIn(BaseModel):
    history_id: int
    note: str = Field("", max_length=escalation_service.MAX_NOTE)


class AnswerIn(BaseModel):
    answer: str = Field(..., max_length=escalation_service.MAX_ANSWER)


def _http(e: EscalationError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=str(e))


@router.get("/status")
def status(user: dict = Depends(get_current_user)):
    """転送が使えるか(画面のボタンを出すかどうか)。"""
    return {"enabled": escalation_service.enabled()}


@router.get("/unread")
def unread(user: dict = Depends(get_current_user)):
    """自分に届いた、まだ開いていない担当者の回答の件数。"""
    return {"count": escalation_service.unread_count(user["id"])}


@router.post("", status_code=201)
def create(body: EscalateIn, request: Request, user: dict = Depends(get_current_user)):
    try:
        r = escalation_service.create(body.history_id, user, body.note)
    except EscalationError as e:
        raise _http(e)
    audit_service.record("escalate", request, user=user, detail=f"#{r['id']} 送信: {'、'.join(r['sent']) or 'なし'}"
                         + (f" / 失敗: {'、'.join(r['failed'])}" if r["failed"] else ""))
    # 利用者には、送り先の失敗理由などの内部情報は返さない
    return {"id": r["id"], "sent": bool(r["sent"]), "created_at": r["created_at"]}


@router.get("", dependencies=[Depends(require_admin)])
def list_escalations(status: str | None = Query(None, pattern="^(open|done)$")):
    return escalation_service.list_all(status)


@router.put("/{escalation_id}/answer")
def answer(escalation_id: int, body: AnswerIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        r = escalation_service.answer(escalation_id, admin, body.answer)
    except EscalationError as e:
        raise _http(e)
    audit_service.record("escalate_answer", request, user=admin, detail=f"#{escalation_id} {r['username']} へ回答")
    asker_notify_service.escalation_answered(escalation_id, admin)
    return r


@router.post("/{escalation_id}/resolve")
def resolve(escalation_id: int, request: Request, admin: dict = Depends(require_admin)):
    try:
        r = escalation_service.resolve(escalation_id, admin)
    except EscalationError as e:
        raise _http(e)
    audit_service.record("escalate_resolve", request, user=admin, detail=f"#{escalation_id}")
    return r
