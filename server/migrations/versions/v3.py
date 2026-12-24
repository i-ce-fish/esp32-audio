"""按角色迁移旧默认唤醒词。"""

from alembic import op

revision = "v3"
down_revision = "v2"


def upgrade():
    op.execute("UPDATE devices SET wake=3 WHERE role='client1' AND wake=1")
    op.execute("UPDATE devices SET wake=4 WHERE role='client2' AND wake=1")
