from pydantic import BaseModel, Field

from vashfindir.core.exceptions import UseCaseError
from vashfindir.integrations.telegram_account import Group, GroupMessage, TelegramAccount


class ReadGroups(BaseModel):
    group_ids: list[int] = Field(min_length=1)
    query: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


async def read_groups_use_case(
    account: TelegramAccount, request: ReadGroups, groups: list[Group] | None = None
) -> list[GroupMessage]:
    query = (request.query or "").strip()
    if request.query is not None and not query:
        raise UseCaseError("Введите непустой запрос.")
    available = {
        group.id: group for group in (groups if groups is not None else await account.groups())
    }
    if not available.keys() >= set(request.group_ids):
        raise UseCaseError("Группа недоступна. Проверьте ID командой groups.")
    results = []
    for group_id in dict.fromkeys(request.group_ids):
        results.extend(await account.messages(available[group_id], query, request.limit))
    return sorted(results, key=lambda msg: msg.date, reverse=True)[: request.limit]
