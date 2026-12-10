from pydantic import BaseModel, Field

from app.schemas.department import DepartmentRef


class FaqIn(BaseModel):
    question: str
    answer: str
    variants: list[str] = Field(default_factory=list, max_length=20)  # 質問の言い換え(同じ意味の別の言い方)
    department_ids: list[int] = Field(default_factory=list, max_length=200)  # 空なら全員


class FaqOut(BaseModel):
    id: int
    question: str
    variants: list[str]
    answer: str
    enabled: bool
    hit_count: int
    last_hit_at: str | None = None
    created_at: str
    updated_at: str | None = None
    departments: list[DepartmentRef] = Field(default_factory=list)


class EnabledIn(BaseModel):
    enabled: bool


class FaqTestIn(BaseModel):
    question: str


class FaqTestOut(BaseModel):
    id: int
    question: str
    enabled: bool
    distance: float  # 小さいほど近い
    matches: bool  # 今の設定(FAQ_MAX_DISTANCE)で、この質問に使われるか


class SuggestionKey(BaseModel):
    question: str


class DismissedSuggestion(BaseModel):
    question: str
    dismissed_at: str


class FaqSuggestion(BaseModel):
    question: str
    count: int  # 聞かれた回数
    users: int  # 聞いた人の数
    last_at: str
    good: int  # 「役に立った」の数
    bad: int  # 「役に立たなかった」の数
    answer: str  # 案の回答(AIが資料から作った回答)
    sources: list[str]  # 回答の出典の資料名
    history_id: int
