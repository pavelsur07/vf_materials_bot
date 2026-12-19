import asyncio
import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from vashfindir.apps.api.app import create_api_app
from vashfindir.apps.worker.editorial import build_editorial
from vashfindir.core.config import Settings
from vashfindir.db.models import (
    ApiClient,
    Base,
    EditorialCommand,
    EditorialCover,
    EditorialPreparation,
    EditorialUsage,
    GenerationAttempt,
    Job,
)
from vashfindir.db.session import _apply_pragmas
from vashfindir.domain.editorial.commands import ROOT, digest
from vashfindir.domain.editorial.contracts import EditorialError
from vashfindir.domain.jobs import (
    claim_due_job,
    complete_job,
    fail_interrupted_jobs,
    fail_job,
    utcnow,
)
from vashfindir.integrations.image_generator import GeneratedImage
from vashfindir.integrations.s3_storage import S3Storage
from vashfindir.integrations.text_generator import TextError, TextResult

ARTICLE = {
    "article_id": "draft",
    "article_version": None,
    "title": "",
    "body": "Неопубликовано",
    "body_format": "plain",
}
FIELDS = {
    "title": "Статья",
    "meta_title": "SEO",
    "meta_description": "Описание",
    "excerpt": "Анонс",
    "slug": "article",
    "cover_story": "Первый сюжет",
}
PATH = ROOT + "/preparations"
STORY = {"approved_story": "Полностью изменённая сцена"}


def headers() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid4())}


@pytest.fixture
async def env(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/editorial.db")
    _apply_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    clients = [
        dict(
            id=name,
            token_digest=digest(name),
            daily_budget=100,
            daily_limit=10,
            variant_limit=5,
            scopes=scopes,
        )
        for name, scopes in [
            ("site", ["editorial:read", "editorial:prepare", "editorial:generate_cover"]),
            ("other", ["editorial:read"]),
        ]
    ]
    settings = Settings(
        editorial_enabled=True,
        worker_enabled=True,
        editorial_clients=clients,
        editorial_text_url="https://example.test",
        editorial_text_api_key="test",
        editorial_text_model="text",
        editorial_text_cost=1,
        editorial_cover_cost=5,
        image_provider_url="https://example.test",
        image_provider_api_key="test",
        s3_endpoint_url="https://example.test",
        s3_region="test",
        s3_bucket="test",
        s3_access_key_id="test",
        s3_secret_access_key="test",
        lead_api_token="legacy",
    )
    app = create_api_app(settings, factory)
    storage = AsyncMock(spec=S3Storage)
    with (
        patch("vashfindir.apps.api.app.create_s3_storage", return_value=storage),
        patch("vashfindir.apps.worker.editorial.create_s3_storage", return_value=storage),
    ):
        generation, maintenance = await build_editorial(settings, AsyncMock())
        generation.text.generate = AsyncMock(return_value=TextResult(content=json.dumps(FIELDS)))
        stream = BytesIO()
        Image.new("RGB", (1536, 1024), "red").save(stream, "PNG")
        generation.images.generate = AsyncMock(
            return_value=GeneratedImage(stream.getvalue(), "img")
        )
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://site",
                headers={"X-API-Token": "site"},
            ) as api,
        ):
            yield api, factory, generation, maintenance
    await engine.dispose()


async def run_next(env):
    _, factory, generation, _ = env
    async with factory() as s:
        job = await claim_due_job(s)
        assert job
        try:
            await generation.run(job, s)
        except EditorialError as exc:
            await fail_job(s, job, exc.failure.code)
            raise
        await complete_job(s, job)


async def prepare(env):
    api = env[0]
    response = await api.post(PATH, json=ARTICLE, headers=headers())
    assert response.status_code == 202, response.text
    url = response.json()["status_url"]
    state = (await api.get(url)).json()
    assert state["status"] == "queued" and state["article_version"] is None
    assert "suggestions" not in state and "expires_at" not in state
    await run_next(env)
    assert (await api.get(url)).json()["suggestions"] == FIELDS
    return url


