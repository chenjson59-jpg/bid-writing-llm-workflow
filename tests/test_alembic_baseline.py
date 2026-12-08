"""Alembic baseline 迁移测试（T-096）。

全部离线、仅使用 tmp_path 下的 SQLite 文件库：
- upgrade head 的结构必须与 Base.metadata.create_all 完全一致；
- baseline 之后 autogenerate 检测不到任何剩余差异；
- downgrade base 干净回滚，upgrade/downgrade 可重复往返；
- 未注入 URL 且 settings.database_url 为空时显式报错。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from src.config import settings
from src.db.models import Base

REPO_ROOT = Path(__file__).resolve().parents[1]


def _alembic_config(url: str) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _async_url(db_file: Path) -> str:
    return f"sqlite+aiosqlite:///{db_file}"


def _sync_url(db_file: Path) -> str:
    return f"sqlite:///{db_file}"


def _snapshot(engine) -> dict[str, dict]:
    """反射库结构，返回可逐字段比较的快照（不含数据）。"""
    inspector = inspect(engine)
    snapshot: dict[str, dict] = {}
    for table in inspector.get_table_names():
        columns = [
            (
                column["name"],
                type(column["type"]).__name__,
                getattr(column["type"], "length", None),
                column["nullable"],
                column.get("default"),
            )
            for column in inspector.get_columns(table)
        ]
        primary_key = tuple(
            inspector.get_pk_constraint(table).get("constrained_columns") or []
        )
        indexes = sorted(
            (index["name"], tuple(index["column_names"]), index["unique"])
            for index in inspector.get_indexes(table)
        )
        snapshot[table] = {
            "columns": columns,
            "primary_key": primary_key,
            "indexes": indexes,
        }
    return snapshot


def _business_snapshot(engine) -> dict[str, dict]:
    snapshot = _snapshot(engine)
    snapshot.pop("alembic_version", None)
    return snapshot


def test_upgrade_head_schema_equals_create_all(tmp_path: Path) -> None:
    migrated_db = tmp_path / "migrated.db"
    reference_db = tmp_path / "reference.db"

    command.upgrade(_alembic_config(_async_url(migrated_db)), "head")

    reference_engine = create_engine(_sync_url(reference_db))
    Base.metadata.create_all(reference_engine)
    try:
        migrated_engine = create_engine(_sync_url(migrated_db))
        try:
            assert _business_snapshot(migrated_engine) == _business_snapshot(
                reference_engine
            )
        finally:
            migrated_engine.dispose()
    finally:
        reference_engine.dispose()


def test_autogenerate_detects_no_remaining_diff(tmp_path: Path) -> None:
    db_file = tmp_path / "autogen.db"
    command.upgrade(_alembic_config(_async_url(db_file)), "head")

    engine = create_engine(_sync_url(db_file))
    try:
        with engine.begin() as connection:
            context = MigrationContext.configure(
                connection,
                opts={
                    "compare_type": True,
                    "compare_server_default": True,
                },
            )
            assert compare_metadata(context, Base.metadata) == []
    finally:
        engine.dispose()


def test_downgrade_base_cleans_and_roundtrip_is_idempotent(tmp_path: Path) -> None:
    db_file = tmp_path / "roundtrip.db"
    config = _alembic_config(_async_url(db_file))

    command.upgrade(config, "head")
    command.downgrade(config, "base")

    engine = create_engine(_sync_url(db_file))
    try:
        # 业务表必须全部移除；alembic_version 即使保留也只能是空版本表。
        assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    finally:
        engine.dispose()

    for _ in range(2):
        command.upgrade(config, "head")
        command.downgrade(config, "base")
    command.upgrade(config, "head")

    reference_engine = create_engine(_sync_url(tmp_path / "reference.db"))
    Base.metadata.create_all(reference_engine)
    final_engine = create_engine(_sync_url(db_file))
    try:
        assert _business_snapshot(final_engine) == _business_snapshot(reference_engine)
    finally:
        reference_engine.dispose()
        final_engine.dispose()


def test_missing_url_raises_runtime_error(monkeypatch: pytest.MonkeyPatch,
                                          tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "database_url", "")
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    # 故意不注入 sqlalchemy.url；alembic.ini 中该值留空。
    with pytest.raises(RuntimeError):
        command.upgrade(config, "head")