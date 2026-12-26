"""为 Client1 保存故事提示词。"""

from alembic import op

revision = "v5"
down_revision = "v4"


def upgrade():
    op.execute("ALTER TABLE devices ADD COLUMN pitch_prompt TEXT")
    op.execute("ALTER TABLE devices ADD COLUMN write_prompt TEXT")
