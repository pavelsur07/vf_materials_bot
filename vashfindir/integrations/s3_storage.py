import asyncio
import mimetypes
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from vashfindir.core.config import Settings


def _content_type(key: str) -> str:
    content_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
    if content_type.startswith("text/") or content_type == "application/json":
        # Без кодировки браузер открывает русский текст как Windows-1251.
        return f"{content_type}; charset=utf-8"
    return content_type


class S3Storage:
    """Приватный бакет S3-совместимого хранилища; boto3 блокирующий — только в потоке."""

    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    async def upload_file(self, path: Path, key: str) -> None:
        # upload_file сам делит большой файл на части и повторяет упавшие.
        await asyncio.to_thread(
            self._client.upload_file,
            str(path),
            self._bucket,
            key,
            ExtraArgs={"ContentType": _content_type(key)},
        )

    async def put_cover(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType="image/png",
        )

    async def read_cover(self, key: str) -> bytes:
        def read() -> bytes:
            body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"]
            try:
                result = bytes(body.read(12_000_001))
                if len(result) > 12_000_000:
                    raise ValueError("cover too large")
                return result
            finally:
                body.close()

        return await asyncio.to_thread(read)

    async def delete_cover(self, key: str) -> None:
        if not key.startswith("editorial/"):
            raise ValueError("invalid editorial object key")
        await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)

    async def cover_size(self, key: str) -> int | None:
        try:
            return await self.size(key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise

    async def size(self, key: str) -> int:
        head = await asyncio.to_thread(self._client.head_object, Bucket=self._bucket, Key=key)
        return int(head["ContentLength"])

    def presigned_url(self, key: str, *, expires_in: int) -> str:
        # Подпись считается локально, без обращения к хранилищу.
        return str(
            self._client.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    "ResponseContentType": _content_type(key),
                },
                ExpiresIn=expires_in,
            )
        )


def create_s3_storage(settings: Settings) -> S3Storage:
    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
        # boto3 1.36+ по умолчанию шлёт контрольные суммы, которые S3-совместимые
        # хранилища вне AWS могут отклонять.
        config=Config(
            signature_version="s3v4",
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
    return S3Storage(client, settings.s3_bucket)
