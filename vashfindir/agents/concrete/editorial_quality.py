import re

from pydantic import ValidationInfo, field_validator

from vashfindir.domain.editorial.contracts import Suggestions

TEXT_FIELDS = ("title", "meta_title", "meta_description", "excerpt")
_LIMITS = {
    key: int(spec["maxLength"])
    for key, spec in Suggestions.model_json_schema()["properties"].items()
    if key in TEXT_FIELDS
}
_DANGLING = re.compile(
    r"(?:^|\s)(?:и|или|но|для|из|на|по|при|без|в|во|к|с|со|"
    r"о|об|от|до|за|под|над|через|чтобы|в [А-ЯЁ])$"
)
_PLACEHOLDER = re.compile(r"\[\s*(?:вставить|добавить|указать|ссылка|todo)\b", re.I)


class GeneratedSuggestions(Suggestions):
    """Extra checks at generation time only. Older saved results remain readable."""

    @field_validator(*TEXT_FIELDS)
    @classmethod
    def check_completion(cls, value: str, info: ValidationInfo) -> str:
        text = value.strip()
        if not any(c.isalnum() for c in text) or _PLACEHOLDER.search(text):
            raise ValueError("missing editorial copy")
        if (
            any(text.count(a) != text.count(b) for a, b in ("()", "[]", "«»"))
            or text.count('"') % 2
        ):
            raise ValueError("unclosed punctuation")
        if text.endswith((",", ":", ";", "—", "–", "-", "/", "…", "...")) or _DANGLING.search(text):
            raise ValueError("unfinished phrase")
        # A constrained decoder can stop mid-word exactly at maxLength.
        limit = _LIMITS[info.field_name or ""]
        if len(value) == limit and (text[-1].isalnum() or text != value):
            raise ValueError("possible truncation at field limit")
        return text
