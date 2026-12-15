from pathlib import Path
from unittest.mock import MagicMock

import pytest

from vashfindir.core.config import Settings
from vashfindir.integrations.s3_storage import S3Storage, create_s3_storage

RECORDINGS = {
    "zoom_account_id": "acc",
    "zoom_client_id": "cid",
    "zoom_client_secret": "sec",
    "s3_endpoint_url": "https://storage.yandexcloud.net",
    "s3_region": "ru-central1",
    "s3_bucket": "vf-recordings",
    "s3_access_key_id": "key",
    "s3_secret_access_key": "secret",
}


async def test_upload_sets_content_type_from_extension(tmp_path: Path) -> None:
    client = MagicMock()
    storage = S3Storage(client, "vf-recordings")
    path = tmp_path / "2.part"
    path.write_bytes(b"video")

    await storage.upload_file(path, "recordings/2026/12/1/2.mp4")

    client.upload_file.assert_called_once_with(
        str(path),
        "vf-recordings",
        "recordings/2026/12/1/2.mp4",
        ExtraArgs={"ContentType": "video/mp4"},
    )

    await storage.upload_file(path, "recordings/2026/12/1/3.bin")

    assert client.upload_file.call_args.kwargs["ExtraArgs"] == {
        "ContentType": "application/octet-stream"
    }

    await storage.upload_file(path, "recordings/2026/12/1/4.vtt")

    assert client.upload_file.call_args.kwargs["ExtraArgs"] == {
        "ContentType": "text/vtt; charset=utf-8"
    }


async def test_size_reads_content_length() -> None:
    client = MagicMock()
    client.head_object.return_value = {"ContentLength": 5}
    storage = S3Storage(client, "vf-recordings")

    assert await storage.size("k") == 5

    client.head_object.assert_called_once_with(Bucket="vf-recordings", Key="k")


@pytest.mark.parametrize(
    ("key", "content_type"),
    [
        ("r/2.mp4", "video/mp4"),
        ("r/4.vtt", "text/vtt; charset=utf-8"),
        ("r/5.txt", "text/plain; charset=utf-8"),
        ("r/6.json", "application/json; charset=utf-8"),
    ],
)
def test_presigned_url_is_a_get_with_ttl_and_content_type(key: str, content_type: str) -> None:
    client = MagicMock()
    client.generate_presigned_url.return_value = "https://signed"
    storage = S3Storage(client, "vf-recordings")

    assert storage.presigned_url(key, expires_in=600) == "https://signed"

    client.generate_presigned_url.assert_called_once_with(
        "get_object",
        Params={"Bucket": "vf-recordings", "Key": key, "ResponseContentType": content_type},
        ExpiresIn=600,
    )


def test_created_storage_signs_urls_for_custom_endpoint_offline() -> None:
    storage = create_s3_storage(Settings.model_validate(RECORDINGS))

    url = storage.presigned_url("recordings/2026/12/1/2.mp4", expires_in=600)

    assert "storage.yandexcloud.net" in url and "vf-recordings" in url
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url and "X-Amz-Expires=600" in url
    assert "secret" not in url
