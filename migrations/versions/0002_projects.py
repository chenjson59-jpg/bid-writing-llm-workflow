"""projects

Revision ID: 0002_projects
Revises: 0001_baseline
Create Date: 2026-12-09 10:00:00.000000

纯加法迁移：新增 project / project_document 两表，不触碰 task_history /
bidder_profile。无外键、无数据库 ENUM、无 server_default，口径与 0001 baseline 一致。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0002_projects'
down_revision: str | None = '0001_baseline'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'project',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('project', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_project_name'), ['name'], unique=False
        )

    op.create_table(
        'project_document',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('project_id', sa.Integer(), nullable=False),
        sa.Column('doc_id', sa.String(length=16), nullable=False),
        sa.Column('bundle_role', sa.String(length=20), nullable=False),
        sa.Column('version_index', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'project_id', 'doc_id', name='uq_project_document_project_doc'
        ),
    )
    with op.batch_alter_table('project_document', schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f('ix_project_document_doc_id'), ['doc_id'], unique=False
        )
        batch_op.create_index(
            batch_op.f('ix_project_document_project_id'),
            ['project_id'],
            unique=False,
        )


def downgrade() -> None:
    with op.batch_alter_table('project_document', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_project_document_project_id'))
        batch_op.drop_index(batch_op.f('ix_project_document_doc_id'))

    op.drop_table('project_document')
    with op.batch_alter_table('project', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_project_name'))

    op.drop_table('project')