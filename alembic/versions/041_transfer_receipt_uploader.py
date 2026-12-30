"""Quién del equipo subió un comprobante de transferencia desde el panel.

``NULL`` en ambas = lo subió el cliente desde su cuenta. El nombre se guarda
aparte para no perderlo si se elimina el usuario.

Revision ID: 041
Revises: 040
Create Date: 2026-12-30
"""
import sqlalchemy as sa
from alembic import op

revision = "041"
down_revision = "040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "transfer_receipts",
        sa.Column(
            "uploaded_by_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "transfer_receipts", sa.Column("uploaded_by_name", sa.String(255), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("transfer_receipts", "uploaded_by_name")
    op.drop_column("transfer_receipts", "uploaded_by_user_id")
