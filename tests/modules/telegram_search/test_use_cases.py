from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from vashfindir.core.exceptions import UseCaseError
from vashfindir.integrations.telegram_account import Group, GroupMessage, TelegramAccount
from vashfindir.modules.telegram_search.use_cases import ReadGroups, read_groups_use_case


async def test_search_merges_unique_groups() -> None:
    account = AsyncMock(spec=TelegramAccount)
    groups = [Group(id=-i, title=str(i)) for i in (1, 2)]
    account.groups.return_value = groups
    messages = [
        GroupMessage(group=g, date=datetime(2026, 1, -g.id, tzinfo=UTC), text="смета", link=None)
        for g in groups
    ]
    account.messages.side_effect = [[msg] for msg in messages]
    request = ReadGroups(group_ids=[-1, -1, -2], query=" смета ", limit=1)
    assert await read_groups_use_case(account, request) == [messages[1]]
    assert account.messages.await_count == 2
    account.messages.assert_awaited_with(groups[1], "смета", 1)


@pytest.mark.parametrize(("ids", "query"), [([-1, -2], None), ([-1], "   ")])
async def test_invalid_request_reads_nothing(ids: list[int], query: str | None) -> None:
    account = AsyncMock(spec=TelegramAccount)
    account.groups.return_value = [Group(id=-1, title="Группа")]
    with pytest.raises(UseCaseError):
        await read_groups_use_case(account, ReadGroups(group_ids=ids, query=query))
    account.messages.assert_not_awaited()
