"""Teamsからのメッセージを受け取る(Bot Frameworkが呼ぶ入口。ログインではなく、署名付きトークンで確認する)。"""
import json

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.services import teams_service

router = APIRouter(prefix="/api/teams", tags=["teams"])


@router.post("/messages")
async def messages(request: Request, background: BackgroundTasks):
    if not teams_service.enabled():
        raise HTTPException(status_code=404, detail="Teams連携は設定されていません。")
    try:
        activity = json.loads(await request.body())
    except ValueError:
        raise HTTPException(status_code=400, detail="リクエストの形式が正しくありません。")
    if not isinstance(activity, dict):
        raise HTTPException(status_code=400, detail="リクエストの形式が正しくありません。")
    # 公開鍵の取得で通信が入ることがあるため、イベントループを止めないよう別スレッドで検証する
    if not await run_in_threadpool(teams_service.verify_request, request.headers.get("Authorization"), activity):
        raise HTTPException(status_code=401, detail="署名が正しくありません。")
    background.add_task(teams_service.handle_activity, activity)  # 先に200を返してから処理する
    return {}
