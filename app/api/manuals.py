from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from app.api.deps import get_current_user, require_admin
from app.config import get_settings
from app.schemas.department import DepartmentIdsIn
from app.schemas.manual import CategoryIn, RequiresApprovalIn, DiffOut, ManualOut, ReviewAlertsOut, ReviewDoneIn, ReviewDoneOut, ReviewDueIn, VersionOut
from app.services import audit_service, department_service, manual_service, review_notify_service, diff_service, approval_service
from app.services.department_service import DepartmentError
from app.services.manual_service import ManualError

router = APIRouter(prefix="/api/manuals", tags=["manuals"])


def _http(e: ManualError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=str(e))


@router.post("", response_model=ManualOut, status_code=201)
async def upload_manual(
    file: UploadFile, request: Request, category: str = Form(""), department_ids: str = Form(""),
    admin: dict = Depends(require_admin)
):
    """マニュアルを登録する。解析に失敗した場合は status='error' と理由を返す。
    department_ids(カンマ区切り)を付けると、その部署と管理者だけが見られる(空なら全員)。"""
    try:  # 料金のかかる解析の前に、部署の指定を確かめる
        dept_ids = department_service.check_ids(department_service.parse_ids(department_ids))
    except DepartmentError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    s = get_settings()
    data = await file.read(s.max_upload_mb * 1024 * 1024 + 1)  # 上限+1バイトまでしか読まない
    try:
        # OCRなどで時間がかかることがあるので、他の人のリクエストを止めないよう別スレッドで実行する
        manual = await run_in_threadpool(manual_service.register_manual, file.filename or "", data, admin["id"], category, dept_ids)
    except ManualError as e:
        raise _http(e)
    if dept_ids:
        names = [d["name"] for d in manual["departments"]]
        audit_service.record("manual_departments", request, user=admin, detail=f"{manual['filename']} → {'、'.join(names)}")
    audit_service.record("manual_upload", request, user=admin, detail=manual["filename"])
    return manual


@router.put("/{manual_id}", response_model=ManualOut)
async def update_manual(manual_id: int, file: UploadFile, request: Request, admin: dict = Depends(require_admin)):
    """登録済みマニュアルを新しいファイルで差し替える。失敗した場合、元のマニュアルはそのまま残る。"""
    s = get_settings()
    data = await file.read(s.max_upload_mb * 1024 * 1024 + 1)
    try:
        manual, old_name = await run_in_threadpool(
            manual_service.update_manual, manual_id, file.filename or "", data, admin["id"])
    except ManualError as e:
        raise _http(e)
    detail = manual["filename"] if old_name == manual["filename"] else f"{old_name} → {manual['filename']}"
    audit_service.record("manual_update", request, user=admin, detail=detail)
    return manual


@router.get("/{manual_id}/versions", response_model=list[VersionOut])
def list_versions(manual_id: int, admin: dict = Depends(require_admin)):
    """版の一覧(新しい版が先。先頭が現在の版)。管理者のみ。"""
    try:
        return manual_service.list_versions(manual_id)
    except ManualError as e:
        raise _http(e)


@router.get("/{manual_id}/diff", response_model=DiffOut)
async def diff_versions(manual_id: int, from_version: int, to_version: int, request: Request,
                        admin: dict = Depends(require_admin)):
    """2つの版の差分(追加・削除された文)。管理者のみ。現在の版も指定できる。"""
    try:
        result = await run_in_threadpool(diff_service.diff_versions, manual_id, from_version, to_version)
    except ManualError as e:
        raise _http(e)
    audit_service.record("manual_diff", request, user=admin,
                         detail=f"{result['to_filename']}(版{from_version}→版{to_version})")
    return result


@router.get("/{manual_id}/versions/{version}/file")
def download_version(manual_id: int, version: int, request: Request, admin: dict = Depends(require_admin)):
    """古い版の元ファイルをダウンロードする。管理者のみ(古い内容は一般には見せない)。"""
    try:
        path, name = manual_service.get_version_file(manual_id, version)
    except ManualError as e:
        raise _http(e)
    audit_service.record("manual_version_download", request, user=admin, detail=f"{name}(版{version})")
    return FileResponse(path, filename=name)


@router.post("/{manual_id}/versions/{version}/restore", response_model=ManualOut)
async def restore_version(manual_id: int, version: int, request: Request, admin: dict = Depends(require_admin)):
    """古い版の内容に戻す(新しい版として登録される。今の版は古い版として残る)。"""
    try:
        manual, old_name, _ = await run_in_threadpool(manual_service.restore_version, manual_id, version, admin["id"])
    except ManualError as e:
        raise _http(e)
    audit_service.record("manual_restore", request, user=admin, detail=f"{manual['filename']}(版{version}に戻す)")
    return manual


@router.put("/{manual_id}/category", status_code=204)
def change_category(manual_id: int, body: CategoryIn, request: Request, admin: dict = Depends(require_admin)):
    """マニュアルの分類を変更する(空文字で未分類)。"""
    try:
        name, category = manual_service.set_category(manual_id, body.category)
    except ManualError as e:
        raise _http(e)
    audit_service.record("manual_category", request, user=admin, detail=f"{name} → {category or '未分類'}")


