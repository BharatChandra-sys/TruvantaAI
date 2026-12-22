# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Count wrong guesses against each password-reset code

The reset endpoint limited guesses only per IP, and the IP could be faked, so
the six-digit code could be brute-forced. Each code now records its wrong
guesses and stops working after a few.

Revision ID: 20261223000000
Revises: 20261222000000
"""
from alembic import op
import sqlalchemy as sa

revision = '20261223000000'
down_revision = '20261222000000'
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("password_reset_otps")}
    if "failed_attempts" not in columns:
        op.add_column("password_reset_otps",
                      sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("password_reset_otps")}
    if "failed_attempts" in columns:
        op.drop_column("password_reset_otps", "failed_attempts")
