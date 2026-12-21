from pydantic import BaseModel, Field

from app.schemas.department import DepartmentRef


class ManualOut(BaseModel):
    id: int
    filename: str
    file_type: str
    file_size: int
    status: str  # ready / error
    chunk_count: int
    error_message: str | None = None
    created_at: str
    updated_at: str | None = None  # 差し替えた日時(未更新ならなし)
    category: str = ""  # 分類(空なら未分類)
    version: int = 1  # 現在の版の番号(差し替えるたびに増える)
    review_due: str | None = None  # 見直し期限(YYYY-MM-DD。未設定ならなし)
    requires_approval: bool = False  # 要承認: このマニュアルを出典にした回答は、管理者の承認が済むまで質問した人に見せない
    departments: list[DepartmentRef] = Field(default_factory=list)  # 閲覧できる部署(空なら全員)


class RequiresApprovalIn(BaseModel):
    requires_approval: bool


class CategoryIn(BaseModel):
    category: str = ""


class ReviewDueIn(BaseModel):
    review_due: str | None = None  # YYYY-MM-DD。空・nullで解除


class ReviewDoneIn(BaseModel):
    months: int = Field(12, ge=1, le=60)  # 次の見直し期限を、今日から何か月後にするか


class ReviewDoneOut(BaseModel):
    review_due: str  # 新しい見直し期限(YYYY-MM-DD)


class ReviewAlertOut(BaseModel):
    id: int
    filename: str
    category: str = ""
    review_due: str
    days_left: int  # 期限までの日数(期限切れは負の数)


class ReviewAlertsOut(BaseModel):
    overdue: list[ReviewAlertOut]  # 期限切れ
    soon: list[ReviewAlertOut]  # もうすぐ期限(REVIEW_ALERT_DAYS日以内)
    alert_days: int


class VersionOut(BaseModel):
    version: int
    current: bool  # 今使われている版
    filename: str
    file_size: int
    uploaded_at: str  # その版が登録された日時
    username: str = ""  # 登録した管理者


class DiffSegment(BaseModel):
    text: str
    changed: bool


class DiffRow(BaseModel):
    kind: str  # same / add / del / skip
    text: str = ""
    page: int | None = None
    segments: list[DiffSegment] = []
    count: int = 0  # skip のとき、省略した行数


class DiffOut(BaseModel):
    manual_id: int
    from_version: int
    to_version: int
    from_filename: str
    to_filename: str
    added: int
    removed: int
    changed: bool
    rows: list[DiffRow]
