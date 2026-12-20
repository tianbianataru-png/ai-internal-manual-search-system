from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from app.api.deps import COOKIE_NAME, get_current_user
from app.config import get_settings
from app.schemas.auth import ChangePasswordIn, LoginIn, UserOut
from app.services import audit_service, auth_service, department_service, sso_service
from app.services.auth_service import AuthError

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _set_session_cookie(response: Response, token: str) -> None:
    s = get_settings()
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=s.session_hours * 3600,
        httponly=True,  # JavaScriptからは読めない
        samesite="lax",  # 他サイトからの送信ではCookieを送らない(CSRF対策)
        secure=s.cookie_secure,
    )


@router.post("/login", response_model=UserOut)
def login(body: LoginIn, request: Request, response: Response):
    try:
        token, user = auth_service.login(body.username, body.password)
    except AuthError as e:
        audit_service.record("login_failed", request, username=body.username.strip(), detail=str(e))
        if isinstance(e, auth_service.AccountLocked):
            audit_service.record("account_locked", request, username=body.username.strip(),
                                 detail=f"連続{auth_service.LOCK_AFTER}回失敗したため{auth_service.LOCK_SECONDS // 60}分ロック")
        raise HTTPException(status_code=e.status_code, detail=str(e))
    audit_service.record("login", request, user=user)
    _set_session_cookie(response, token)
    return department_service.attach_to_users([user])[0]


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE_NAME)
    user = auth_service.get_user_by_token(token)
    auth_service.logout(token)
    if user:
        audit_service.record("logout", request, user=user)
    response.delete_cookie(COOKIE_NAME)


@router.get("/me", response_model=UserOut)
def me(user: dict = Depends(get_current_user)):
    return department_service.attach_to_users([user])[0]


@router.put("/password", status_code=204)
def change_password(body: ChangePasswordIn, request: Request, response: Response,
                    user: dict = Depends(get_current_user)):
    """自分のパスワードを変更する。この端末はログインしたまま、他の端末はログアウトされる。"""
    try:
        token = auth_service.change_own_password(user["id"], body.current_password, body.new_password)
    except AuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    audit_service.record("password_change", request, user=user)
    _set_session_cookie(response, token)


# ---- シングルサインオン(OpenID Connect) ----
SSO_COOKIE = "sso_state"
SSO_COOKIE_PATH = "/api/auth/sso"


@router.get("/config")
def login_config():
    """ログイン画面が、SSOのボタンやパスワード欄を出すかどうかを決めるための公開情報。"""
    s = get_settings()
    on = sso_service.enabled()
    return {"sso_enabled": on, "sso_label": s.sso_button_label, "password_login": (not on) or s.sso_password_login}


@router.get("/sso/login")
def sso_login(request: Request):
    """IdP(Google・Microsoftなど)のログイン画面へ送る。"""
    if not sso_service.enabled():
        raise HTTPException(status_code=404, detail="SSOは有効になっていません。")
    try:
        url, state = sso_service.begin()
    except sso_service.SsoError as e:
        audit_service.record("login_failed", request, username="(SSO)", detail=f"SSO開始: {e.detail}")
        return RedirectResponse("/?sso_error=failed", status_code=303)
    resp = RedirectResponse(url, status_code=303)
    resp.set_cookie(SSO_COOKIE, state, max_age=sso_service.STATE_SECONDS, httponly=True, samesite="lax",
                    secure=get_settings().cookie_secure, path=SSO_COOKIE_PATH)
    return resp


@router.get("/sso/callback")
def sso_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    """IdPから戻ってくる場所。成功すればログイン済みにして画面へ、失敗なら理由の種別をつけて画面へ戻す。"""
    def fail(kind: str, detail: str, username: str = "(SSO)"):
        audit_service.record("login_failed", request, username=username, detail=f"SSO: {detail}")
        resp = RedirectResponse(f"/?sso_error={kind}", status_code=303)
        resp.delete_cookie(SSO_COOKIE, path=SSO_COOKIE_PATH)
        return resp

    if not sso_service.enabled():
        raise HTTPException(status_code=404, detail="SSOは有効になっていません。")
    if error:  # 利用者がIdPで拒否した、など
        return fail("denied", f"IdPがエラーを返しました({error[:40]})")
    try:
        claims = sso_service.finish(code, state, request.cookies.get(SSO_COOKIE))
        result = sso_service.resolve_user(claims)
    except sso_service.SsoError as e:
        return fail(e.code, e.detail[:150])
    audit_service.record("sso_login", request, user=result["user"], detail="SSOでログイン")
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(SSO_COOKIE, path=SSO_COOKIE_PATH)
    _set_session_cookie(resp, result["token"])
    return resp