async def test_two_steps_variants_and_private_files(env):
    api, factory, generation, _ = env
    url = await prepare(env)
    generation.images.generate.assert_not_called()
    for i in [1, 2]:
        receipt = await api.post(url + "/covers", json=STORY, headers=headers())
        path = receipt.json()["status_url"]
        assert (await api.get(path + "/file")).status_code == 409
        await run_next(env)
        state = (await api.get(path)).json()
        assert state["variant"] == i and state["approved_story"] == STORY["approved_story"]
    prompt = generation.images.generate.call_args.kwargs["prompt"]
    assert prompt.endswith(STORY["approved_story"]) and FIELDS["cover_story"] not in prompt
    variants = (await api.get(url + "/covers")).json()
    assert [v["variant"] for v in variants] == [1, 2]
    storage = generation.storage
    storage.read_cover.return_value = storage.put_cover.await_args_list[0].args[1]
    file = variants[0]["file_url"]
    response = await api.get(file)
    assert response.headers["cache-control"] == "no-store"
    assert Image.open(BytesIO(response.content)).size == (1200, 675)
    assert generation.images.generate.await_count == 2
    for target in [file, url, url + "/covers", path]:
        assert (await api.get(target, headers={"X-API-Token": "other"})).status_code == 404
        assert (await api.get(target, headers={"X-API-Token": "legacy"})).status_code == 401
    storage.read_cover.assert_awaited_once()
    async with factory() as s:
        assert await s.scalar(select(func.sum(EditorialCommand.reserved))) == 11


async def test_concurrent_replay_and_rejection(env):
    api, factory, _, _ = env
    key = headers()
    a, b = await asyncio.gather(*(api.post(PATH, json=ARTICLE, headers=key) for _ in range(2)))
    assert sorted([a.status_code, b.status_code]) == [200, 202]
    assert a.json() == b.json()
    assert (
        await api.post(PATH, json=ARTICLE | {"body": "another"}, headers=key)
    ).status_code == 409
    invalid = await api.post(PATH, json=ARTICLE | {"extra": "draft"}, headers=headers())
    assert invalid.status_code == 422 and "draft" not in invalid.text
    assert (
        await api.post(PATH, json=ARTICLE, headers=headers() | {"X-API-Token": "other"})
    ).status_code == 403
    async with factory() as s:
        await s.execute(update(ApiClient).values(daily_budget=1))
        await s.commit()
    assert (await api.post(PATH, json=ARTICLE, headers=headers())).status_code == 429
    assert (await api.post(PATH, json=ARTICLE, headers=key)).status_code == 200
    async with factory() as s:
        assert await s.scalar(select(func.count(Job.id))) == 1
        assert await s.scalar(select(func.count(EditorialCommand.key))) == 1


async def test_repair_only_invalid_fields(env):
    _, factory, generation, _ = env
    generation.text.generate.side_effect = [
        TextResult(content=json.dumps(FIELDS | {"slug": "--"})),
        TextResult(content=json.dumps({"slug": "article", "title": "Модель заменила заголовок"})),
    ]
    await prepare(env)
    assert generation.text.generate.call_args.args[3]["required"] == ["slug"]
    async with factory() as s:
        assert await s.scalar(select(func.count(GenerationAttempt.id))) == 2


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (TimeoutError(), "outcome_unknown", "provider_outcome_unknown"),
        (TextError(401), "failed", "provider_auth"),
    ],
)
async def test_no_blind_retry(env, exc, status, code):
    api, _, generation, _ = env
    generation.text.generate.side_effect = exc
    key = headers()
    result = await api.post(PATH, json=ARTICLE, headers=key)
    with pytest.raises(EditorialError):
        await run_next(env)
    state = (await api.get(result.json()["status_url"])).json()
    assert state["status"] == status and state["error"]["code"] == code
    assert not state["error"]["retryable"]
    assert (await api.post(PATH, json=ARTICLE, headers=key)).status_code == 200
    generation.text.generate.assert_awaited_once()


async def test_interruption_and_expiration(env):
    api, factory, generation, maintenance = env
    url = await prepare(env)
    response = await api.post(url + "/covers", json=STORY, headers=headers())
    path = response.json()["status_url"]
    generation.storage.put_cover.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await run_next(env)
    generation.storage.cover_size.return_value = len(generation.storage.put_cover.call_args.args[1])
    async with factory() as s:
        await fail_interrupted_jobs(s)
        await s.commit()
        await maintenance.reconcile(s)
    assert (await api.get(path)).json()["status"] == "succeeded"
    generation.images.generate.assert_awaited_once()
    async with factory() as s:
        old = utcnow() - timedelta(days=91)
        await s.execute(update(EditorialPreparation).values(finished_at=old, expires_at=old))
        await s.commit()
        await maintenance.cleanup(Job(), s)
        assert await s.scalar(select(EditorialPreparation.input_json)) is None
    assert (await api.get(url)).status_code == 410
    assert len((await api.get(url + "/covers")).json()) == 1
    async with factory() as s:
        await s.execute(update(EditorialCover).values(finished_at=old, expires_at=old))
        await s.execute(update(GenerationAttempt).values(finished_at=old))
        await s.commit()
        await maintenance.cleanup(Job(), s)
        await maintenance.cleanup(Job(), s)
        assert await s.scalar(select(func.sum(EditorialUsage.calls))) == 2
        assert not await s.scalar(select(EditorialPreparation))
    generation.storage.delete_cover.assert_awaited_once()


