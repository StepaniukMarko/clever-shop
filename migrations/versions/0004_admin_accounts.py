"""phase 2F: individual administrators, server-side admin sessions, login attempts; audit log gets admin_id and target.

ADDITIVE and idempotent: no existing row or column is changed and NO account is created here (create the first owner with
`flask admin create-owner <login>`). downgrade() drops only what this revision created (accounts and sessions are lost).

Revision ID: 0004_admin_accounts
Revises: 0003_order_tokens_audit
"""
import sqlalchemy as sa
from alembic import op

revision = "0004_admin_accounts"
down_revision = "0003_order_tokens_audit"
branch_labels = None
depends_on = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _cols(t):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(t)}


def upgrade():
    have = _tables()
    if "admin_user" not in have:
        op.create_table(
            "admin_user",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("username", sa.String(20), nullable=False, unique=True),
            sa.Column("display_name", sa.String(100)),
            sa.Column("password_hash", sa.String(255), nullable=False),
            sa.Column("role", sa.String(10), nullable=False, server_default="manager"),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column("must_change_password", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime, nullable=False),
            sa.Column("password_changed_at", sa.DateTime),
            sa.Column("last_login_at", sa.DateTime))
    if "admin_session" not in have:
        op.create_table(
            "admin_session",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("admin_id", sa.Integer, sa.ForeignKey("admin_user.id"), nullable=False),
            sa.Column("created_at", sa.DateTime, nullable=False),
            sa.Column("last_seen_at", sa.DateTime, nullable=False),
            sa.Column("revoked_at", sa.DateTime),
            sa.Column("ip", sa.String(45)),
            sa.Column("user_agent", sa.String(120)))
        op.create_index("ix_admin_session_admin_id", "admin_session", ["admin_id"])
    if "admin_login_attempt" not in have:
        op.create_table(
            "admin_login_attempt",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("created_at", sa.DateTime, nullable=False),
            sa.Column("login_key", sa.String(32), nullable=False),
            sa.Column("ip", sa.String(45), nullable=False),
            sa.Column("outcome", sa.String(8), nullable=False, server_default="fail"))
        op.create_index("ix_admin_login_attempt_created_at", "admin_login_attempt", ["created_at"])
        op.create_index("ix_admin_login_attempt_login_key", "admin_login_attempt", ["login_key"])
    have = _cols("admin_audit_log")
    if "admin_id" not in have:
        op.add_column("admin_audit_log", sa.Column("admin_id", sa.Integer))        # no FK: the log must outlive everything
    if "target" not in have:
        op.add_column("admin_audit_log", sa.Column("target", sa.String(120)))


def downgrade():
    for t in ("admin_login_attempt", "admin_session", "admin_user"):
        if t in _tables():
            op.drop_table(t)
    for c in ("target", "admin_id"):
        if c in _cols("admin_audit_log"):
            op.drop_column("admin_audit_log", c)
