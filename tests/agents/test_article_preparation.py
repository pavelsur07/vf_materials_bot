import json
from unittest.mock import AsyncMock

import pytest

from vashfindir.agents.concrete.article_preparation import ArticlePreparationAgent
from vashfindir.integrations.text_generator import TextResult

FIELDS = {
    "title": "Как закрыть кассовый разрыв",
    "meta_title": "Денежный поток и риски бизнеса",
    "meta_description": "Как рассчитать резерв денег на ближайшие платежи.",
    "excerpt": "Закупку и аренду нужно оплатить в один день. Как составить план?",
    "slug": "plan-platezhey",
    "cover_story": "Стопки монет на календаре.",
}


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("meta_title", "Пять частых ошибок в ДДС и платёжном календаре: рекомендации для улучш"),
        ("meta_description", "Как заранее заметить нехватку денег и"),
        ("title", "Пять ошибок в «платёжном календаре"),
        ("title", "Платежи (отчёт и календарь"),
        ("excerpt", "Как оценить риск кассового разрыва в К"),
        ("excerpt", "Разбор расходов,"),
        ("excerpt", "Как проверить остаток…"),
        ("meta_title", "Платежи и резерв —"),
        ("excerpt", "[Вставить ссылку на комплект]"),
    ],
)
async def test_reject_incomplete_field(field: str, bad: str) -> None:
    generator = AsyncMock()
    generator.generate.return_value = TextResult(content=json.dumps(FIELDS | {field: bad}))
    agent = ArticlePreparationAgent(generator, "test")
    result = await agent.run("{}", {"model": "test"})
    assert result.suggestions is None
    assert result.retained == {k: v for k, v in FIELDS.items() if k != field}


async def test_preserve_complete_titles_and_punctuation() -> None:
    generator = AsyncMock()
    fields = FIELDS | {
        "meta_title": "Риски ООО «Ромашка» (2026)",
        "title": "Как составить план Б",
        "meta_description": "Как сохранить запас в 10%",
        "excerpt": "Что делать с расходами в I квартале?",
    }
    generator.generate.return_value = TextResult(content=json.dumps(fields))
    result = await ArticlePreparationAgent(generator, "test").run("{}", {"model": "test"})
    assert result.suggestions and result.suggestions.model_dump() == fields
