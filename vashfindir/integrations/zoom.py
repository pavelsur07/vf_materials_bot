import asyncio
import base64
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout
from pydantic import BaseModel, SecretStr, ValidationError
from yarl import URL

_TOKEN_URL = "https://zoom.us/oauth/token"
_API_URL = "https://api.zoom.us/v2"
_API_TIMEOUT = ClientTimeout(total=30, connect=5)
_DOWNLOAD_TIMEOUT = ClientTimeout(total=None, sock_connect=10, sock_read=60)
_PAGE_SIZE = "300"
# Zoom отдаёт записи пользователя не больше чем за месяц; 28 дней — месяц при любом счёте.
_WINDOW = timedelta(days=28)
_TOKEN_MARGIN_SECONDS = 60
_CHUNK_SIZE = 1 << 20
_MAX_REDIRECTS = 5
_DETAIL_MAX_LENGTH = 300


class ZoomError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class ZoomUser(BaseModel):
    id: str
    email: str = ""
    first_name: str = ""
    last_name: str = ""


class ZoomRecordingFile(BaseModel):
    id: str = ""
    file_type: str = ""
    file_extension: str = ""
    file_size: int = 0
    download_url: str = ""
    status: str = ""


class ZoomMeetingRecording(BaseModel):
    uuid: str
    topic: str = ""
    start_time: datetime
    duration: int = 0
    recording_files: list[ZoomRecordingFile] = []


class ZoomParticipant(BaseModel):
    name: str = ""
    user_email: str = ""


