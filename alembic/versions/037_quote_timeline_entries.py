"""Línea de tiempo interna de cotizaciones (quote_timeline_entries).

Comentarios internos de SALES/ADMIN (``COMMENT``, editables por su autor, sin
borrado) e hitos automáticos (``EVENT``: cambios de estado, estado APRO IA,
estado del pago, Draft Order y pedido), que registra el listener de
``database.models.quote_timeline``. Las cotizaciones existentes no reciben
hitos retroactivos: el panel deriva su alta de ``quote_requests.created_at``.

Revision ID: 037
Revises: 036
Create Date: 2026-12-14
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "037"
down_revision = "036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "quote_timeline_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "quote_request_id",
            sa.Uuid(),
            sa.ForeignKey("quote_requests.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("metadata", postgresql.JSONB(), nullable=True),
        sa.Column(
            "author_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("author_name", sa.String(255), nullable=True),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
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
            "kind IN ('COMMENT', 'EVENT')", name="ck_quote_timeline_entries_kind"
        ),
    )
    op.create_index(
        "ix_quote_timeline_entries_quote_request_id",
        "quote_timeline_entries",
        ["quote_request_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_quote_timeline_entries_quote_request_id",
        table_name="quote_timeline_entries",
    )
    op.drop_table("quote_timeline_entries")
