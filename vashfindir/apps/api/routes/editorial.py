import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader

from vashfindir.domain.editorial.commands import ROOT
from vashfindir.domain.editorial.contracts import EditorialError, Generate, Prepare, Receipt
from vashfindir.modules.editorial.dto import Cover, Preparation
from vashfindir.modules.editorial.use_cases import EditorialUseCase


class EditorialRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            failure: EditorialError
            try:
                response = await handler(request)
            except RequestValidationError:
                failure = EditorialError("invalid_input", 422)
            except EditorialError as exc:
                failure = exc
            except Exception as exc:
                logging.getLogger(__name__).error("Editorial API error: %s", type(exc).__name__)
                failure = EditorialError("internal_error", 500, True)
            else:
                response.headers["Cache-Control"] = "no-store"
                return response
            return JSONResponse(
                failure.failure.model_dump(),
                status_code=failure.status,
                headers={"Cache-Control": "no-store"},
            )

        return route


router = APIRouter(prefix=ROOT, route_class=EditorialRoute, tags=["editorial"])
auth = APIKeyHeader(name="X-API-Token", scheme_name="EditorialToken", auto_error=False)


async def service(
    request: Request, token: Annotated[str | None, Depends(auth)]
) -> AsyncIterator[EditorialUseCase]:
    state = request.app.state
    if not state.settings.editorial_ready:
        raise EditorialError("unavailable", 503, True)
    async with state.session_factory() as session:
        yield EditorialUseCase(session, state.settings, state.editorial_storage, token or "")


Service = Annotated[EditorialUseCase, Depends(service)]
Key = Annotated[UUID, Header(alias="Idempotency-Key")]


@router.post("/preparations", status_code=202, responses={200: {"model": Receipt}})
async def prepare(data: Prepare, key: Key, api: Service, response: Response) -> Receipt:
    result, new = await api.order(str(key), data)
    response.status_code = 202 if new else 200
    return result


@router.get("/preparations/{preparation_id}", response_model_exclude_unset=True)
async def preparation(preparation_id: UUID, api: Service) -> Preparation:
    result = await api.preparation(str(preparation_id))
    return Preparation.model_validate(
        result.model_dump(exclude_none=True) | {"article_version": result.article_version}
    )


@router.post(
    "/preparations/{preparation_id}/covers", status_code=202, responses={200: {"model": Receipt}}
)
async def generate(
    preparation_id: UUID, data: Generate, key: Key, api: Service, response: Response
) -> Receipt:
    result, new = await api.order(str(key), data, str(preparation_id))
    response.status_code = 202 if new else 200
    return result


@router.get("/preparations/{preparation_id}/covers", response_model_exclude_none=True)
async def covers(preparation_id: UUID, api: Service) -> list[Cover]:
    return await api.covers(str(preparation_id))


@router.get("/covers/{cover_id}", response_model_exclude_none=True)
async def cover(cover_id: UUID, api: Service) -> Cover:
    return await api.cover(str(cover_id))


@router.get(
    "/covers/{cover_id}/file",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def download(cover_id: UUID, api: Service) -> Response:
    return Response(await api.download(str(cover_id)), media_type="image/png")
