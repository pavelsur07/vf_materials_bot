import asyncio
import base64
from io import BytesIO

import qrcode  # type: ignore[import-untyped]  # qrcode 8.x lacks py.typed
from fastapi import APIRouter, Depends, Request
from starlette.responses import RedirectResponse, Response

from vashfindir.apps.admin.auth import CSRF_SESSION_KEY, issue_csrf_token, verify_csrf
from vashfindir.apps.admin.deps import get_templates
from vashfindir.modules.telegram_search.admin import AdminTelegram
from vashfindir.modules.telegram_search.use_cases import ReadGroups

router = APIRouter(prefix="/admin/telegram")
headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


def qr_png(url: str) -> str:
    buffer = BytesIO()
    qrcode.make(url).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


async def render(request: Request, search: ReadGroups | None = None, error: str = "") -> Response:
    service: AdminTelegram = request.app.state.telegram_search
    groups, messages = await service.execute("view", search)
    pending = service.pending
    qr = await asyncio.to_thread(qr_png, service.qr) if service.qr else ""
    connected = service.configured and await asyncio.to_thread(service.path.exists)
    return get_templates(request).TemplateResponse(
        request,
        "telegram_search.html",
        {
            "csrf_token": request.session.get(CSRF_SESSION_KEY) or issue_csrf_token(request),
            "configured": service.configured,
            "connected": connected,
            "pending": pending,
            "password_needed": service.password is not None and not service.password.done(),
            "qr": qr,
            "error": error or service.error,
            "groups": groups,
            "messages": messages,
            "search": search,
        },
        headers=headers,
    )


@router.get("")
async def telegram_page(request: Request) -> Response:
    return await render(request)


@router.post("/{action}", dependencies=[Depends(verify_csrf)])
async def telegram_action(request: Request, action: str) -> Response:
    form = await request.form()
    if action == "search":
        query = str(form.get("query", "")).strip()
        try:
            search = ReadGroups(
                group_ids=[int(str(v)) for v in form.getlist("group")],
                limit=int(str(form.get("limit", "20"))),
                query=query or None,
            )
        except ValueError:
            return await render(request, error="Выберите группы и укажите лимит от 1 до 100.")
        return await render(request, search)
    if action not in {"login", "password", "cancel", "logout"}:
        return Response(status_code=404)
    service: AdminTelegram = request.app.state.telegram_search
    await service.execute(action, password=str(form.get("password", "")))
    return RedirectResponse("/admin/telegram", status_code=303, headers=headers)
