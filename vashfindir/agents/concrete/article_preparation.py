import json

from pydantic import ValidationError

from vashfindir.agents.base import AgentResult, BaseAgent
from vashfindir.agents.concrete.editorial_quality import TEXT_FIELDS, GeneratedSuggestions
from vashfindir.domain.editorial.contracts import Suggestions
from vashfindir.integrations.text_generator import TextGenerator, TextResult


class ArticleResult(AgentResult):
    response: TextResult
    suggestions: Suggestions | None = None
    retained: dict[str, str]


class ArticlePreparationAgent(BaseAgent):
    def __init__(self, generator: TextGenerator, prompt: str, *, version: str = "v2"):
        self.name = f"article_preparation:{version}"
        self.version = version
        self.generator = generator
        self.prompt = prompt

    async def run(self, query: str, context: dict[str, str]) -> ArticleResult:
        retained: dict[str, str] = json.loads(context.get("retained", "{}"))
        schema = Suggestions.model_json_schema()
        for key in retained:
            del schema["properties"][key]
            schema["required"].remove(key)
        prompt = context.get("prompt", self.prompt)
        if self.version == "v2":
            # Validate the original answer locally instead of forcing a cut in mid-word.
            for field in TEXT_FIELDS:
                if field in schema["properties"]:
                    schema["properties"][field].pop("maxLength")
        if "retained" in context:
            prompt += (
                "\nПовторная редактура. Перепиши только запрошенные поля короче, "
                "без обрывов, незакрытых скобок, кавычек и редакторских пометок."
            )
        response = await self.generator.generate(context["model"], prompt, query, schema)
        try:
            values = json.loads(response.content)
        except ValueError:
            values = {}
        if not isinstance(values, dict):
            values = {}
        values = {k: v for k, v in values.items() if k in Suggestions.model_fields}
        values.update(retained)
        try:
            result = GeneratedSuggestions.model_validate(values)
        except ValidationError as exc:
            invalid = {err["loc"][0] for err in exc.errors() if err["loc"]}
            retained = {
                k: v
                for k, v in values.items()
                if k in Suggestions.model_fields and k not in invalid
            }
            result = None
        return ArticleResult(answer="", response=response, suggestions=result, retained=retained)
