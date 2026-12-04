from pydantic import BaseModel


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


class CategoryIn(BaseModel):
    category: str = ""


class VersionOut(BaseModel):
    version: int
    current: bool  # 今使われている版
    filename: str
    file_size: int
    uploaded_at: str  # その版が登録された日時
    username: str = ""  # 登録した管理者