async def test_missing_upload_after_restart(env):
    api, factory, generation, maintenance = env
    url = await prepare(env)
    path = (await api.post(url + "/covers", json=STORY, headers=headers())).json()["status_url"]
    generation.storage.put_cover.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await run_next(env)
    generation.storage.cover_size.side_effect = [TimeoutError(), None]
    async with factory() as s:
        await fail_interrupted_jobs(s)
        await s.commit()
        await maintenance.reconcile(s)
        assert (await api.get(path)).json()["status"] == "running"
        await maintenance.reconcile(s)
    assert (await api.get(path)).json()["error"]["code"] == "storage_error"
    generation.images.generate.assert_awaited_once()


async def test_failed_second_cover_preserves_first(env):
    api, _, generation, _ = env
    url = await prepare(env)
    await api.post(url + "/covers", json=STORY, headers=headers())
    await run_next(env)
    generation.images.generate.return_value = GeneratedImage(b"broken", "broken")
    await api.post(url + "/covers", json=STORY, headers=headers())
    with pytest.raises(EditorialError):
        await run_next(env)
    first, second = (await api.get(url + "/covers")).json()
    assert first["status"] == "succeeded"
    assert second["error"]["code"] == "invalid_model_output"
    assert (await api.get(url)).json()["suggestions"] == FIELDS


async def test_interruption_before_dispatch(env):
    api, factory, generation, maintenance = env
    response = await api.post(PATH, json=ARTICLE, headers=headers())
    async with factory() as s:
        assert await claim_due_job(s)
        await fail_interrupted_jobs(s)
        await s.commit()
        await maintenance.reconcile(s)
    await run_next(env)
    assert (await api.get(response.json()["status_url"])).json()["status"] == "succeeded"
    generation.text.generate.assert_awaited_once()


@pytest.mark.parametrize("valid", [True, False])
async def test_optional_caption_uses_actual_image(env, valid):
    api, factory, generation, _ = env
    url = await prepare(env)
    path = (await api.post(url + "/covers", json=STORY, headers=headers())).json()["status_url"]
    async with factory() as s:
        await s.execute(update(EditorialCover).values(alt_model="vision"))
        await s.commit()
    generation.text.generate.return_value = TextResult(
        content='{"alt":"Описание"}' if valid else "{}"
    )
    await run_next(env)
    state = (await api.get(path)).json()
    assert state["status"] == "succeeded"
    assert state.get("alt") == ("Описание" if valid else None)
    assert (
        generation.text.generate.call_args.args[-1]
        == generation.storage.put_cover.call_args.args[1]
    )


async def test_single_site_token_from_env(monkeypatch):
    from vashfindir.domain.editorial.commands import configure_clients

    monkeypatch.setenv("EDITORIAL_API_TOKEN", "site-secret")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(
        editorial_enabled=True,
        worker_enabled=True,
        editorial_text_url="https://example.test",
        editorial_text_api_key="test",
        editorial_text_model="text",
        editorial_text_cost=1,
        editorial_cover_cost=5,
        image_provider_url="https://example.test",
        image_provider_api_key="test",
        s3_endpoint_url="https://example.test",
        s3_region="test",
        s3_bucket="test",
        s3_access_key_id="test",
        s3_secret_access_key="test",
    )
    assert settings.editorial_ready and "site-secret" not in repr(settings)
    app = create_api_app(settings, factory)
    with patch("vashfindir.apps.api.app.create_s3_storage"):
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://site",
                headers={"X-API-Token": "site-secret"},
            ) as api,
        ):
            response = await api.post(PATH, json=ARTICLE, headers=headers())
            assert response.status_code == 202
            url = response.json()["status_url"]
            async with factory() as session:
                client = await session.get(ApiClient, "fin-dir-site")
                assert client.token_digest == digest("site-secret")
                assert (client.daily_limit, client.daily_budget, client.variant_limit) == (
                    10,
                    50000,
                    3,
                )
                assert "editorial:generate_cover" in client.scopes
            monkeypatch.setenv("EDITORIAL_API_TOKEN", "rotated")
            async with factory() as session:
                await configure_clients(session, Settings())
            assert (await api.get(url)).status_code == 401
            assert (await api.get(url, headers={"X-API-Token": "rotated"})).status_code == 200
    await engine.dispose()


