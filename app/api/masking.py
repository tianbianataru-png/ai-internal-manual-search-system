"""機密情報のマスキングの確認(管理者のみ): 現在の設定・検出件数・伏せ字の試し。"""
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.services import masking_service

router = APIRouter(prefix="/api/masking", tags=["masking"], dependencies=[Depends(require_admin)])


class TestBody(BaseModel):
    text: str = Field(max_length=5000)


@router.get("")
def overview(days: int = Query(30, description="集計する期間(日)。7 / 30 / 90")):
    return masking_service.overview(days)


@router.post("/test")
def test(body: TestBody):
    """文章を伏せ字にした結果を返す(試すだけで、検出件数は記録しない)。"""
    masked, found = masking_service.inspect(body.text)
    return {
        "masked": masked,
        "found": [{"category": c, "label": masking_service.LABELS[c], "count": n} for c, n in found.items()],
    }
