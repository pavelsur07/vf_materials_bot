import logging
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from vashfindir.apps.admin.auth import SESSION_USER_KEY, issue_csrf_token
from vashfindir.apps.admin.deps import get_session, get_templates
from vashfindir.domain.recordings import (
    RecordingFileStatus,
    count_files_by_status,
    get_recording,
    get_recording_file,
    list_recordings,
)
from vashfindir.integrations.s3_storage import S3Storage
from vashfindir.modules.recordings.dialogs import (
    RECORDING_FILE_STATUS_LABELS,
    RECORDING_FILE_TYPE_LABELS,
    RECORDINGS_NOT_CONFIGURED_MESSAGE,
    format_moscow,
    format_size,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/recordings")

PAGE_SIZE = 100
# Ссылка на файл живёт недолго: записи — персональные данные.
PRESIGNED_URL_TTL_SECONDS = 600


def _page(request: Request) -> int:
    value = request.query_params.get("page", "")
    if value.isascii() and value.isdecimal() and len(value) <= 6:
        return max(int(value), 1)
    return 1


@router.get("")
async def recordings_page(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    page = _page(request)
    # На одну запись больше страницы — так видно, есть ли следующая, без COUNT.
    recordings = await list_recordings(session, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE)
    return get_templates(request).TemplateResponse(
        request,
        "recordings.html",
        {
            "csrf_token": issue_csrf_token(request),
            "recordings": recordings[:PAGE_SIZE],
            "page": page,
            "has_older": len(recordings) > PAGE_SIZE,
            "counts": await count_files_by_status(session),
            "format_moscow": format_moscow,
            "not_configured_message": RECORDINGS_NOT_CONFIGURED_MESSAGE,
        },
    )


@router.get("/files/{file_id}/open")
async def open_recording_file(
    file_id: int,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    storage = cast(S3Storage | None, request.app.state.recordings_storage)
    file = await get_recording_file(session, file_id)
    if (
        storage is None
        or file is None
        or file.status != RecordingFileStatus.STORED
        or not file.storage_key
    ):
        raise HTTPException(status_code=404, detail="Recording file not found")

    logger.info("Recording file %s opened by %s", file_id, request.session.get(SESSION_USER_KEY))
    return RedirectResponse(
        url=storage.presigned_url(file.storage_key, expires_in=PRESIGNED_URL_TTL_SECONDS),
        status_code=303,
    )


@router.get("/{recording_id}")
async def recording_page(
    recording_id: int,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    recording = await get_recording(session, recording_id)
    if recording is None:
        raise HTTPException(status_code=404, detail="Recording not found")

    return get_templates(request).TemplateResponse(
        request,
        "recording_detail.html",
        {
            "csrf_token": issue_csrf_token(request),
            "recording": recording,
            "status_labels": RECORDING_FILE_STATUS_LABELS,
            "type_labels": RECORDING_FILE_TYPE_LABELS,
            "format_moscow": format_moscow,
            "format_size": format_size,
        },
    )
