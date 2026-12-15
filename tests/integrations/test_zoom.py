from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError, ClientSession, web
from aiohttp.test_utils import TestServer
from pydantic import SecretStr

from vashfindir.integrations.zoom import ZoomClient, ZoomError

TOKEN = {"access_token": "tok", "expires_in": 3600}
M1 = {
    "uuid": "uuid-1",
    "topic": "Планёрка",
    "start_time": "2026-12-10T09:00:00Z",
    "duration": 45,
    "recording_files": [
        {
            "id": "f1",
            "file_type": "MP4",
            "file_extension": "MP4",
            "file_size": 5,
            "download_url": "https://zoom.us/rec/download/f1",
            "status": "completed",
        }
    ],
}
M2 = {**M1, "uuid": "uuid-2"}


def _response(
    status: int = 200,
    payload: dict[str, Any] | None = None,
    content_type: str = "application/json",
    chunks: tuple[bytes, ...] = (),
) -> MagicMock:
    async def iterate() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    result = MagicMock(status=status, content_type=content_type)
    result.json = AsyncMock(return_value=payload if payload is not None else {})
    result.content.iter_chunked = MagicMock(return_value=iterate())
    return result


def _session(*results: MagicMock, token: dict[str, Any] | None = None) -> MagicMock:
    session = MagicMock()
    session.post.return_value.__aenter__.return_value = _response(payload=token or TOKEN)
    contexts = []
    for result in results:
        context = MagicMock()
        context.__aenter__.return_value = result
        contexts.append(context)
    session.get.side_effect = contexts
    return session


def _client(session: MagicMock) -> ZoomClient:
    return ZoomClient(session, account_id="acc", client_id="cid", client_secret=SecretStr("sec"))


async def test_token_is_fetched_once_with_basic_auth_and_reused() -> None:
    session = _session(_response(payload={"users": []}), _response(payload={"users": []}))
    client = _client(session)

    await client.list_users()
    await client.list_users()

    assert session.post.call_count == 1
    args, kwargs = session.post.call_args
    assert args == ("https://zoom.us/oauth/token",)
    assert kwargs["params"] == {"grant_type": "account_credentials", "account_id": "acc"}
    assert kwargs["headers"] == {"Authorization": "Basic Y2lkOnNlYw=="}  # base64("cid:sec")
    assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}


async def test_token_is_refetched_when_it_is_about_to_expire() -> None:
    session = _session(
        _response(payload={"users": []}),
        _response(payload={"users": []}),
        token={"access_token": "tok", "expires_in": 60},
    )
    client = _client(session)

    await client.list_users()
    await client.list_users()

    assert session.post.call_count == 2


async def test_rejected_credentials_report_zoom_reason() -> None:
    session = _session()
    session.post.return_value.__aenter__.return_value = _response(
        400, {"reason": "Invalid client_id or client_secret", "error": "invalid_client"}
    )

    with pytest.raises(ZoomError) as error:
        await _client(session).list_users()

    assert error.value.code == "authorization_failed"
    assert "Invalid client_id" in str(error.value)
    session.get.assert_not_called()


async def test_list_users_requests_active_users() -> None:
    session = _session(
        _response(
            payload={
                "users": [
                    {
                        "id": "u1",
                        "email": "anna@example.com",
                        "first_name": "Анна",
                        "last_name": "Иванова",
                        "type": 2,
                    }
                ]
            }
        )
    )

    users = await _client(session).list_users()

    assert [(u.id, u.email, u.first_name, u.last_name) for u in users] == [
        ("u1", "anna@example.com", "Анна", "Иванова")
    ]
    assert str(session.get.call_args.args[0]) == "https://api.zoom.us/v2/users"
    assert session.get.call_args.kwargs["params"] == {"page_size": "300", "status": "active"}
    assert session.get.call_args.kwargs["allow_redirects"] is False


async def test_list_recordings_follows_pages() -> None:
    session = _session(
        _response(payload={"meetings": [M1], "next_page_token": "p2"}),
        _response(payload={"meetings": [M2], "next_page_token": ""}),
    )

    result = await _client(session).list_recordings(
        "u1", date_from=date(2026, 12, 11), date_to=date(2026, 12, 14)
    )

    assert [m.uuid for m in result] == ["uuid-1", "uuid-2"]
    assert result[0].start_time == datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    assert (result[0].topic, result[0].duration) == ("Планёрка", 45)
    file = result[0].recording_files[0]
    assert (file.id, file.file_type, file.file_extension, file.file_size, file.status) == (
        "f1",
        "MP4",
        "MP4",
        5,
        "completed",
    )
    assert file.download_url == "https://zoom.us/rec/download/f1"
    first, second = session.get.call_args_list
    assert str(first.args[0]) == "https://api.zoom.us/v2/users/u1/recordings"
    assert first.kwargs["params"] == {"page_size": "300", "from": "2026-12-11", "to": "2026-12-14"}
    assert second.kwargs["params"]["next_page_token"] == "p2"


