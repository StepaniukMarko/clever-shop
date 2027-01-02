"""phase 2E: order.access_token_hash (customer order-page token, hash only) and the admin_audit_log table.

ADDITIVE and idempotent. No existing row is modified: every existing order keeps NULL = it simply has no public order page
(there is deliberately no shared fallback). downgrade() drops only what this revision created (the audit log is lost).

Revision ID: 0003_order_tokens_audit
Revises: 0002_payment_state
"""
import sqlalchemy as sa
from alembic import op

revision = "0003_order_tokens_audit"
down_revision = "0002_payment_state"
branch_labels = None
depends_on = None


def _insp():
    return sa.inspect(op.get_bind())


def upgrade():
    if "order" not in _insp().get_table_names():
        raise RuntimeError("Table 'order' is missing. Start the app once on an empty DB instead of running this migration.")
    if "access_token_hash" not in {c["name"] for c in _insp().get_columns("order")}:
        op.add_column("order", sa.Column("access_token_hash", sa.String(64), nullable=True))
    if "ix_order_access_token_hash" not in {i["name"] for i in _insp().get_indexes("order")}:
        op.create_index("ix_order_access_token_hash", "order", ["access_token_hash"], unique=True)
    if "admin_audit_log" not in _insp().get_table_names():
        op.create_table(
            "admin_audit_log",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("created_at", sa.DateTime, nullable=False),
            sa.Column("actor", sa.String(20), nullable=False, server_default="admin"),
            sa.Column("session_tag", sa.String(12)),
            sa.Column("ip", sa.String(45)),
            sa.Column("user_agent", sa.String(120)),
            sa.Column("action", sa.String(40), nullable=False),
            sa.Column("order_id", sa.Integer),
            sa.Column("result", sa.String(40), nullable=False),
            sa.Column("detail", sa.String(300)),
        )
    if "ix_admin_audit_log_order_id" not in {i["name"] for i in _insp().get_indexes("admin_audit_log")}:
        op.create_index("ix_admin_audit_log_order_id", "admin_audit_log", ["order_id"])


def downgrade():
    if "admin_audit_log" in _insp().get_table_names():
        op.drop_table("admin_audit_log")
    if "ix_order_access_token_hash" in {i["name"] for i in _insp().get_indexes("order")}:
        op.drop_index("ix_order_access_token_hash", table_name="order")
    if "access_token_hash" in {c["name"] for c in _insp().get_columns("order")}:
        op.drop_column("order", "access_token_hash")
