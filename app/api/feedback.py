"""回答の評価の集計(管理者のみ)。"""
import csv
import io
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from app.api.deps import require_admin
from app.core.csv_util import cell as _cell
from app.schemas.history import CostSummary, DraftOut, DraftRegisterIn, FeedbackSummary, ManualUsage, RecheckOut, ResolvedUnanswered, Unanswered, UnansweredGroup, UnansweredKey, Usage
from app.services import audit_service, department_service, draft_service, history_service, qa_service, usage_service
from app.services.department_service import DepartmentError
from app.services.draft_service import DraftError
from app.services.embedding import EmbeddingError
from app.schemas.manual import ManualOut
from app.services.history_service import HistoryError

router = APIRouter(prefix="/api/feedback", tags=["feedback"], dependencies=[Depends(require_admin)])


@router.get("/summary", response_model=FeedbackSummary)
def summary():
    return history_service.feedback_summary()


@router.get("/unanswered", response_model=Unanswered)
def unanswered():
    """資料が見つからず回答できなかった質問の一覧(マニュアルの不足を見つける手がかり)。"""
    return history_service.unanswered()


@router.get("/unanswered/grouped", response_model=list[UnansweredGroup])
def unanswered_grouped():
    """回答できなかった質問を、同じ質問ごとにまとめた一覧(聞かれた回数の多い順)。"""
    return history_service.unanswered_grouped()


def _short(text: str) -> str:
    return text if len(text) <= 60 else text[:60] + "…"


@router.post("/unanswered/resolve", status_code=204)
def resolve_unanswered(body: UnansweredKey, request: Request, admin: dict = Depends(require_admin)):
    """質問を「対応済み」にして、まとめた一覧から外す(あとでまた回答できなかったときは、自動で一覧に戻る)。"""
    try:
        q = history_service.resolve_unanswered(body.question, admin["id"])
    except HistoryError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    audit_service.record("unanswered_resolve", request, user=admin, detail=_short(q))


@router.get("/unanswered/resolved", response_model=list[ResolvedUnanswered])
def resolved_unanswered():
    return history_service.resolved_unanswered()


@router.post("/unanswered/restore", status_code=204)
def restore_unanswered(body: UnansweredKey, request: Request, admin: dict = Depends(require_admin)):
    """「対応済み」を取り消して、一覧に戻す。"""
    try:
        q = history_service.restore_unanswered(body.question)
    except HistoryError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    audit_service.record("unanswered_restore", request, user=admin, detail=_short(q))


@router.post("/unanswered/recheck", response_model=RecheckOut)
def recheck_unanswered(body: UnansweredKey):
    """マニュアルを補ったあとに、この質問の答えになりそうな資料が見つかるかを調べる(検索のみ。回答は作らず、履歴にも残さない)。"""
    try:
        return qa_service.check_answerable(body.question)
    except qa_service.QuestionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except EmbeddingError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/unanswered/draft", response_model=DraftOut)
def draft_manual(body: UnansweredKey, request: Request, admin: dict = Depends(require_admin)):
    """回答できなかった質問から、マニュアルの下書き(骨組み)を作る。事実を書く場所は【要記入】になる(AIを1回呼ぶ)。登録はしない。"""
    try:
        d = draft_service.generate(body.question)
    except DraftError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except qa_service.QuestionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except EmbeddingError as e:
        raise HTTPException(status_code=502, detail=str(e))
    audit_service.record("manual_draft", request, user=admin, detail=_short(d["question"]))
    return d


@router.post("/unanswered/draft/register", response_model=ManualOut, status_code=201)
def register_draft(body: DraftRegisterIn, request: Request, admin: dict = Depends(require_admin)):
    """編集した下書きをマニュアル(テキスト)として登録する。【要記入】が残っていると登録できない。"""
    try:
        dept_ids = department_service.check_ids(body.department_ids)
        manual = draft_service.register(body.title, body.body, admin["id"], body.category, dept_ids)
    except DepartmentError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except DraftError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    audit_service.record("manual_upload", request, user=admin, detail=f"{manual['filename']}(下書きから)")
    return manual


@router.get("/unanswered/export.csv")
def unanswered_csv():
    """回答できなかった質問(まとめたもの)をCSVでダウンロード。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["質問", "回数", "聞いた人数", "最後に聞かれた日時"])
    for g in history_service.unanswered_grouped(limit=5000):
        w.writerow([_cell(g["question"]), g["count"], g["users"], g["last_at"]])
    # BOM付きUTF-8(Excelで文字化けしない)
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=unanswered.csv"})


@router.get("/unanswered/eval-set.json")
def unanswered_eval_set():
    """回答できなかった質問から作る、検索評価(python -m app.eval_search)用の評価セットの雛形。
    expect の文言は、マニュアルを補ったあとに「答えが載っているはずの語句」へ書き換えて使う。"""
    cases = [
        {"question": g["question"], "expect": ["(ここに、答えが載っている資料の語句を書く)"]}
        for g in history_service.unanswered_grouped(limit=50)
    ]
    return Response(json.dumps(cases, ensure_ascii=False, indent=2), media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=my_eval.json"})


@router.get("/usage", response_model=Usage)
def usage():
    """利用状況(質問数・日別の推移・よく使う人)。"""
    return history_service.usage()


@router.get("/manual-usage", response_model=list[ManualUsage])
def manual_usage():
    """マニュアルごとの利用状況(回答の出典にされた回数)。使われていないマニュアルの見直しに使う。"""
    return history_service.manual_usage()


@router.get("/cost", response_model=CostSummary)
def cost():
    """OpenAI APIの料金の目安(今月・累計・月ごと。記録したトークン数 × .env の単価による概算)。"""
    return usage_service.summary()
