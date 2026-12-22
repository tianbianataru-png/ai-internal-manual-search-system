"""マニュアル間の重複・矛盾の検出(管理者のみ)。"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.services import audit_service, conflict_service
from app.services.conflict_service import ConflictError

router = APIRouter(prefix="/api/conflicts", tags=["conflicts"])


class DecisionIn(BaseModel):
    comment: str = Field("", max_length=conflict_service.MAX_COMMENT)


def _http(e: ConflictError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=str(e))


@router.get("")
def list_conflicts(status: str = Query("open", description="open / dismissed / resolved / all"),
                   kind: str = Query("", description="duplicate / conflict(空ならどちらも)"),
                   admin: dict = Depends(require_admin)):
    try:
        return conflict_service.list_items(status, kind)
    except ConflictError as e:
        raise _http(e)


@router.get("/count")
def count(admin: dict = Depends(require_admin)):
    return conflict_service.counts()


@router.post("/scan")
async def scan(request: Request, admin: dict = Depends(require_admin)):
    """全マニュアルを検査する。矛盾の判定にはOpenAIの料金がかかる(重複の検出は無料)。"""
    try:
        result = await run_in_threadpool(conflict_service.scan)
    except ConflictError as e:
        raise _http(e)
    audit_service.record("conflict_scan", request, user=admin,
                         detail=f"重複{result['duplicates']}件・矛盾の新規{result['new_conflicts']}件(AI判定{result['judged']}組)")
    return result


@router.post("/{item_id}/dismiss")
def dismiss(item_id: int, request: Request, body: DecisionIn = DecisionIn(), admin: dict = Depends(require_admin)):
    try:
        info = conflict_service.decide(item_id, "dismiss", admin, body.comment)
    except ConflictError as e:
        raise _http(e)
    audit_service.record("conflict_dismiss", request, user=admin, detail=f"{info['a']} / {info['b']}")
    return {"ok": True}


@router.post("/{item_id}/reopen")
def reopen(item_id: int, request: Request, admin: dict = Depends(require_admin)):
    try:
        info = conflict_service.decide(item_id, "reopen", admin)
    except ConflictError as e:
        raise _http(e)
    audit_service.record("conflict_reopen", request, user=admin, detail=f"{info['a']} / {info['b']}")
    return {"ok": True}
