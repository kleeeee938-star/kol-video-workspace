"""Add structured report history and feedback records."""

from alembic import op
import sqlalchemy as sa


revision = "0004_report_revisions_feedback"
down_revision = "0003_distillation_cost_control"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    for table_name in ("viral_items", "bloggers"):
        if table_name in tables and "report_document" not in {column["name"] for column in inspector.get_columns(table_name)}:
            op.add_column(table_name, sa.Column("report_document", sa.JSON(), nullable=False, server_default="{}"))
    if "report_revisions" not in tables:
        op.create_table(
            "report_revisions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("asset_type", sa.String(length=16), nullable=False),
            sa.Column("asset_id", sa.Integer(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("report", sa.Text(), nullable=False, server_default=""),
            sa.Column("document", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("source_content", sa.Text(), nullable=False, server_default=""),
            sa.Column("source_kind", sa.String(length=32), nullable=False, server_default="generated"),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_report_revisions_asset_type", "report_revisions", ["asset_type"])
        op.create_index("ix_report_revisions_asset_id", "report_revisions", ["asset_id"])
    if "report_feedback" not in tables:
        op.create_table(
            "report_feedback",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("asset_type", sa.String(length=16), nullable=False),
            sa.Column("asset_id", sa.Integer(), nullable=False),
            sa.Column("revision_id", sa.Integer(), sa.ForeignKey("report_revisions.id"), nullable=True),
            sa.Column("section_id", sa.String(length=80), nullable=False, server_default=""),
            sa.Column("quoted_text", sa.Text(), nullable=False, server_default=""),
            sa.Column("feedback", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
            sa.Column("result_revision_id", sa.Integer(), sa.ForeignKey("report_revisions.id"), nullable=True),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_report_feedback_asset_type", "report_feedback", ["asset_type"])
        op.create_index("ix_report_feedback_asset_id", "report_feedback", ["asset_id"])
        op.create_index("ix_report_feedback_status", "report_feedback", ["status"])


def downgrade():
    op.drop_index("ix_report_feedback_status", table_name="report_feedback")
    op.drop_index("ix_report_feedback_asset_id", table_name="report_feedback")
    op.drop_index("ix_report_feedback_asset_type", table_name="report_feedback")
    op.drop_table("report_feedback")
    op.drop_index("ix_report_revisions_asset_id", table_name="report_revisions")
    op.drop_index("ix_report_revisions_asset_type", table_name="report_revisions")
    op.drop_table("report_revisions")
    for table_name in ("bloggers", "viral_items"):
        op.drop_column(table_name, "report_document")
