from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from vashfindir.apps.admin.auth import SESSION_USER_KEY, issue_csrf_token, verify_csrf
from vashfindir.apps.admin.deps import get_session, get_templates
from vashfindir.domain.editorial.contracts import MESSAGES
from vashfindir.domain.editorial.report import get_clients, get_report
from vashfindir.domain.editorial.settings import (
    BUILTIN,
    LimitEdit,
    PromptEdit,
    Stage,
    default_prompt,
    list_prompts,
    publish_prompt,
    save_limits,
)

ROOT = "/admin/ai-services"
router = APIRouter(prefix=ROOT)
Session = Annotated[AsyncSession, Depends(get_session)]
type Tab = Literal["overview", "history", "errors", "prompts", "limits"]
type Service = Literal["", "prepare", "cover", "slides"]


def redirect(tab: Tab, notice: str, stage: Stage = "prepare") -> RedirectResponse:
    return RedirectResponse(f"{ROOT}?tab={tab}&notice={notice}&stage={stage}", status_code=303)


@router.get("")
async def ai_services(
    request: Request,
    session: Session,
    tab: Tab = "overview",
    days: int = 30,
    page: int = 1,
    service: Service = "",
    stage: Stage = "prepare",
    revision: int | None = None,
) -> Response:
    days = days if days in (1, 7, 30, 90) else 30
    settings = request.app.state.settings
    context: dict[str, object] = dict(
        root=ROOT,
        tab=tab,
        days=days,
        stage=stage,
        service=service,
        csrf_token=issue_csrf_token(request),
        currency=settings.editorial_currency,
        notice=request.query_params.get("notice", ""),
        ready=settings.editorial_ready,
        text_model=settings.editorial_text_model,
        image_model=settings.image_provider_model,
        text_cost=settings.editorial_text_cost,
        cover_cost=settings.editorial_cover_cost,
    )
    if tab == "limits":
        context["clients"] = await get_clients(session, settings.editorial_currency)
    elif tab == "prompts":
        history = await list_prompts(session, stage)
        current = history[0].revision if history else 0
        selected = current if revision is None else revision
        body = await default_prompt(stage)
        if selected:
            match = next((item for item in history if item.revision == selected), None)
            if not match:
                return redirect("prompts", "stale", stage)
            body = match.body
        context.update(
            history=history, body=body, current=current, selected=selected, builtin=BUILTIN[stage]
        )
    else:
        context["report"] = await get_report(
            session, days, page, tab == "errors", service if tab != "overview" else ""
        )
        context["messages"] = MESSAGES
    return get_templates(request).TemplateResponse(
        request, "ai/index.html", context, headers={"Cache-Control": "no-store"}
    )


@router.post("/prompts/{stage}")
async def edit_prompt(request: Request, session: Session, stage: Stage) -> Response:
    await verify_csrf(request)
    form = await request.form()
    try:
        edit = PromptEdit.model_validate(
            {"body": str(form.get("body", "")).strip(), "revision": form.get("revision")}
        )
    except ValidationError:
        return redirect("prompts", "invalid", stage)
    saved = await publish_prompt(session, stage, edit, str(request.session[SESSION_USER_KEY]))
    return redirect("prompts", "published" if saved else "stale", stage)


@router.post("/limits/{client_id}/{action}")
async def edit_limits(
    request: Request, session: Session, client_id: str, action: Literal["save", "reset"]
) -> Response:
    await verify_csrf(request)
    edit = None
    if action == "save":
        form = await request.form()
        try:
            edit = LimitEdit.model_validate({key: form.get(key) for key in LimitEdit.model_fields})
        except ValidationError:
            return redirect("limits", "invalid")
    saved = await save_limits(session, client_id, edit, str(request.session[SESSION_USER_KEY]))
    return redirect("limits", action if saved else "stale")
