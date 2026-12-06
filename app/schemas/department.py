from pydantic import BaseModel, Field


class DepartmentRef(BaseModel):
    id: int
    name: str


class DepartmentOut(BaseModel):
    id: int
    name: str
    member_count: int = 0  # 所属ユーザー数
    manual_count: int = 0  # 閲覧範囲にこの部署が付いているマニュアル数
    faq_count: int = 0  # 同じく、FAQの数


class DepartmentIn(BaseModel):
    name: str


class DepartmentIdsIn(BaseModel):
    department_ids: list[int] = Field(default_factory=list, max_length=200)
