from pydantic import BaseModel, Field


class AskIn(BaseModel):
    question: str
    manual_id: int | None = None  # 指定すると、そのマニュアルだけを検索する
    category: str | None = None  # 指定すると、その分類のマニュアルだけを検索する
    previous_ids: list[int] = Field(default_factory=list, max_length=3)  # 会話の続き: 直前までの履歴ID(古い順・本人のものだけ使う)


class SourceOut(BaseModel):
    manual_name: str
    page: int | None = None
    text: str
    manual_id: int | None = None  # ダウンロード用(古い履歴では None)
    ref: int | None = None  # 回答文中の [1] などの番号(古い履歴では None)
    highlights: list[list[int]] = Field(default_factory=list)  # text のうち回答の根拠になっている部分の [開始, 終了) 位置(古い履歴では空)


class AskOut(BaseModel):
    id: int
    question: str
    answer: str
    sources: list[SourceOut]
    related: list[SourceOut] = Field(default_factory=list)  # 「資料にない」ときの、参考になりそうな近い資料
    from_faq: bool = False  # 管理者が登録したFAQの回答(AIの回答ではない)
