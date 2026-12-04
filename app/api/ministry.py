"""
api/ministry.py
---------------
Read-only endpoints of the ministry dashboard. Open to the `ministry` and `admin` roles only;
every other role gets 403. Each data request is written to the activity log.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user, get_db
from app.ministry import data
from app.ministry.lands import platform_lands
from app.models.user import User
from app.security import log_security_event

router = APIRouter(prefix="/ministry", tags=["Ministry dashboard"])

MINISTRY_ROLES = {"ministry", "admin"}


def require_ministry(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role not in MINISTRY_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Ministry access required.")
    return current_user


def _audit(db: Session, user: User, request: Request, what: str) -> None:
    log_security_event(db, user_id=user.user_id, action="ministry_dashboard_view", target_type="ministry",
                       details={"endpoint": what},
                       ip_address=request.client.host if request.client else None)


def _missing() -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                         detail="Ministry data has not been built on this server yet.")


@router.get("/overview", summary="Delta and governorate summary for the latest month")
def get_overview(request: Request, db: Session = Depends(get_db), user: User = Depends(require_ministry)):
    try:
        result = data.overview()
    except data.MinistryDataMissing:
        raise _missing()
    _audit(db, user, request, "overview")
    return result


@router.get("/delta", summary="Monthly series for the Delta and each governorate, with borders")
def get_delta(request: Request, db: Session = Depends(get_db), user: User = Depends(require_ministry)):
    try:
        result = {"stats": data.stats(), "governorates": data.governorates_geojson()}
    except data.MinistryDataMissing:
        raise _missing()
    _audit(db, user, request, "delta")
    return result


@router.get("/districts", summary="FAO crop maps: areas and rotation in Zankalon and Sidi Ghazi")
def get_districts(request: Request, db: Session = Depends(get_db), user: User = Depends(require_ministry)):
    try:
        result = data.districts()
    except data.MinistryDataMissing:
        raise _missing()
    _audit(db, user, request, "districts")
    return result


@router.get("/lands", summary="The platform's registered lands, without owner details")
def get_lands(request: Request, db: Session = Depends(get_db), user: User = Depends(require_ministry)):
    try:
        result = platform_lands(db)
    except data.MinistryDataMissing:
        raise _missing()
    _audit(db, user, request, "lands")
    return result


@router.get("/sources", summary="Where every number comes from")
def get_sources(request: Request, db: Session = Depends(get_db), user: User = Depends(require_ministry)):
    try:
        result = data.sources()
    except data.MinistryDataMissing:
        raise _missing()
    _audit(db, user, request, "sources")
    return result


@router.get("/overlays/{name}", summary="A map overlay image", response_class=FileResponse)
def get_overlay(name: str, _user: User = Depends(require_ministry)):
    path = data.overlay_path(name)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Overlay not found.")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})
