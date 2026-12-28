"""Comprobantes de transferencia que sube el cliente (transfer_receipts).

Los sube desde la página «Comprobantes» de su cuenta para los pedidos con
transferencia pendientes de confirmar. El archivo queda en S3.

La migración de Vambee IA (rama sin desplegar) pasa a ser la ``040``.

Revision ID: 039
Revises: 038
Create Date: 2026-12-23
"""
import sqlalchemy as sa
from alembic import op

revision = "039"
down_revision = "038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "transfer_receipts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_id",
            sa.Uuid(),
            sa.ForeignKey("shopify_orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("file_name", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("s3_bucket", sa.String(255), nullable=False),
        sa.Column("s3_key", sa.String(512), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("apro_ia_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("apro_ia_error", sa.Text(), nullable=True),
        sa.Column("transfer_folio", sa.String(64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('SUBIENDO', 'RECIBIDO', 'APROBADO', 'RECHAZADO')",
            name="ck_transfer_receipts_status",
        ),
    )
    op.create_index(
        "ix_transfer_receipts_order_id", "transfer_receipts", ["order_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_transfer_receipts_order_id", table_name="transfer_receipts")
    op.drop_table("transfer_receipts")
