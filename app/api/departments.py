"""部署の管理(管理者のみ)。部署はマニュアルの閲覧範囲とユーザーの所属に使う。"""
from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import require_admin
from app.schemas.department import DepartmentIn, DepartmentOut
from app.services import audit_service, department_service
from app.services.department_service import DepartmentError

router = APIRouter(prefix="/api/departments", tags=["departments"], dependencies=[Depends(require_admin)])


def _http(e: DepartmentError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=str(e))


@router.get("", response_model=list[DepartmentOut])
def list_departments():
    return department_service.list_departments()


@router.post("", response_model=DepartmentOut, status_code=201)
def create_department(body: DepartmentIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        d = department_service.create_department(body.name)
    except DepartmentError as e:
        raise _http(e)
    audit_service.record("department_create", request, user=admin, detail=d["name"])
    return d


@router.put("/{department_id}", status_code=204)
def rename_department(department_id: int, body: DepartmentIn, request: Request, admin: dict = Depends(require_admin)):
    try:
        old, new = department_service.rename_department(department_id, body.name)
    except DepartmentError as e:
        raise _http(e)
    audit_service.record("department_rename", request, user=admin, detail=f"{old} → {new}")


@router.delete("/{department_id}", status_code=204)
def delete_department(department_id: int, request: Request, admin: dict = Depends(require_admin)):
    try:
        name = department_service.delete_department(department_id)
    except DepartmentError as e:
        raise _http(e)
    audit_service.record("department_delete", request, user=admin, detail=name)
