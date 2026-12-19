"""add editorial preparations and cover generation

Revision ID: 3027d2f9fac2
Revises: 1e4f345860d0
Create Date: 2026-12-19 22:01:05.751609

"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "3027d2f9fac2"
down_revision: str | None = "1e4f345860d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_clients",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("token_digest", sa.String(), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("daily_limit", sa.Integer(), nullable=False),
        sa.Column("daily_budget", sa.Integer(), nullable=False),
        sa.Column("variant_limit", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_digest"),
    )
    op.create_table(
        "editorial_usage",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("cost_source", sa.String(), nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("day", "currency", "model", "cost_source"),
    )
    op.create_table(
        "editorial_commands",
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("operation", sa.String(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("resource_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("purge_at", sa.DateTime(), nullable=True),
        sa.Column("reserved", sa.Integer(), nullable=False),
        sa.Column("unit_cost", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("tariff_version", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["api_clients.id"],
        ),
        sa.PrimaryKeyConstraint("client_id", "key"),
        sa.UniqueConstraint("operation", "resource_id"),
    )
    op.create_index(
        op.f("ix_editorial_commands_created_at"), "editorial_commands", ["created_at"], unique=False
    )
    op.create_table(
        "editorial_preparations",
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("article_id", sa.String(), nullable=False),
        sa.Column("article_version", sa.Integer(), nullable=True),
        sa.Column("body_sha256", sa.String(), nullable=False),
        sa.Column("input_json", sa.String(), nullable=True),
        sa.Column("suggestions_json", sa.String(), nullable=True),
        sa.Column("next_variant", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("prompt_version", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("request_id", sa.String(), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["client_id"],
            ["api_clients.id"],
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_id"),
    )
    op.create_index(
        "ix_editorial_article",
        "editorial_preparations",
        ["client_id", "article_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_editorial_preparations_expires_at"),
        "editorial_preparations",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_editorial_preparations_status"), "editorial_preparations", ["status"], unique=False
    )
    op.create_table(
        "editorial_covers",
        sa.Column("preparation_id", sa.String(), nullable=False),
        sa.Column("variant", sa.Integer(), nullable=False),
        sa.Column("approved_story", sa.String(), nullable=True),
        sa.Column("style_version", sa.String(), nullable=False),
        sa.Column("object_key", sa.String(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("alt", sa.String(), nullable=True),
        sa.Column("alt_model", sa.String(), nullable=True),
        sa.Column("alt_cost", sa.Integer(), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("prompt_version", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("request_id", sa.String(), nullable=True),
        sa.Column("retryable", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["preparation_id"],
            ["editorial_preparations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "preparation_id"),
        sa.UniqueConstraint("job_id"),
        sa.UniqueConstraint("object_key"),
        sa.UniqueConstraint("preparation_id", "variant"),
    )
    op.create_index(
        op.f("ix_editorial_covers_expires_at"), "editorial_covers", ["expires_at"], unique=False
    )
    op.create_index(
        op.f("ix_editorial_covers_status"), "editorial_covers", ["status"], unique=False
    )
    op.create_table(
        "ai_generation_attempts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("preparation_id", sa.String(), nullable=False),
        sa.Column("cover_id", sa.String(), nullable=True),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("provider_request_id", sa.String(), nullable=True),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("prompt_version", sa.String(), nullable=False),
        sa.Column("phase", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("amount_minor", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("cost_source", sa.String(), nullable=False),
        sa.Column("tariff_version", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["cover_id", "preparation_id"],
            ["editorial_covers.id", "editorial_covers.preparation_id"],
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["jobs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["preparation_id"],
            ["editorial_preparations.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_id", "attempt_no"),
    )


def downgrade() -> None:
    op.drop_table("ai_generation_attempts")
    op.drop_index(op.f("ix_editorial_covers_status"), table_name="editorial_covers")
    op.drop_index(op.f("ix_editorial_covers_expires_at"), table_name="editorial_covers")
    op.drop_table("editorial_covers")
    op.drop_index(op.f("ix_editorial_preparations_status"), table_name="editorial_preparations")
    op.drop_index(op.f("ix_editorial_preparations_expires_at"), table_name="editorial_preparations")
    op.drop_index("ix_editorial_article", table_name="editorial_preparations")
    op.drop_table("editorial_preparations")
    op.drop_index(op.f("ix_editorial_commands_created_at"), table_name="editorial_commands")
    op.drop_table("editorial_commands")
    op.drop_table("editorial_usage")
    op.drop_table("api_clients")
