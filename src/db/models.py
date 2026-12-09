"""数据库模型：投标人资料、任务历史与项目容器（ADR-008）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """所有 ORM 模型的公共基类。"""


class TaskHistory(Base):
    """任务历史：解析与编写任务的元数据，跨重启可查。"""

    __tablename__ = "task_history"

    job_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    doc_id: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    source_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BidderProfile(Base):
    """投标人资料：编写任务提交的公司与资质信息。"""

    __tablename__ = "bidder_profile"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_name: Mapped[str] = mapped_column(String(255), index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Project(Base):
    """项目容器：聚合一份招标项目下的主文件/补遗/清单/图纸等多份文档（T-098）。"""

    __tablename__ = "project"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ProjectDocument(Base):
    """项目-文档归属关系：文档在项目内的 bundle 角色与版本序号（T-098）。

    无数据库外键（沿用 baseline 口径，doc_id 父表仍在文件系统），引用完整性
    由仓储层同事务保证；(project_id, doc_id) 唯一，重复挂载走 upsert。
    """

    __tablename__ = "project_document"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "doc_id", name="uq_project_document_project_doc"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    doc_id: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    bundle_role: Mapped[str] = mapped_column(String(20), nullable=False)
    version_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
