from unittest.mock import AsyncMock, MagicMock

import pytest

from vashfindir.integrations.text_generator import TextError, TextGenerator


def provider(status: int, data: dict):
    session = MagicMock()
    response = AsyncMock()
    response.status = status
    response.headers = {}
    response.json.return_value = data
    session.post.return_value.__aenter__.return_value = response
    return session, TextGenerator(session, "https://example.test", "token", 30)


async def test_json_response_and_vision():
    session, model = provider(
        200,
        {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 9},
            "id": "test-id",
        },
    )
    response = await model.generate(
        "model", "instructions", "query", {"type": "object"}, b"example"
    )
    assert response.request_id == "test-id" and response.input_tokens == 12
    sent = session.post.call_args.kwargs
    assert sent["allow_redirects"] is False
    assert sent["json"]["response_format"]["json_schema"]["strict"]
    assert sent["json"]["messages"][1]["content"][1]["type"] == "image_url"


@pytest.mark.parametrize("status", [400, 401, 429, 500])
async def test_safe_failure_without_retries(status):
    session, model = provider(
        status, {"error": {"code": "context_length_exceeded", "message": "secret"}}
    )
    with pytest.raises(TextError) as err:
        await model.generate("model", "instructions", "private", {})
    assert "secret" not in str(err.value)
    assert err.value.context_limit == (status == 400)
    session.post.assert_called_once()