@router.put("/{manual_id}/requires-approval", status_code=204)
def change_requires_approval(manual_id: int, body: RequiresApprovalIn, request: Request, admin: dict = Depends(require_admin)):
    """「要承認」の設定。オンにすると、このマニュアルを出典にした回答は、管理者が承認するまで質問した人に見せない。"""
    try:
        name, value = approval_service.set_requires_approval(manual_id, body.requires_approval)
    except approval_service.ApprovalError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    audit_service.record("manual_requires_approval", request, user=admin, detail=f"{name} → {'要承認' if value else '承認不要'}")


@router.put("/{manual_id}/departments", status_code=204)
def change_departments(manual_id: int, body: DepartmentIdsIn, request: Request, admin: dict = Depends(require_admin)):
    """閲覧できる部署を設定する(空なら全員に公開)。"""
    try:
        name, names = department_service.set_manual_departments(manual_id, body.department_ids)
    except DepartmentError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    audit_service.record("manual_departments", request, user=admin, detail=f"{name} → {'、'.join(names) or '全員'}")


@router.put("/{manual_id}/review-due", status_code=204)
def change_review_due(manual_id: int, body: ReviewDueIn, request: Request, admin: dict = Depends(require_admin)):
    """見直し期限を設定する(空・nullで解除)。"""
    try:
        name, due = manual_service.set_review_due(manual_id, body.review_due)
    except ManualError as e:
        raise _http(e)
    audit_service.record("manual_review_due", request, user=admin, detail=f"{name} → {due or '解除'}")


@router.post("/{manual_id}/review-done", response_model=ReviewDoneOut)
def review_done(manual_id: int, body: ReviewDoneIn, request: Request, admin: dict = Depends(require_admin)):
    """「見直し完了」。次の見直し期限を、今日から指定した月数後にする。"""
    try:
        name, due = manual_service.mark_reviewed(manual_id, body.months)
    except ManualError as e:
        raise _http(e)
    audit_service.record("manual_review_done", request, user=admin, detail=f"{name} → {due}")
    return {"review_due": due}


@router.get("/review-alerts", response_model=ReviewAlertsOut)
def review_alerts(admin: dict = Depends(require_admin)):
    """見直し期限が切れている / もうすぐ切れるマニュアル。管理者のみ。"""
    return manual_service.review_alerts()


@router.get("/review-notify")
def review_notify_status(admin: dict = Depends(require_admin)):
    """見直し期限の通知の設定状況(通知先・間隔・最後に送った日時)。管理者のみ。"""
    return review_notify_service.status()


@router.post("/review-notify/send")
def review_notify_send(admin: dict = Depends(require_admin)):
    """見直し期限の通知を、今すぐ送る(間隔に関係なく送る。該当するマニュアルがなければ送らない)。"""
    try:
        return review_notify_service.notify(force=True)
    except review_notify_service.NotifyError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("", response_model=list[ManualOut])
def list_manuals(user: dict = Depends(get_current_user)):
    """見られるマニュアルの一覧(部署が付いたマニュアルは、その部署のメンバーと管理者だけ)。"""
    return manual_service.list_manuals(for_user_id=user["id"])


@router.get("/{manual_id}/file")
def download_manual(manual_id: int, request: Request, inline: bool = False, user: dict = Depends(get_current_user)):
    """登録されている元のファイルを返す(見られるマニュアルだけ。見られないものは「見つかりません」)。
    inline=true で PDF はダウンロードせずブラウザの中で開く(URLの末尾に #page=3 を付けるとそのページが開く)。PDF以外は常にダウンロード。"""
    try:
        if not department_service.can_access(user["id"], manual_id):
            raise ManualError("マニュアルが見つかりません。", 404)
        path, name = manual_service.get_file(manual_id)
    except ManualError as e:
        raise _http(e)
    if request.headers.get("range", "bytes=0-").startswith("bytes=0-"):  # ブラウザの続き読み込み(2回目以降の範囲指定)は記録しない
        audit_service.record("manual_view", request, user=user, detail=f"{name}{'(ブラウザで開く)' if inline and path.suffix.lower() == '.pdf' else ''}")
    if inline and path.suffix.lower() == ".pdf":
        return FileResponse(path, filename=name, media_type="application/pdf", content_disposition_type="inline",
                            headers={"X-Content-Type-Options": "nosniff"})
    return FileResponse(path, filename=name)


@router.delete("/{manual_id}", status_code=204)
def delete_manual(manual_id: int, request: Request, admin: dict = Depends(require_admin)):
    name = next((m["filename"] for m in manual_service.list_manuals() if m["id"] == manual_id), f"ID {manual_id}")
    try:
        manual_service.delete_manual(manual_id)
    except ManualError as e:
        raise _http(e)
    audit_service.record("manual_delete", request, user=admin, detail=name)
