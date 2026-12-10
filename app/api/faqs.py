"""FAQ(定型回答)の管理(管理者のみ)。利用者はふつうに質問すると、近い質問のFAQが自動で使われる。"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import require_admin
from app.schemas.faq import EnabledIn, FaqIn, FaqOut, DismissedSuggestion, FaqSuggestion, FaqTestIn, FaqTestOut, SuggestionKey
from app.services import audit_service, faq_service
from app.services.embedding import EmbeddingError
from app.services.faq_service import FaqError

router = APIRouter(prefix="/api/faqs", tags=["faqs"], dependencies=[Depends(require_admin)])


def _http(e: Exception) -> HTTPException:
    if isinstance(e, EmbeddingError):
        return HTTPException(status_code=502, detail=str(e))
    return HTTPException(status_code=e.status_code, detail=str(e))


def _short(text: str) -> str:
    return text if len(text) <= 60 else text[:60] + "…"


@router.get("", response_model=list[FaqOut])
def list_faqs():
    return faq_service.list_faqs()


@router.get("/suggestions", response_model=list[FaqSuggestion])
def suggestions(min_count: int = Query(2, ge=1, le=100)):
    """FAQにするとよい質問の候補(何度も聞かれ、AIが資料から答えている質問)。案の回答つき。"""
    return faq_service.suggestions(min_count)


@router.post("/suggestions/dismiss", status_code=204)
def dismiss_suggestion(body: SuggestionKey, request: Request, admin: dict = Depends(require_admin)):
    """候補を「FAQにしない」として除外する。"""
    try:
        q = faq_service.dismiss_suggestion(body.question, admin["id"])
    except FaqError as e:
        raise _http(e)
    audit_service.record("faq_suggest_dismiss", request, user=admin, detail=_short(q))


@router.get("/suggestions/dismissed", response_model=list[DismissedSuggestion])
def dismissed_suggestions():
    return faq_service.dismissed_suggestions()


@router.post("/suggestions/restore", status_code=204)
def restore_suggestion(body: SuggestionKey, request: Request, admin: dict = Depends(require_admin)):
    """除外を取り消す(また候補に出る)。"""
    try:
        q = faq_service.restore_suggestion(body.question)
    except FaqError as e:
        raise _http(e)
    audit_service.record("faq_suggest_restore", request, user=admin, detail=_short(q))


@router.post("", response_model=FaqOut, status_code=201)
def create_faq(body: FaqIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        faq = faq_service.create_faq(body.question, body.answer, body.variants, body.department_ids, admin["id"])
    except (FaqError, EmbeddingError) as e:
        raise _http(e)
    audit_service.record("faq_create", request, user=admin, detail=_short(faq["question"]))
    return faq


@router.post("/test", response_model=list[FaqTestOut])
def test_match(body: FaqTestIn):
    """質問がどのFAQに、どれだけ近いかを調べる(一致の厳しさ FAQ_MAX_DISTANCE の調整用)。"""
    try:
        return faq_service.test_match(body.question)
    except (FaqError, EmbeddingError) as e:
        raise _http(e)


@router.put("/{faq_id}", response_model=FaqOut)
def update_faq(faq_id: int, body: FaqIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        faq = faq_service.update_faq(faq_id, body.question, body.answer, body.variants, body.department_ids)
    except (FaqError, EmbeddingError) as e:
        raise _http(e)
    audit_service.record("faq_update", request, user=admin, detail=_short(faq["question"]))
    return faq


@router.put("/{faq_id}/enabled", status_code=204)
def set_enabled(faq_id: int, body: EnabledIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        q = faq_service.set_enabled(faq_id, body.enabled)
    except FaqError as e:
        raise _http(e)
    audit_service.record("faq_enabled", request, user=admin, detail=f"{_short(q)} → {'有効' if body.enabled else '無効'}")


@router.delete("/{faq_id}", status_code=204)
def delete_faq(faq_id: int, request: Request, admin: dict = Depends(require_admin)):
    try:
        q = faq_service.delete_faq(faq_id)
    except FaqError as e:
        raise _http(e)
    audit_service.record("faq_delete", request, user=admin, detail=_short(q))
