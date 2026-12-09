"""Alembic 0002 project 两表迁移测试（T-098，全离线临时 SQLite）。

覆盖：
- 0001 旧库带数据升级到 0002：旧两表数据逐字段不变、版本推进、新两表就位；
- downgrade 0001：新表消失、旧表与数据完好；upgrade/downgrade 两轮往返；
- upgrade head 结构与 Base.metadata.create_all 反射快照完全一致；
- compare_metadata 检测不到剩余差异。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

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
        unique_constraints = sorted(
            tuple(uc["column_names"])
            for uc in inspector.get_unique_constraints(table)
        )
        snapshot[table] = {
            "columns": columns,
            "primary_key": primary_key,
            "indexes": indexes,
            "unique_constraints": unique_constraints,
        }
    return snapshot


def _business_snapshot(engine) -> dict[str, dict]:
    snapshot = _snapshot(engine)
    snapshot.pop("alembic_version", None)
    return snapshot


def _seed_legacy_data(engine) -> None:
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO task_history (job_id, kind, doc_id, source_name, status, "
                "options, summary, error, created_at, finished_at) "
                "VALUES ('job-legacy', 'parse', '0123456789abcdef', '旧文件.pdf', "
                "'succeeded', :options, :summary, NULL, :created, :finished)"
            ),
            {
                "options": '{"extract": true}',
                "summary": '{"pages": 10}',
                "created": now,
                "finished": now,
            },
        )
        conn.execute(
            text(
                "INSERT INTO bidder_profile (company_name, data, created_at) "
                "VALUES ('旧公司', :data, :created)"
            ),
            {"data": '{"address": "北京"}', "created": now},
        )


def _legacy_rows(engine) -> dict:
    with engine.connect() as conn:
        task = conn.execute(
            text(
                "SELECT job_id, kind, doc_id, source_name, status, options, summary "
                "FROM task_history WHERE job_id='job-legacy'"
            )
        ).mappings().one()
        profile = conn.execute(
            text(
                "SELECT company_name, data FROM bidder_profile "
                "WHERE company_name='旧公司'"
            )
        ).mappings().one()
    return {"task": dict(task), "profile": dict(profile)}


def test_0001_with_data_upgrades_to_0002_and_preserves_legacy(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    config = _alembic_config(_async_url(db_file))

    # 先升到 0001 并写入旧两表数据
    command.upgrade(config, "0001_baseline")
    engine = create_engine(_sync_url(db_file))
    try:
        _seed_legacy_data(engine)
        before = _legacy_rows(engine)
    finally:
        engine.dispose()

    # 再升到 head（0002）
    command.upgrade(config, "head")
    engine = create_engine(_sync_url(db_file))
    try:
        inspector = inspect(engine)
        assert "project" in inspector.get_table_names()
        assert "project_document" in inspector.get_table_names()
        version = engine.connect().execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar()
        assert version == "0002_projects"
        # 旧两表数据逐字段不变
        assert _legacy_rows(engine) == before

        project_cols = {col["name"] for col in inspector.get_columns("project")}
        assert project_cols == {"id", "name", "description", "created_at", "updated_at"}
        doc_cols = {
            col["name"] for col in inspector.get_columns("project_document")
        }
        assert doc_cols == {
            "id",
            "project_id",
            "doc_id",
            "bundle_role",
            "version_index",
            "created_at",
        }
        unique = {
            tuple(uc["column_names"])
            for uc in inspector.get_unique_constraints("project_document")
        }
        assert ("project_id", "doc_id") in unique
    finally:
        engine.dispose()

    # 回滚到 0001：新表消失，旧表与数据完好
    command.downgrade(config, "0001_baseline")
    engine = create_engine(_sync_url(db_file))
    try:
        table_names = set(inspect(engine).get_table_names())
        assert "project" not in table_names
        assert "project_document" not in table_names
        assert {"task_history", "bidder_profile"} <= table_names
        assert _legacy_rows(engine) == before
        version = engine.connect().execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar()
        assert version == "0001_baseline"
    finally:
        engine.dispose()


def test_upgrade_downgrade_roundtrip_idempotent(tmp_path: Path) -> None:
    db_file = tmp_path / "roundtrip.db"
    config = _alembic_config(_async_url(db_file))

    for _ in range(2):
        command.upgrade(config, "head")
        command.downgrade(config, "0001_baseline")
    command.upgrade(config, "head")

    migrated_engine = create_engine(_sync_url(db_file))
    reference_engine = create_engine(_sync_url(tmp_path / "reference.db"))
    Base.metadata.create_all(reference_engine)
    try:
        assert _business_snapshot(migrated_engine) == _business_snapshot(
            reference_engine
        )
    finally:
        migrated_engine.dispose()
        reference_engine.dispose()


def test_head_schema_equals_create_all(tmp_path: Path) -> None:
    migrated_db = tmp_path / "migrated.db"
    reference_db = tmp_path / "reference.db"
    command.upgrade(_alembic_config(_async_url(migrated_db)), "head")

    reference_engine = create_engine(_sync_url(reference_db))
    Base.metadata.create_all(reference_engine)
    migrated_engine = create_engine(_sync_url(migrated_db))
    try:
        assert _business_snapshot(migrated_engine) == _business_snapshot(
            reference_engine
        )
    finally:
        reference_engine.dispose()
        migrated_engine.dispose()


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
