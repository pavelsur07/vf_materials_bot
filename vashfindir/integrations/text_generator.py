import base64
import re
from typing import Any

from aiohttp import ClientSession, ClientTimeout
from pydantic import BaseModel


class TextResult(BaseModel):
    content: str
    request_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class TextError(Exception):
    def __init__(self, status: int, context_limit: bool = False):
        self.status = status
        self.context_limit = context_limit
        super().__init__("text provider request failed")


class TextGenerator:
    def __init__(self, session: ClientSession, url: str, key: str, timeout: float):
        self.session = session
        self.url = url
        self.key = key
        self.timeout = ClientTimeout(total=timeout)

    async def generate(
        self,
        model: str,
        system: str,
        query: str,
        schema: dict[str, Any],
        image: bytes | None = None,
    ) -> TextResult:
        content: str | list[dict[str, Any]] = query
        if image:
            encoded = base64.b64encode(image).decode("ascii")
            content = [
                {"type": "text", "text": query},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
            ]
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "editorial", "strict": True, "schema": schema},
            },
        }
        async with self.session.post(
            self.url,
            json=payload,
            headers={"Authorization": "Bearer " + self.key},
            timeout=self.timeout,
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                limited = False
                if response.status == 400:
                    try:
                        limited = (await response.json(content_type=None)).get("error", {}).get(
                            "code"
                        ) == "context_length_exceeded"
                    except (ValueError, AttributeError):
                        limited = False
                raise TextError(response.status, limited)
            data = await response.json(content_type=None)
            request_id = response.headers.get("x-request-id") or data.get("id")
            if not isinstance(request_id, str) or not re.fullmatch(
                r"[a-zA-Z0-9._:-]{1,128}", request_id
            ):
                request_id = None
            usage = data.get("usage") or {}
            return TextResult(
                content=data["choices"][0]["message"]["content"],
                request_id=request_id,
                input_tokens=usage.get("prompt_tokens"),
                output_tokens=usage.get("completion_tokens"),
            )
