"""睡前文稿、反馈及单段缓存。"""

from alembic import op

revision = "v2"
down_revision = "v1"


def upgrade():
    for column in (
        "metadata TEXT",
        "vector TEXT",
        "explored INTEGER",
        "feedback INTEGER DEFAULT 0",
        "review TEXT",
        "interacted INTEGER DEFAULT 0",
    ):
        op.execute(f"ALTER TABLE stories ADD COLUMN {column}")
    op.execute("ALTER TABLE parts ADD COLUMN pcm BLOB")
    op.execute("ALTER TABLE parts ADD COLUMN done INTEGER DEFAULT 0")
    op.execute("CREATE INDEX parts_story ON parts(story, id)")
    op.execute("CREATE INDEX stories_device ON stories(device, id)")
    op.execute("""
        DELETE FROM parts WHERE story IN (
            SELECT id FROM stories WHERE id NOT IN (
                SELECT max(s.id) FROM stories s JOIN parts p ON p.story=s.id
                GROUP BY s.device
            )
        )
    """)
    op.execute("UPDATE parts SET done=1 WHERE audio IS NULL")
    op.execute("UPDATE stories SET budget=min(budget,1500000)")
