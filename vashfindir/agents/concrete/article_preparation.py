import json

from pydantic import ValidationError

from vashfindir.agents.base import AgentResult, BaseAgent
from vashfindir.domain.editorial.contracts import Suggestions
from vashfindir.integrations.text_generator import TextGenerator, TextResult


class ArticleResult(AgentResult):
    response: TextResult
    suggestions: Suggestions | None = None
    retained: dict[str, str]


class ArticlePreparationAgent(BaseAgent):
    name = "article_preparation"

    def __init__(self, generator: TextGenerator, prompt: str):
        self.generator = generator
        self.prompt = prompt

    async def run(self, query: str, context: dict[str, str]) -> ArticleResult:
        retained: dict[str, str] = json.loads(context.get("retained", "{}"))
        schema = Suggestions.model_json_schema()
        for key in retained:
            del schema["properties"][key]
            schema["required"].remove(key)
        response = await self.generator.generate(context["model"], self.prompt, query, schema)
        try:
            values = json.loads(response.content)
        except ValueError:
            values = {}
        if not isinstance(values, dict):
            values = {}
        values = {k: v for k, v in values.items() if k in Suggestions.model_fields}
        values.update(retained)
        try:
            result = Suggestions.model_validate(values)
        except ValidationError as exc:
            invalid = {err["loc"][0] for err in exc.errors() if err["loc"]}
            retained = {
                k: v
                for k, v in values.items()
                if k in Suggestions.model_fields and k not in invalid
            }
            result = None
        return ArticleResult(answer="", response=response, suggestions=result, retained=retained)
