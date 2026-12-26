"""记录故事反馈时间，旧记录按创建时间计算。"""

from alembic import op

revision = "v6"
down_revision = "v5"


def upgrade():
    op.execute("ALTER TABLE stories ADD COLUMN feedback_at INTEGER")
