"""Tag user_feedback rows with where they came from

POST /feedback used to accept anonymous submissions, and every row counted
toward automatic retraining. Rows now carry a source so training can ignore
the ones it cannot trust.

  user    submitted by a signed-in account
  system  collected by our own news pipeline (claim text starts "[<16 hex>] ")
  legacy  no account and not from the pipeline: old anonymous submissions,
          kept for reference but never used for training

Revision ID: 20261222000000
Revises: 20261028000000
"""
import re

from alembic import op
import sqlalchemy as sa

revision = '20261222000000'
down_revision = '20261028000000'
branch_labels = None
depends_on = None

_SYSTEM_PREFIX = re.compile(r"^\[[0-9a-f]{16}\] ")


def upgrade() -> None:
    bind = op.get_bind()
    columns = {c["name"] for c in sa.inspect(bind).get_columns("user_feedback")}
    if "source" not in columns:
        op.add_column("user_feedback",
                      sa.Column("source", sa.String(16), nullable=False, server_default="user"))
        op.create_index("ix_user_feedback_source", "user_feedback", ["source"])

    rows = bind.execute(sa.text(
        "SELECT id, claim_text FROM user_feedback WHERE user_id IS NULL")).fetchall()
    system = [{"i": r[0]} for r in rows if _SYSTEM_PREFIX.match(r[1] or "")]
    legacy = [{"i": r[0]} for r in rows if not _SYSTEM_PREFIX.match(r[1] or "")]
    if system:
        bind.execute(sa.text("UPDATE user_feedback SET source = 'system' WHERE id = :i"), system)
    if legacy:
        bind.execute(sa.text("UPDATE user_feedback SET source = 'legacy' WHERE id = :i"), legacy)


def downgrade() -> None:
    op.drop_index("ix_user_feedback_source", table_name="user_feedback")
    op.drop_column("user_feedback", "source")
