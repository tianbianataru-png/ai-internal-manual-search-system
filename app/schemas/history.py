from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.ask import SourceOut


class HistorySummary(BaseModel):
    """一覧用(出典の本文は含めない)。"""

    id: int
    question: str
    answer: str
    source_count: int
    rating: Literal["good", "bad"] | None = None
    created_at: str
    approval_status: Literal["pending", "approved", "rejected"] | None = None  # 承認が必要だった回答の状態(不要ならなし)
    escalation_status: Literal["open", "answered", "done"] | None = None  # 担当者への転送の状態(していなければなし)
    escalation_unread: bool = False  # まだ開いていない担当者の回答がある


class HistoryDetail(BaseModel):
    id: int
    question: str
    answer: str
    sources: list[SourceOut]
    rating: Literal["good", "bad"] | None = None
    created_at: str
    approval_status: Literal["pending", "approved", "rejected"] | None = None


    escalations: list["HistoryEscalation"] = []


class HistoryEscalation(BaseModel):
    """担当者への転送1件と、その回答。"""

    status: Literal["open", "done"]
    note: str
    answer: str  # 空なら回答なし
    answered_at: str | None = None
    created_at: str


class RatingIn(BaseModel):
    rating: Literal["good", "bad"] | None  # None で評価を取り消す


class BadAnswer(BaseModel):
    id: int
    username: str
    question: str
    answer: str
    created_at: str
    sources: list[str] = []  # 回答の出典(「ファイル名」または「ファイル名 p.3」)。出典なしなら空


class UnansweredItem(BaseModel):
    id: int
    username: str
    question: str
    created_at: str


class Unanswered(BaseModel):
    total: int
    items: list[UnansweredItem]


class UnansweredGroup(BaseModel):
    question: str
    count: int
    users: int
    last_at: str


class ManualFeedback(BaseModel):
    manual_name: str
    good: int
    bad: int


class FeedbackSummary(BaseModel):
    total: int
    good: int
    bad: int
    unrated: int
    recent_bad: list[BadAnswer]
    by_manual: list[ManualFeedback]


class DailyCount(BaseModel):
    date: str
    count: int


class UserCount(BaseModel):
    username: str
    count: int


class Usage(BaseModel):
    total: int
    last7: int
    last30: int
    active_users30: int
    unanswered30: int
    daily: list[DailyCount]  # 直近14日(古い順・0件の日も含む)
    top_users: list[UserCount]  # 直近30日の質問が多い順(最大5人)


class ManualUsage(BaseModel):
    manual_id: int
    manual_name: str
    category: str
    total: int  # 出典にされた回答の数(累計)
    last30: int  # 直近30日
    last_cited_at: str | None  # 最後に出典にされた日時(一度もなければ None)


class UsageKind(BaseModel):
    kind: str
    label: str
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    cost_jpy: int


class CostTotal(BaseModel):
    by_kind: list[UsageKind]
    cost_usd: float
    cost_jpy: int


class MonthCost(BaseModel):
    month: str
    calls: int
    cost_usd: float
    cost_jpy: int


class CostSummary(BaseModel):
    this_month: CostTotal
    overall: CostTotal
    monthly: list[MonthCost]  # 新しい月が先
    projected_jpy: int  # 今月の月末までの見込み(日割りの目安)
    budget_jpy: int  # 0なら予算なし
    over_budget: bool
    may_exceed_budget: bool
    usd_jpy: float


class UnansweredKey(BaseModel):
    question: str


class ResolvedUnanswered(BaseModel):
    question: str
    resolved_at: str


class RecheckOut(BaseModel):
    found: bool  # 今のマニュアルに、答えになりそうな資料がある
    sources: list[SourceOut]  # found なら根拠になりそうな資料、そうでなければ参考の近い資料(なければ空)


class DraftOut(BaseModel):
    question: str
    title: str
    body: str  # 下書きの本文。事実を書く場所は【要記入:…】になっている
    related: list[SourceOut]  # 参考にした近い既存資料(なければ空)
    placeholders: int  # 【要記入】の数


class DraftRegisterIn(BaseModel):
    title: str
    body: str
    category: str = ""
    department_ids: list[int] = Field(default_factory=list, max_length=200)