async def test_list_recordings_splits_long_ranges_into_28_day_windows() -> None:
    session = _session(
        _response(payload={"meetings": [M1]}),
        _response(payload={"meetings": [M1, M2]}),
        _response(payload={"meetings": []}),
    )

    result = await _client(session).list_recordings(
        "u1", date_from=date(2026, 10, 1), date_to=date(2026, 12, 14)
    )

    windows = [
        (call.kwargs["params"]["from"], call.kwargs["params"]["to"])
        for call in session.get.call_args_list
    ]
    assert windows == [
        ("2026-10-01", "2026-10-29"),
        ("2026-10-29", "2026-11-26"),
        ("2026-11-26", "2026-12-14"),
    ]
    assert [m.uuid for m in result] == ["uuid-1", "uuid-2"]


async def test_repeating_page_token_stops_instead_of_looping_forever() -> None:
    page = {"meetings": [M1], "next_page_token": "same"}
    session = _session(_response(payload=page), _response(payload=page), _response(payload=page))

    with pytest.raises(ZoomError, match="^invalid_response$"):
        await _client(session).list_recordings(
            "u1", date_from=date(2026, 12, 11), date_to=date(2026, 12, 14)
        )

    assert session.get.call_count == 2


async def test_malformed_meeting_is_an_invalid_response() -> None:
    session = _session(_response(payload={"meetings": [{"topic": "без uuid и времени"}]}))

    with pytest.raises(ZoomError, match="^invalid_response$") as error:
        await _client(session).list_recordings(
            "u1", date_from=date(2026, 12, 11), date_to=date(2026, 12, 14)
        )

    assert error.value.__suppress_context__


async def test_participant_uuid_is_double_encoded_only_when_zoom_requires() -> None:
    session = _session(
        _response(payload={"participants": [{"name": "Гость", "user_email": ""}]}),
        _response(payload={"participants": []}),
    )
    client = _client(session)

    people = await client.list_participants("/ab//cd==")

    assert [(p.name, p.user_email) for p in people] == [("Гость", "")]
    assert str(session.get.call_args.args[0]) == (
        "https://api.zoom.us/v2/past_meetings/%252Fab%252F%252Fcd%253D%253D/participants"
    )
    assert session.get.call_args.kwargs["params"] == {"page_size": "300"}

    await client.list_participants("abc+d==")

    assert str(session.get.call_args.args[0]) == (
        "https://api.zoom.us/v2/past_meetings/abc%2Bd%3D%3D/participants"
    )


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "authorization_failed"), (429, "rate_limited"), (400, "http_400")],
)
async def test_api_errors_carry_code_and_zoom_message(status: int, code: str) -> None:
    denied = {"code": 4711, "message": "does not contain scopes:[user:read:list_users:admin]"}
    # Два ответа: после 401 запрос один раз повторяется с новым токеном.
    session = _session(_response(status, denied), _response(status, denied))

    with pytest.raises(ZoomError) as error:
        await _client(session).list_users()

    assert error.value.code == code
    assert "user:read:list_users:admin" in str(error.value)
    assert "tok" not in str(error.value)


async def test_request_is_retried_once_with_fresh_token_after_401() -> None:
    # Zoom может отозвать токен раньше срока, например когда его перевыпустил другой процесс.
    session = _session(
        _response(401, {"code": 124, "message": "Invalid access token."}),
        _response(payload={"users": [{"id": "u1"}]}),
    )

    users = await _client(session).list_users()

    assert [u.id for u in users] == ["u1"]
    assert session.post.call_count == 2 and session.get.call_count == 2


async def test_second_401_in_a_row_is_an_authorization_failure() -> None:
    denied = {"code": 124, "message": "Invalid access token."}
    session = _session(
        _response(401, denied), _response(401, denied), _response(payload={"users": []})
    )
    client = _client(session)

    with pytest.raises(ZoomError) as error:
        await client.list_users()

    assert error.value.code == "authorization_failed"
    assert session.get.call_count == 2


@pytest.mark.parametrize("payload", [{}, {"users": None}, {"users": "oops"}])
async def test_success_without_the_expected_list_is_an_invalid_response(
    payload: dict[str, Any],
) -> None:
    # Иначе страница-заглушка с кодом 200 выглядела бы как «записей нет».
    session = _session(_response(payload=payload))

    with pytest.raises(ZoomError, match="^invalid_response$"):
        await _client(session).list_users()


