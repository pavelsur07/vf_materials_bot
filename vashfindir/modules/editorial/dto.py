from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from vashfindir.domain.editorial.contracts import Failure, Suggestions


class State(BaseModel):
    id: str
    status: Literal["queued", "running", "succeeded", "failed", "outcome_unknown"]
    created_at: datetime
    expires_at: datetime | None = None
    error: Failure | None = None


class Preparation(State):
    article_id: str
    article_version: int | None
    body_sha256: str
    suggestions: Suggestions | None = None


class Cover(State):
    preparation_id: str
    variant: int
    approved_story: str
    file_url: str | None = None
    alt: str | None = None
