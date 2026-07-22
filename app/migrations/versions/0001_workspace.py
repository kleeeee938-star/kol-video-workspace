"""Initial isolated workspace schema."""

from alembic import op

from app.workspace_db import Base

revision = "0001_workspace"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    Base.metadata.create_all(bind=op.get_bind())


def downgrade():
    Base.metadata.drop_all(bind=op.get_bind())
