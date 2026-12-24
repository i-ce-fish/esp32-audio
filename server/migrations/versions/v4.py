"""Client2 改用免费默认音色。"""

from alembic import op

revision = "v4"
down_revision = "v3"


def upgrade():
    op.execute(
        "UPDATE devices SET voice='piper:zh_CN-huayan-medium' WHERE role='client2'"
    )
