"""回答の評価の集計(管理者のみ)。"""
import csv
import io
import json

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from app.api.deps import require_admin
from app.core.csv_util import cell as _cell
from app.schemas.history import CostSummary, FeedbackSummary, ManualUsage, Unanswered, UnansweredGroup, Usage
from app.services import history_service, usage_service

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