async def test_success_with_non_json_body_is_an_invalid_response() -> None:
    page = _response(content_type="text/html")
    page.json = AsyncMock(side_effect=ValueError("not json"))
    session = _session(page)

    with pytest.raises(ZoomError, match="^invalid_response$"):
        await _client(session).list_participants("abc")


async def test_list_users_can_include_deactivated_users() -> None:
    session = _session(
        _response(payload={"users": [{"id": "u1"}]}),
        _response(payload={"users": [{"id": "u9"}]}),
    )

    users = await _client(session).list_users(include_inactive=True)

    assert [u.id for u in users] == ["u1", "u9"]
    statuses = [call.kwargs["params"]["status"] for call in session.get.call_args_list]
    assert statuses == ["active", "inactive"]


async def test_network_error_hides_details() -> None:
    session = _session()
    session.get.side_effect = ClientConnectionError("Bearer tok")

    with pytest.raises(ZoomError, match="^network_error$") as error:
        await _client(session).list_users()

    assert error.value.__suppress_context__


async def test_download_streams_to_file_and_returns_size(tmp_path: Path) -> None:
    session = _session(_response(content_type="video/mp4", chunks=(b"ab", b"cde")))
    dest = tmp_path / "1.part"

    assert await _client(session).download("https://zoom.us/rec/download/x", dest) == 5

    assert dest.read_bytes() == b"abcde"
    assert session.get.call_args.args == ("https://zoom.us/rec/download/x",)
    assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}


async def test_download_rejects_html_login_page_and_http_errors(tmp_path: Path) -> None:
    session = _session(
        _response(content_type="text/html", chunks=(b"<html>Sign in</html>",)),
        _response(404, content_type="text/html"),
    )
    client = _client(session)
    dest = tmp_path / "1.part"

    with pytest.raises(ZoomError) as error:
        await client.download("https://zoom.us/rec/download/x", dest)
    assert error.value.code == "download_not_authorized"
    assert not dest.exists()

    with pytest.raises(ZoomError) as error:
        await client.download("https://zoom.us/rec/download/x", dest)
    assert error.value.code == "http_404"


async def test_download_network_error_hides_details(tmp_path: Path) -> None:
    session = _session()
    session.get.side_effect = ClientConnectionError("Bearer tok")

    with pytest.raises(ZoomError, match="^network_error$"):
        await _client(session).download("https://zoom.us/rec/download/x", tmp_path / "1.part")


async def test_download_follows_signed_redirect_unchanged_and_without_token(tmp_path: Path) -> None:
    # Настоящий HTTP-клиент: на моках не видно, что aiohttp перекодирует Location и ломает подпись.
    signed = "/replay/a%2Fb?Policy=x%2Cy%2Fz&Signature=s~1"
    seen: list[tuple[str, str | None]] = []

    async def storage(request: web.Request) -> web.Response:
        seen.append((request.raw_path, request.headers.get("Authorization")))
        return web.Response(body=b"hello", content_type="application/octet-stream")

    async def zoom(request: web.Request) -> web.Response:
        seen.append((request.raw_path, request.headers.get("Authorization")))
        return web.Response(
            status=302, headers={"Location": str(storage_server.make_url("/"))[:-1] + signed}
        )

    storage_app, zoom_app = web.Application(), web.Application()
    storage_app.router.add_get("/{tail:.*}", storage)
    zoom_app.router.add_get("/{tail:.*}", zoom)
    dest = tmp_path / "1.part"
    async with (
        TestServer(storage_app) as storage_server,
        TestServer(zoom_app) as zoom_server,
        ClientSession() as session,
    ):
        client = _client(session)
        client._token, client._token_expires_at = "tok", float("inf")
        assert await client.download(str(zoom_server.make_url("/rec/1")), dest) == 5

    assert dest.read_bytes() == b"hello"
    assert seen == [("/rec/1", "Bearer tok"), (signed, None)]


async def test_download_stops_on_redirect_loop(tmp_path: Path) -> None:
    async def loop(request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": "/again"})

    app = web.Application()
    app.router.add_get("/{tail:.*}", loop)
    async with TestServer(app) as server, ClientSession() as session:
        client = _client(session)
        client._token, client._token_expires_at = "tok", float("inf")
        with pytest.raises(ZoomError) as error:
            await client.download(str(server.make_url("/rec/1")), tmp_path / "1.part")

    assert error.value.code == "too_many_redirects"
