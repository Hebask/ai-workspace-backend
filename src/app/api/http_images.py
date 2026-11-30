from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from app.api.http_auth import get_current_user
from app.services.public_link_service import PublicLinkService

router = APIRouter(prefix="/images", tags=["images"])


def _image_response(user_id: str, filename: str) -> FileResponse:
    try:
        path = PublicLinkService.image_path(user_id, filename)
    except (FileNotFoundError, OSError, RuntimeError):
        raise HTTPException(status_code=404, detail="Not found") from None
    return FileResponse(
        path,
        media_type="image/png",
        filename=filename,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/public/{token}")
def public_image(token: str) -> FileResponse:
    resolved = PublicLinkService.resolve_image_token(token)
    if not resolved:
        raise HTTPException(status_code=404, detail="Not found or expired")
    return _image_response(*resolved)


@router.get("/{user_id}/{filename}")
def get_image(user_id: str, filename: str, user: dict = Depends(get_current_user)) -> FileResponse:
    if user_id != user["_id"]:
        raise HTTPException(status_code=403, detail="Forbidden")
    return _image_response(user_id, filename)
