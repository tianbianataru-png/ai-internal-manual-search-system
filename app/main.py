"""アプリの起動入口。"""
from contextlib import asynccontextmanager

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.approvals import router as approvals_router
from app.api.ask import router as ask_router
from app.api.audit import router as audit_router
from app.api.auth import router as auth_router
from app.api.backup import router as backup_router
from app.api.conflicts import router as conflicts_router
from app.api.dashboard import router as dashboard_router
from app.api.departments import router as departments_router
from app.api.escalations import router as escalations_router
from app.api.eval import router as eval_router
from app.api.faqs import router as faqs_router
from app.api.feedback import router as feedback_router
from app.api.imports import router as imports_router
from app.api.history import router as history_router
from app.api.manuals import router as manuals_router
from app.api.masking import router as masking_router
from app.api.slack import router as slack_router
from app.api.teams import router as teams_router
from app.api.users import router as users_router
from app.config import get_settings
from app.db.database import init_db
from app.services import backup_auto_service, eval_run_service, import_service, review_notify_service, weekly_report_service


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()  # 起動時にテーブルを用意する
    import_service.start_background()  # IMPORT_DIR があれば、共有フォルダの自動取り込みを始める
    review_notify_service.start_background()  # 通知先があれば、見直し期限の通知を始める
    backup_auto_service.start_background()  # BACKUP_AUTO_ENABLED=true なら、毎日のバックアップを始める
    eval_run_service.start_background()  # EVAL_RUN_ENABLED=true なら、検索精度の定期チェックを始める
    weekly_report_service.start_background()  # WEEKLY_REPORT_ENABLED=true なら、週次レポートを始める
    yield
    weekly_report_service.stop_background()
    backup_auto_service.stop_background()
    eval_run_service.stop_background()
    import_service.stop_background()
    review_notify_service.stop_background()


FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

app = FastAPI(title="AI社内マニュアル検索システム", lifespan=lifespan)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(departments_router)
app.include_router(imports_router)
app.include_router(faqs_router)
app.include_router(manuals_router)
app.include_router(approvals_router)
app.include_router(conflicts_router)
app.include_router(ask_router)
app.include_router(history_router)
app.include_router(feedback_router)
app.include_router(eval_router)
app.include_router(escalations_router)
app.include_router(dashboard_router)
app.include_router(masking_router)
app.include_router(audit_router)
app.include_router(backup_router)
app.include_router(slack_router)
app.include_router(teams_router)
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    """画面(HTML)を返す。"""
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/health")
def health() -> dict:
    """動作確認用。サーバーが起動していれば ok を返す。"""
    settings = get_settings()
    return {
        "status": "ok",
        "chat_model": settings.chat_model,
        "embedding_model": settings.embedding_model,
        "openai_api_key_set": bool(settings.openai_api_key),
    }
