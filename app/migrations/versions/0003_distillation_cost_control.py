"""Preserve distillation history and add cost-control metadata."""

from alembic import op
import sqlalchemy as sa


revision = "0003_distillation_cost_control"
down_revision = "0002_imports_and_history"
branch_labels = None
depends_on = None


def _job_columns(*, preserve_history: bool) -> list[sa.Column]:
    delete_rule = "SET NULL" if preserve_history else "CASCADE"
    return [
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("blogger_id", sa.Integer(), sa.ForeignKey("bloggers.id", ondelete=delete_rule), nullable=preserve_history),
        sa.Column("blogger_name", sa.String(length=160), nullable=False, server_default=""),
        sa.Column("normalized_identity", sa.String(length=240), nullable=False, server_default=""),
        sa.Column("cache_key", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("profile_url", sa.Text(), nullable=False),
        sa.Column("xiaohongshu_id", sa.String(length=160), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("transcript_enabled", sa.Boolean(), nullable=False),
        sa.Column("mode", sa.String(length=8), nullable=False),
        sa.Column("collection_mode", sa.String(length=16), nullable=False, server_default="economy"),
        sa.Column("refresh_public_content", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("request_budget", sa.Integer(), nullable=False, server_default="45"),
        sa.Column("request_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("request_stats", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("cache_hit", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("stage", sa.String(length=32), nullable=False, server_default="queued"),
        sa.Column("artifact_status", sa.String(length=32), nullable=False, server_default="none"),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("progress", sa.String(length=240), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade():
    op.create_table("distillation_jobs_v3", *_job_columns(preserve_history=True))
    op.execute(
        """
        INSERT INTO distillation_jobs_v3 (
            id, blogger_id, blogger_name, profile_url, xiaohongshu_id, platform, count,
            transcript_enabled, mode, status, progress, error, result, created_by, created_at, updated_at
        )
        SELECT d.id, d.blogger_id, COALESCE(b.name, ''), d.profile_url, d.xiaohongshu_id, d.platform, d.count,
               d.transcript_enabled, d.mode, d.status, d.progress, d.error, d.result,
               d.created_by, d.created_at, d.updated_at
        FROM distillation_jobs AS d
        LEFT JOIN bloggers AS b ON b.id = d.blogger_id
        """
    )
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("distillation_jobs")}
    for name in ("ix_distillation_jobs_blogger_id", "ix_distillation_jobs_status"):
        if name in indexes:
            op.drop_index(name, table_name="distillation_jobs")
    op.drop_table("distillation_jobs")
    op.rename_table("distillation_jobs_v3", "distillation_jobs")
    op.create_index("ix_distillation_jobs_blogger_id", "distillation_jobs", ["blogger_id"])
    op.create_index("ix_distillation_jobs_status", "distillation_jobs", ["status"])
    op.create_index("ix_distillation_jobs_normalized_identity", "distillation_jobs", ["normalized_identity"])
    op.create_index("ix_distillation_jobs_cache_key", "distillation_jobs", ["cache_key"])
    op.create_index("ix_distillation_jobs_idempotency_key", "distillation_jobs", ["idempotency_key"])


def downgrade():
    op.create_table("distillation_jobs_v2", *_job_columns(preserve_history=False))
    op.execute(
        """
        INSERT INTO distillation_jobs_v2 (
            id, blogger_id, blogger_name, normalized_identity, cache_key, idempotency_key,
            profile_url, xiaohongshu_id, platform, count, transcript_enabled, mode,
            collection_mode, refresh_public_content, request_budget, request_count, request_stats,
            cache_hit, stage, artifact_status, status, progress, error, result, created_by, created_at, updated_at
        )
        SELECT id, blogger_id, blogger_name, normalized_identity, cache_key, idempotency_key,
               profile_url, xiaohongshu_id, platform, count, transcript_enabled, mode,
               collection_mode, refresh_public_content, request_budget, request_count, request_stats,
               cache_hit, stage, artifact_status, status, progress, error, result, created_by, created_at, updated_at
        FROM distillation_jobs
        WHERE blogger_id IS NOT NULL
        """
    )
    for name in (
        "ix_distillation_jobs_blogger_id", "ix_distillation_jobs_status",
        "ix_distillation_jobs_normalized_identity", "ix_distillation_jobs_cache_key",
        "ix_distillation_jobs_idempotency_key",
    ):
        op.drop_index(name, table_name="distillation_jobs")
    op.drop_table("distillation_jobs")
    op.rename_table("distillation_jobs_v2", "distillation_jobs")
    op.create_index("ix_distillation_jobs_blogger_id", "distillation_jobs", ["blogger_id"])
    op.create_index("ix_distillation_jobs_status", "distillation_jobs", ["status"])
