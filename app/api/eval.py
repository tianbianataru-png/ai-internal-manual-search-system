"""検索精度の評価データ(自動蓄積)と定期チェック(管理者のみ)。"""
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.services import audit_service, eval_case_service, eval_run_service
from app.services.eval_case_service import EvalCaseError
from app.services.eval_run_service import EvalRunError

router = APIRouter(prefix="/api/eval", tags=["eval"], dependencies=[Depends(require_admin)])


class ExpectIn(BaseModel):
    expect: list[str] | None = Field(default=None, max_length=10)


class CaseIn(BaseModel):
    question: str
    expect: list[str] = Field(default_factory=list, max_length=10)  # 空なら「資料にない質問」


def _short(text: str) -> str:
    return text if len(text) <= 60 else text[:60] + "…"


def _wrap(fn, *a):
    try:
        return fn(*a)
    except (EvalCaseError, EvalRunError) as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))


@router.get("/status")
def status():
    return eval_run_service.status()


@router.get("/cases")
def cases(status: str | None = None):
    return _wrap(eval_case_service.list_cases, status)


@router.post("/collect")
def collect():
    """「役に立った」と評価された回答から、評価データの候補を集める(新しい回答は評価した時点で自動で追加される)。"""
    return {"added": eval_case_service.collect()}


@router.post("/cases", status_code=201)
def add_case(body: CaseIn, request: Request, admin: dict = Depends(require_admin)):
    c = _wrap(eval_case_service.add_manual, body.question, body.expect)
    audit_service.record("eval_case_add", request, user=admin, detail=_short(c["question"]))
    return c


@router.post("/cases/{case_id}/approve")
def approve(case_id: int, body: ExpectIn, request: Request, admin: dict = Depends(require_admin)):
    c = _wrap(eval_case_service.approve, case_id, body.expect)
    audit_service.record("eval_case_approve", request, user=admin, detail=_short(c["question"]))
    return c


@router.post("/cases/{case_id}/reject")
def reject(case_id: int, request: Request, admin: dict = Depends(require_admin)):
    c = _wrap(eval_case_service.set_status, case_id, "rejected")
    audit_service.record("eval_case_reject", request, user=admin, detail=_short(c["question"]))
    return c


@router.post("/cases/{case_id}/reset")
def reset(case_id: int):
    """採用・不採用を取り消して、未確認の候補に戻す。"""
    return _wrap(eval_case_service.set_status, case_id, "candidate")


@router.delete("/cases/{case_id}", status_code=204)
def delete(case_id: int, request: Request, admin: dict = Depends(require_admin)):
    c = _wrap(eval_case_service._get, case_id)
    _wrap(eval_case_service.delete, case_id)
    audit_service.record("eval_case_delete", request, user=admin, detail=_short(c["question"]))


@router.get("/export.json")
def export():
    """採用した評価データを、python -m app.eval_search に渡せる評価セットとしてダウンロード。"""
    return Response(json.dumps(eval_case_service.approved_cases(), ensure_ascii=False, indent=2),
                    media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=my_eval.json"})


@router.post("/run")
def run(admin: dict = Depends(require_admin)):
    """採用した評価データで、今すぐ検索精度を測る(質問ごとにベクトル化などの料金がかかる)。"""
    return _wrap(eval_run_service.run)


@router.post("/baseline")
def baseline(request: Request, admin: dict = Depends(require_admin)):
    b = _wrap(eval_run_service.set_baseline)
    audit_service.record("eval_baseline", request, user=admin, detail="直近の結果を基準値にした")
    return {"saved_at": b["saved_at"]}