class ZoomClient:
    """Облачные записи Zoom через приложение Server-to-Server OAuth."""

    def __init__(
        self,
        session: ClientSession,
        *,
        account_id: str,
        client_id: str,
        client_secret: SecretStr,
    ) -> None:
        self._session = session
        self._account_id = account_id
        self._client_id = client_id
        self._client_secret = client_secret
        self._token = ""
        self._token_expires_at = 0.0

    async def list_users(self, *, include_inactive: bool = False) -> list[ZoomUser]:
        """Активные пользователи; include_inactive добавляет деактивированных.

        Записи бывших сотрудников остаются в облаке Zoom, поэтому для истории нужны и они.
        """
        url = URL(f"{_API_URL}/users")
        rows = await self._paged(url, {"status": "active"}, "users")
        if include_inactive:
            rows += await self._paged(url, {"status": "inactive"}, "users")
        return _parse(ZoomUser, rows)

    async def list_recordings(
        self, user_id: str, *, date_from: date, date_to: date
    ) -> list[ZoomMeetingRecording]:
        url = URL(f"{_API_URL}/users/{quote(user_id, safe='')}/recordings", encoded=True)
        meetings: dict[str, ZoomMeetingRecording] = {}
        start = date_from
        while True:
            # Граничный день входит в оба соседних окна: не зависим от того,
            # включает ли Zoom границу периода; повторы убираются по uuid.
            end = min(start + _WINDOW, date_to)
            rows = await self._paged(
                url, {"from": start.isoformat(), "to": end.isoformat()}, "meetings"
            )
            for meeting in _parse(ZoomMeetingRecording, rows):
                meetings.setdefault(meeting.uuid, meeting)
            if end >= date_to:
                return list(meetings.values())
            start = end

    async def list_participants(self, meeting_uuid: str) -> list[ZoomParticipant]:
        encoded = quote(meeting_uuid, safe="")
        if meeting_uuid.startswith("/") or "//" in meeting_uuid:
            # Требование Zoom: такой uuid кодируется дважды, иначе 404.
            encoded = quote(encoded, safe="")
        # encoded=True: иначе aiohttp перекодирует путь и собьёт двойное кодирование.
        url = URL(f"{_API_URL}/past_meetings/{encoded}/participants", encoded=True)
        return _parse(ZoomParticipant, await self._paged(url, {}, "participants"))

    async def download(self, url: str, dest: Path) -> int:
        """Скачать файл записи в dest, вернуть число записанных байт."""
        target: str | URL = url
        headers = {"Authorization": f"Bearer {await self._access_token()}"}
        try:
            # Переходы делаем сами: Zoom перенаправляет на подписанную ссылку, а aiohttp
            # перекодирует Location (%2F → /), подпись не сходится, и хранилище отвечает 403.
            for _ in range(_MAX_REDIRECTS):
                async with self._session.get(
                    target, headers=headers, timeout=_DOWNLOAD_TIMEOUT, allow_redirects=False
                ) as response:
                    if 300 <= response.status < 400 and "Location" in response.headers:
                        location = URL(response.headers["Location"], encoded=True)
                        target = response.url.join(location)
                        if target.origin() != response.url.origin():
                            headers = {}
                        continue
                    return await self._save(response, dest)
        except (ClientError, TimeoutError):
            raise ZoomError("network_error") from None
        raise ZoomError("too_many_redirects")

    async def _save(self, response: ClientResponse, dest: Path) -> int:
        if response.status == 401:
            self._token = ""
            raise ZoomError("authorization_failed")
        if not 200 <= response.status < 300:
            raise ZoomError(f"http_{response.status}")
        if response.content_type == "text/html":
            # Без прав Zoom отвечает 200 и страницей входа вместо файла.
            raise ZoomError("download_not_authorized")
        size = 0
        handle = await asyncio.to_thread(dest.open, "wb")
        try:
            async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
                await asyncio.to_thread(handle.write, chunk)
                size += len(chunk)
        finally:
            await asyncio.to_thread(handle.close)
        return size

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token
        credentials = f"{self._client_id}:{self._client_secret.get_secret_value()}"
        status, document = await self._json(
            self._session.post,
            _TOKEN_URL,
            params={"grant_type": "account_credentials", "account_id": self._account_id},
            headers={"Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()},
            timeout=_API_TIMEOUT,
            allow_redirects=False,
        )
        token = document.get("access_token")
        if status != 200 or not isinstance(token, str) or not token:
            reason = document.get("reason") or document.get("error")
            raise ZoomError("authorization_failed", _detail(reason))
        expires_in = document.get("expires_in")
        lifetime = expires_in if isinstance(expires_in, int) else 0
        self._token = token
        self._token_expires_at = time.monotonic() + lifetime - _TOKEN_MARGIN_SECONDS
        return token

    async def _paged(self, url: URL, params: dict[str, str], key: str) -> list[Any]:
        rows: list[Any] = []
        page_token = ""
        while True:
            query = {"page_size": _PAGE_SIZE, **params}
            if page_token:
                query["next_page_token"] = page_token
            document = await self._get(url, query)
            chunk = document.get(key)
            if not isinstance(chunk, list):
                # Успешный ответ без списка (заглушка, чужая страница) — это сбой,
                # а не «записей нет»: иначе пропуск остался бы незамеченным.
                raise ZoomError("invalid_response")
            rows.extend(chunk)
            next_token = document.get("next_page_token")
            if not isinstance(next_token, str) or not next_token:
                return rows
            if next_token == page_token:
                raise ZoomError("invalid_response")
            page_token = next_token

    async def _get(self, url: URL, params: dict[str, str]) -> dict[str, Any]:
        for attempt in (1, 2):
            token = await self._access_token()
            status, document = await self._json(
                self._session.get,
                url,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=_API_TIMEOUT,
                allow_redirects=False,
            )
            if status != 401 or attempt == 2:
                break
            # Zoom может отозвать токен раньше срока — например, когда его перевыпустил
            # другой процесс (worker и команда истории): один повтор с новым токеном.
            self._token = ""
        if 200 <= status < 300:
            return document
        detail = _detail(document.get("message")).replace(token, "***")
        if status == 401:
            self._token = ""
            raise ZoomError("authorization_failed", detail)
        if status == 429:
            raise ZoomError("rate_limited", detail)
        raise ZoomError(f"http_{status}", detail)

    async def _json(
        self, method: Callable[..., Any], url: str | URL, **kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        try:
            async with method(url, **kwargs) as response:
                status: int = response.status
                try:
                    raw = await response.json(content_type=None)
                except ValueError:
                    raw = None
        except (ClientError, TimeoutError):
            # Текст сетевой ошибки может содержать адрес с параметрами — наружу только код.
            raise ZoomError("network_error") from None
        return status, raw if isinstance(raw, dict) else {}


def _detail(value: object) -> str:
    return value[:_DETAIL_MAX_LENGTH] if isinstance(value, str) else ""


def _parse[T: BaseModel](model: type[T], rows: list[Any]) -> list[T]:
    try:
        return [model.model_validate(row) for row in rows]
    except ValidationError:
        raise ZoomError("invalid_response") from None
