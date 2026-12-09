"""项目实体与项目-文档归属仓储测试（T-098，SQLite 文件库，全离线）。"""
from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.db import Base, repository
from src.db.session import set_session_factory

DOC_ID = "0123456789abcdef"


@pytest_asyncio.fixture
async def db(tmp_path):
    """把会话工厂切到 SQLite 文件库，测试后还原。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    set_session_factory(async_sessionmaker(engine, expire_on_commit=False))
    yield
    await engine.dispose()
    set_session_factory(None)


@pytest.mark.asyncio
async def test_create_and_get_project(db):
    project_id = await repository.create_project("示例招标项目", "项目描述")
    assert isinstance(project_id, int)

    project = await repository.get_project(project_id)
    assert project is not None
    assert project["id"] == project_id
    assert project["name"] == "示例招标项目"
    assert project["description"] == "项目描述"
    assert project["created_at"] is not None
    assert project["updated_at"] is None


@pytest.mark.asyncio
async def test_get_missing_project_returns_none(db):
    assert await repository.get_project(999) is None


@pytest.mark.asyncio
async def test_list_projects_ordered_by_id_desc(db):
    first = await repository.create_project("项目甲")
    second = await repository.create_project("项目乙")
    projects = await repository.list_projects()
    assert [p["id"] for p in projects] == [second, first]


@pytest.mark.asyncio
async def test_update_project_refreshes_updated_at(db):
    project_id = await repository.create_project("旧名称")
    before = await repository.get_project(project_id)
    assert before["updated_at"] is None

    result = await repository.update_project(project_id, "新名称", "新描述")
    assert result is True
    after = await repository.get_project(project_id)
    assert after["name"] == "新名称"
    assert after["description"] == "新描述"
    assert after["updated_at"] is not None


@pytest.mark.asyncio
async def test_update_missing_project_returns_false(db):
    assert await repository.update_project(999, "不存在") is False


@pytest.mark.asyncio
async def test_attach_list_and_detach_document(db):
    project_id = await repository.create_project("示例项目")
    attached = await repository.attach_document(
        project_id, DOC_ID, "main_tender", version_index=0
    )
    assert attached is True

    docs = await repository.list_project_documents(project_id)
    assert len(docs) == 1
    assert docs[0]["doc_id"] == DOC_ID
    assert docs[0]["bundle_role"] == "main_tender"
    assert docs[0]["version_index"] == 0
    assert docs[0]["created_at"] is not None

    assert await repository.detach_document(project_id, DOC_ID) is True
    assert await repository.list_project_documents(project_id) == []


@pytest.mark.asyncio
async def test_attach_document_is_upsert_without_duplicate_rows(db):
    project_id = await repository.create_project("示例项目")
    assert await repository.attach_document(project_id, DOC_ID, "main_tender") is True
    # 重复挂载同一文档：更新角色与版本，不产生重复行
    assert (
        await repository.attach_document(
            project_id, DOC_ID, "addendum", version_index=2
        )
        is True
    )
    docs = await repository.list_project_documents(project_id)
    assert len(docs) == 1
    assert docs[0]["bundle_role"] == "addendum"
    assert docs[0]["version_index"] == 2


@pytest.mark.asyncio
async def test_attach_to_missing_project_returns_false(db):
    assert await repository.attach_document(999, DOC_ID, "other") is False


@pytest.mark.asyncio
async def test_detach_missing_relation_returns_false(db):
    project_id = await repository.create_project("示例项目")
    assert await repository.detach_document(project_id, DOC_ID) is False


@pytest.mark.asyncio
async def test_delete_project_cascades_documents(db):
    project_id = await repository.create_project("示例项目")
    await repository.attach_document(project_id, DOC_ID, "main_tender")
    assert await repository.delete_project(project_id) is True

    assert await repository.get_project(project_id) is None
    assert await repository.list_project_documents(project_id) == []
    # 重复删除按不存在处理
    assert await repository.delete_project(project_id) is False


@pytest.mark.asyncio
async def test_delete_project_never_touches_filesystem_or_vectors(db, monkeypatch):
    """删除项目只动数据库两行，绝不调用文件系统或向量库（AGENTS.md §6）。"""

    def _boom(*args, **kwargs):
        raise AssertionError("仓储层不得触发文件系统删除")

    monkeypatch.setattr("shutil.rmtree", _boom)
    monkeypatch.setattr(
        "src.vectorstore.ingest.delete_document_vectors", _boom, raising=False
    )

    project_id = await repository.create_project("示例项目")
    await repository.attach_document(project_id, DOC_ID, "main_tender")
    assert await repository.delete_project(project_id) is True


@pytest.mark.asyncio
async def test_database_unavailable_failure_contract(db, monkeypatch):
    """库不可用：写操作返 None、布尔操作返 None、查询返空列表，与 profiles 口径一致。"""

    class BrokenSession:
        def __init__(self):
            pass

        async def __aenter__(self):
            raise RuntimeError("database is down")

        async def __aexit__(self, *exc):
            return False

    set_session_factory(lambda: BrokenSession())

    assert await repository.create_project("项目") is None
    assert await repository.get_project(1) is None
    assert await repository.list_projects() == []
    assert await repository.update_project(1, "名称") is None
    assert await repository.delete_project(1) is None
    assert await repository.attach_document(1, DOC_ID, "other") is None
    assert await repository.detach_document(1, DOC_ID) is None
    assert await repository.list_project_documents(1) == []



@pytest.mark.asyncio
async def test_list_document_projects_filters_by_doc_id(db):
    project_a = await repository.create_project("项目甲")
    project_b = await repository.create_project("项目乙")
    other_doc = "fedcba9876543210"

    assert await repository.attach_document(
        project_a, DOC_ID, "main_tender", version_index=0
    ) is True
    assert await repository.attach_document(
        project_a, other_doc, "addendum", version_index=1
    ) is True
    assert await repository.attach_document(
        project_b, DOC_ID, "main_tender", version_index=0
    ) is True

    rows = await repository.list_document_projects(DOC_ID)
    assert [row["doc_id"] for row in rows] == [DOC_ID, DOC_ID]
    assert [row["project_id"] for row in rows] == [project_a, project_b]
    for row in rows:
        assert {
            "id", "project_id", "doc_id", "bundle_role", "version_index", "created_at"
        } <= set(row)

    assert await repository.list_document_projects("missing-doc-id") == []
