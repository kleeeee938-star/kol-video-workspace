"""Add authoritative Brief content and product revision history."""

from alembic import op
import sqlalchemy as sa


revision = "0002_imports_and_history"
down_revision = "0001_workspace"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()

    def columns(table):
        return {column["name"] for column in sa.inspect(bind).get_columns(table)}

    def tables():
        return set(sa.inspect(bind).get_table_names())

    if "brief_content" not in columns("products"):
        with op.batch_alter_table("products") as batch:
            batch.add_column(sa.Column("brief_content", sa.Text(), nullable=False, server_default=""))
    op.execute("UPDATE products SET brief_content = notes WHERE brief_content = '' AND notes != ''")
    if "product_revisions" not in tables():
        op.create_table("product_revisions", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False), sa.Column("version", sa.Integer(), nullable=False), sa.Column("snapshot", sa.JSON(), nullable=False), sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
        op.create_index("ix_product_revisions_product_id", "product_revisions", ["product_id"])
    imported = columns("imported_sources")
    with op.batch_alter_table("imported_sources") as batch:
        if "source_kind" not in imported: batch.add_column(sa.Column("source_kind", sa.String(length=32), nullable=False, server_default="raw"))
        if "content_hash" not in imported: batch.add_column(sa.Column("content_hash", sa.String(length=64), nullable=False, server_default=""))
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("imported_sources")}
    if "ix_imported_sources_content_hash" not in indexes: op.create_index("ix_imported_sources_content_hash", "imported_sources", ["content_hash"])
    if "product_version" not in columns("projects"):
        with op.batch_alter_table("projects") as batch: batch.add_column(sa.Column("product_version", sa.Integer(), nullable=False, server_default="1"))
    blogger_columns = columns("bloggers")
    with op.batch_alter_table("bloggers") as batch:
        if "report" not in blogger_columns: batch.add_column(sa.Column("report", sa.Text(), nullable=False, server_default=""))
        if "xiaohongshu_id" not in blogger_columns: batch.add_column(sa.Column("xiaohongshu_id", sa.String(length=160), nullable=False, server_default=""))
        if "distillation_version" not in blogger_columns: batch.add_column(sa.Column("distillation_version", sa.Integer(), nullable=False, server_default="0"))
    blogger_indexes = {index["name"] for index in sa.inspect(bind).get_indexes("bloggers")}
    if "ix_bloggers_xiaohongshu_id" not in blogger_indexes: op.create_index("ix_bloggers_xiaohongshu_id", "bloggers", ["xiaohongshu_id"])
    if "distillation_jobs" not in tables():
        op.create_table("distillation_jobs", sa.Column("id", sa.String(length=64), primary_key=True), sa.Column("blogger_id", sa.Integer(), sa.ForeignKey("bloggers.id", ondelete="CASCADE"), nullable=False), sa.Column("profile_url", sa.Text(), nullable=False), sa.Column("xiaohongshu_id", sa.String(length=160), nullable=False), sa.Column("platform", sa.String(length=32), nullable=False), sa.Column("count", sa.Integer(), nullable=False), sa.Column("transcript_enabled", sa.Boolean(), nullable=False), sa.Column("mode", sa.String(length=8), nullable=False), sa.Column("status", sa.String(length=24), nullable=False), sa.Column("progress", sa.String(length=240), nullable=False), sa.Column("error", sa.Text(), nullable=False), sa.Column("result", sa.JSON(), nullable=False), sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
        op.create_index("ix_distillation_jobs_blogger_id", "distillation_jobs", ["blogger_id"])
        op.create_index("ix_distillation_jobs_status", "distillation_jobs", ["status"])
    if "project_history" not in tables():
        op.create_table("project_history", sa.Column("id", sa.Integer(), primary_key=True), sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False), sa.Column("reason", sa.String(length=120), nullable=False), sa.Column("snapshot", sa.JSON(), nullable=False), sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
        op.create_index("ix_project_history_project_id", "project_history", ["project_id"])


def downgrade():
    op.drop_index("ix_distillation_jobs_status", table_name="distillation_jobs")
    op.drop_index("ix_distillation_jobs_blogger_id", table_name="distillation_jobs")
    op.drop_table("distillation_jobs")
    op.drop_index("ix_project_history_project_id", table_name="project_history")
    op.drop_table("project_history")
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("product_version")
    with op.batch_alter_table("bloggers") as batch:
        batch.drop_index("ix_bloggers_xiaohongshu_id")
        batch.drop_column("distillation_version")
        batch.drop_column("xiaohongshu_id")
        batch.drop_column("report")
    with op.batch_alter_table("imported_sources") as batch:
        batch.drop_index("ix_imported_sources_content_hash")
        batch.drop_column("content_hash")
        batch.drop_column("source_kind")
    op.drop_index("ix_product_revisions_product_id", table_name="product_revisions")
    op.drop_table("product_revisions")
    with op.batch_alter_table("products") as batch:
        batch.drop_column("brief_content")
