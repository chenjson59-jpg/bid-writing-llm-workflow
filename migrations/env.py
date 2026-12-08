"""Alembic 异步迁移环境（T-096 baseline）。

URL 解析顺序：AlembicConfig 注入的 ``sqlalchemy.url`` -> ``settings.database_url``；
两者皆空时显式抛错，绝不静默连接默认数据库。在线迁移使用异步引擎与 NullPool，
避免连接绑定事件循环；仅 sqlite 方言开启 batch 模式，为后续 ALTER 留路。
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.config import settings
from src.db.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def resolve_url() -> str:
    """解析迁移目标 URL：测试注入优先，兜底应用配置，皆空则显式失败。"""
    injected = config.get_main_option("sqlalchemy.url")
    if injected:
        return injected
    if settings.database_url:
        return settings.database_url
    raise RuntimeError(
        "未配置数据库 URL：测试请用 AlembicConfig.set_main_option 注入临时库，"
        "或在环境变量/.env 中设置 DATABASE_URL。"
    )


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL，不建立连接。"""
    url = resolve_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_migrations(connection) -> None:
    url = str(connection.engine.url)
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=url.startswith("sqlite"),
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """在线模式：异步引擎 + NullPool，迁移结束即释放连接。"""
    url = resolve_url()
    connectable = create_async_engine(url, poolclass=NullPool)
    async with connectable.connect() as connection:
        await connection.run_sync(_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())