async def test_repair_clipped_fields_only(env):
    _, factory, generation, _ = env
    broken = FIELDS | {"excerpt": "Анонс с обрывом на", "meta_description": "я" * 171}
    generation.text.generate.side_effect = [
        TextResult(content=json.dumps(broken)),
        TextResult(
            content=json.dumps(
                {
                    "excerpt": FIELDS["excerpt"],
                    "meta_description": FIELDS["meta_description"],
                    "title": "Подмена",
                }
            )
        ),
    ]
    await prepare(env)
    first, repair = generation.text.generate.await_args_list
    assert "maxLength" not in first.args[3]["properties"]["excerpt"]
    assert set(repair.args[3]["required"]) == {"excerpt", "meta_description"}
    assert "Повторная редактура" in repair.args[1]
    async with factory() as s:
        assert (await s.scalars(select(GenerationAttempt.prompt_version))).all() == ["v2", "v2"]


async def test_stop_after_second_incomplete_answer(env):
    api, _, generation, _ = env
    generation.text.generate.return_value = TextResult(
        content=json.dumps(FIELDS | {"title": "Услуги для"})
    )
    response = await api.post(PATH, json=ARTICLE, headers=headers())
    with pytest.raises(EditorialError):
        await run_next(env)
    result = (await api.get(response.json()["status_url"])).json()
    assert result["status"] == "failed" and result["error"]["code"] == "invalid_model_output"
    assert "suggestions" not in result
    assert generation.text.generate.await_count == 2


async def test_queued_v1_and_historical_results(env):
    api, factory, generation, _ = env
    response = await api.post(PATH, json=ARTICLE, headers=headers())
    async with factory() as s:
        await s.execute(update(EditorialPreparation).values(prompt_version="v1", model="old-model"))
        await s.commit()
    await run_next(env)
    call = generation.text.generate.call_args
    assert call.args[0] == "old-model"
    assert call.args[3]["properties"]["excerpt"]["maxLength"] == 300
    async with factory() as s:
        old = json.dumps(FIELDS | {"excerpt": "Незаконченный текст и"})
        await s.execute(update(EditorialPreparation).values(suggestions_json=old))
        await s.commit()
    saved = (await api.get(response.json()["status_url"])).json()
    assert saved["suggestions"]["excerpt"] == "Незаконченный текст и"


async def test_admin_settings_pinned_and_enforced(env):
    from vashfindir.domain.editorial.report import get_report
    from vashfindir.domain.editorial.settings import (
        LimitEdit,
        PromptEdit,
        publish_prompt,
        save_limits,
    )

    api, factory, generation, _ = env
    async with factory() as s:
        for stage in ["prepare", "cover"]:
            assert await publish_prompt(
                s, stage, PromptEdit(revision=0, body="Первый промпт"), "admin"
            )
    result = await api.post(PATH, json=ARTICLE, headers=headers())
    async with factory() as s:
        assert await publish_prompt(
            s, "prepare", PromptEdit(revision=1, body="Следующий промпт"), "admin"
        )
    await run_next(env)
    assert generation.text.generate.call_args.args[1] == "Первый промпт"
    url = result.json()["status_url"] + "/covers"
    await api.post(url, json=STORY, headers=headers())
    await run_next(env)
    assert (
        generation.images.generate.call_args.kwargs["prompt"]
        == "Первый промпт\n" + STORY["approved_story"]
    )
    async with factory() as s:
        report = await get_report(s, 30, 1, False, "")
        assert report.total == 2 and report.costs == {"RUB": 6}
        assert report.rows[0].version == "admin-1"
        assert report.rows[0].attempts[0].amount_minor == 5
        await s.commit()
        assert await save_limits(
            s, "site", LimitEdit(daily_limit=10, daily_budget=1, variant_limit=1), "admin"
        )
    assert (await api.post(url, json=STORY, headers=headers())).status_code == 429
    await prepare(env)
    assert generation.text.generate.call_args.args[1] == "Следующий промпт"
