from pydantic import BaseModel, Field

from app.schemas.department import DepartmentRef


class LoginIn(BaseModel):
    username: str
    password: str


class UserOut(BaseModel):
    id: int
    username: str
    role: str  # admin / user
    created_at: str
    disabled: bool = False  # 管理者が停止中
    locked: bool = False  # ログイン失敗でロック中
    sso: bool = False  # SSO(会社のアカウント)に結びついている
    email: str = ""  # チャット(Slack)の利用者と結びつけるメールアドレス。未設定なら空
    departments: list[DepartmentRef] = Field(default_factory=list)  # 所属部署


class UserCreate(BaseModel):
    username: str
    password: str
    role: str = "user"


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str


class PasswordIn(BaseModel):
    password: str


class EmailIn(BaseModel):
    email: str = ""  # 空なら解除


class DisabledIn(BaseModel):
    disabled: bool
