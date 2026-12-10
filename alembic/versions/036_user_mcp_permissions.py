"""Permisos extra del conector MCP por usuario (users.mcp_permissions).

Lista de permisos que habilitan herramientas del conector más allá de la lectura
general: ``read_products`` (ver productos, colecciones y canales de venta) y
``write_products`` (crear, editar y eliminar productos y colecciones, y publicarlos
en canales de venta). Vacía por defecto: nadie gana permisos con la migración.

Revision ID: 036
Revises: 035
Create Date: 2026-12-10
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "036"
down_revision = "035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "mcp_permissions",
            postgresql.ARRAY(sa.String()),
            nullable=False,
            server_default=sa.text("'{}'::varchar[]"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "mcp_permissions")
