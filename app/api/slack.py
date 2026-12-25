"""Slackからのイベントを受け取る(Slackのサーバーが呼ぶ入口。ログインではなく署名で確認する)。"""
import json
from urllib.parse import parse_qs

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response

from app.services import slack_action_service, slack_service

router = APIRouter(prefix="/api/slack", tags=["slack"])


async def _verified_body(request: Request) -> bytes:
    if not slack_service.enabled():
        raise HTTPException(status_code=404, detail="Slack連携は設定されていません。")
    body = await request.body()
    if not slack_service.verify_signature(body, request.headers.get("X-Slack-Request-Timestamp"),
                                          request.headers.get("X-Slack-Signature")):
        raise HTTPException(status_code=401, detail="署名が正しくありません。")
    return body


@router.post("/interactions")
async def interactions(request: Request, background: BackgroundTasks):
    """回答に付けたボタンが押されたとき(フォーム形式の payload にJSONが入っている)。"""
    body = await _verified_body(request)
    try:
        payload = json.loads(parse_qs(body.decode("utf-8"))["payload"][0])
        if not isinstance(payload, dict):
            raise ValueError
    except (ValueError, KeyError):
        raise HTTPException(status_code=400, detail="リクエストの形式が正しくありません。")
    background.add_task(slack_action_service.handle, payload)  # 先に200を返してから処理する
    return Response(status_code=200)


@router.post("/events")
async def events(request: Request, background: BackgroundTasks):
    body = await _verified_body(request)
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="リクエストの形式が正しくありません。")
    if payload.get("type") == "url_verification":  # Slackに「このURLでよい」と確認される最初の1回
        return {"challenge": payload.get("challenge", "")}
    if request.headers.get("X-Slack-Retry-Num"):  # 再送は無視する(最初のリクエストを処理済み/処理中)
        return {"ok": True}
    if payload.get("type") == "event_callback":
        background.add_task(slack_service.handle_event, payload)  # 先に200を返してから処理する
    return {"ok": True}
