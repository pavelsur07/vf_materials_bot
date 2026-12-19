from datetime import UTC

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.core.config import Settings
from vashfindir.db.models import EditorialCover, EditorialPreparation
from vashfindir.domain.editorial.commands import ROOT, authenticate, check_resource, submit
from vashfindir.domain.editorial.contracts import (
    MESSAGES,
    EditorialError,
    Failure,
    Generate,
    Prepare,
    Receipt,
    Suggestions,
)
from vashfindir.domain.jobs import utcnow
from vashfindir.integrations.s3_storage import S3Storage
from vashfindir.modules.editorial.dto import Cover, Preparation, State


def _state(row: EditorialCover | EditorialPreparation) -> State:
    result = State.model_validate(row, from_attributes=True)
    result.created_at = row.created_at.replace(tzinfo=UTC)
    if row.expires_at:
        result.expires_at = row.expires_at.replace(tzinfo=UTC)
    if row.error_code and row.request_id:
        result.error = Failure(
            code=row.error_code,
            message=MESSAGES[row.error_code],
            request_id=row.request_id,
            retryable=row.retryable,
        )
    return result


def _cover(row: EditorialCover) -> Cover:
    return Cover(
        **_state(row).model_dump(),
        preparation_id=row.preparation_id,
        approved_story=row.approved_story or "",
        variant=row.variant,
        alt=row.alt,
        file_url=f"{ROOT}/covers/{row.id}/file" if row.status == "succeeded" else None,
    )


class EditorialUseCase:
    def __init__(self, session: AsyncSession, settings: Settings, storage: S3Storage, token: str):
        self.session = session
        self.settings = settings
        self.storage = storage
        self.token = token

    async def order(
        self, key: str, data: Prepare | Generate, parent: str | None = None
    ) -> tuple[Receipt, bool]:
        async with self.session.begin():
            scope = "prepare" if isinstance(data, Prepare) else "generate_cover"
            client = await authenticate(self.session, self.token, scope)
            return await submit(self.session, self.settings, client, key, data, parent)

    async def _parent(self, uid: str) -> EditorialPreparation:
        client = await authenticate(self.session, self.token, "read")
        row = await self.session.get(EditorialPreparation, uid)
        if not row or row.client_id != client.id:
            raise EditorialError("not_found", 404)
        return row

    async def preparation(self, uid: str) -> Preparation:
        row = await self._parent(uid)
        check_resource(row, utcnow())
        return Preparation(
            **_state(row).model_dump(),
            article_id=row.article_id,
            article_version=row.article_version,
            body_sha256=row.body_sha256,
            suggestions=Suggestions.model_validate_json(row.suggestions_json)
            if row.suggestions_json
            else None,
        )

    async def covers(self, uid: str) -> list[Cover]:
        parent = await self._parent(uid)
        now = utcnow()
        rows = (
            await self.session.scalars(
                select(EditorialCover)
                .where(
                    EditorialCover.preparation_id == uid,
                    or_(EditorialCover.expires_at.is_(None), EditorialCover.expires_at > now),
                )
                .order_by(EditorialCover.variant)
            )
        ).all()
        if not rows:
            check_resource(parent, now)
        return [_cover(row) for row in rows]

    async def _variant(self, uid: str, ready: bool = False) -> EditorialCover:
        client = await authenticate(self.session, self.token, "read")
        row = await self.session.scalar(
            select(EditorialCover)
            .join(EditorialPreparation)
            .where(EditorialCover.id == uid, EditorialPreparation.client_id == client.id)
        )
        if row is None:
            raise EditorialError("not_found", 404)
        check_resource(row, utcnow(), ready)
        return row

    async def cover(self, uid: str) -> Cover:
        return _cover(await self._variant(uid))

    async def download(self, uid: str) -> bytes:
        row = await self._variant(uid, True)
        key, size = row.object_key, row.size_bytes
        await self.session.rollback()
        try:
            content = await self.storage.read_cover(key)
            if len(content) == size:
                return content
        except Exception:
            raise EditorialError("unavailable", 503, True) from None
        raise EditorialError("unavailable", 503, True)
