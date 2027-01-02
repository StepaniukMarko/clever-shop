"""payment state phase 2D: order.payment_method / stock_state / reserved_until / paid_at / liqpay_payment_id / payment_note
and the payment_event audit + idempotency table.

Purely ADDITIVE and idempotent (safe if db.create_all() already created some of it). No existing order row is modified:
every new order column is NULL for existing orders (NULL stock_state = "derive from status", the pre-2D rule).
No data is deleted. downgrade() drops only the objects created here (payment history recorded in payment_event is lost).

Revision ID: 0002_payment_state
Revises: 0001_catalog_schema
"""
import sqlalchemy as sa
from alembic import op

revision = "0002_payment_state"
down_revision = "0001_catalog_schema"
branch_labels = None
depends_on = None

COLS = (
    ("payment_method", sa.String(20)),
    ("stock_state", sa.String(20)),
    ("reserved_until", sa.DateTime()),
    ("paid_at", sa.DateTime()),
    ("liqpay_payment_id", sa.String(64)),
    ("payment_note", sa.String(300)),
)


def _insp():
    return sa.inspect(op.get_bind())


def upgrade():
    if "order" not in _insp().get_table_names():
        raise RuntimeError("Table 'order' is missing. Start the app once on an empty DB instead of running this migration.")
    have = {c["name"] for c in _insp().get_columns("order")}
    for name, typ in COLS:
        if name not in have:
            op.add_column("order", sa.Column(name, typ, nullable=True))
    if "payment_event" not in _insp().get_table_names():
        op.create_table(
            "payment_event",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("order_id", sa.Integer, sa.ForeignKey("order.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("liqpay_payment_id", sa.String(64), nullable=False),
            sa.Column("event_status", sa.String(30), nullable=False),
            sa.Column("amount", sa.Float),
            sa.Column("currency", sa.String(8)),
            sa.Column("outcome", sa.String(40), nullable=False),
            sa.Column("source", sa.String(20), nullable=False, server_default="callback"),
            sa.Column("created_at", sa.DateTime),
            sa.UniqueConstraint("order_id", "liqpay_payment_id", "event_status", name="uq_payment_event_once"),
        )
    if "ix_payment_event_order_id" not in {i["name"] for i in _insp().get_indexes("payment_event")}:
        op.create_index("ix_payment_event_order_id", "payment_event", ["order_id"])


def downgrade():
    if "payment_event" in _insp().get_table_names():
        op.drop_table("payment_event")
    have = {c["name"] for c in _insp().get_columns("order")}
    for name, _ in reversed(COLS):
        if name in have:
            op.drop_column("order", name)
