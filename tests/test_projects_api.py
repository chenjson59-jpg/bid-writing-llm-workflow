"""项目与项目文档 HTTP 接口测试（T-098）。

monkeypatch api.routes 内的仓储函数，不连真实数据库；manifest 校验落在
conftest 重定向后的 tmp_path PARSED_DIR，全离线。
"""
from __future__ import annotations

import json

import pytest

DOC_ID = "0123456789abcdef"
CREATED_AT = "2026-12-09T10:00:00+08:00"


class FakeProjectStore:
    """内存假仓储：返回口径与真实仓储一致（None/False/[]/id）。"""

    def __init__(self) -> None:
        self.projects: dict[int, dict] = {}
        self.documents: dict[int, list[dict]] = {}
        self.next_id = 1
        self.fail_writes = False

    async def create_project(self, name, description=None):
        if self.fail_writes:
            return None
        pid = self.next_id
        self.next_id += 1
        self.projects[pid] = {
            "id": pid,
            "name": name,
            "description": description,
            "created_at": CREATED_AT,
            "updated_at": None,
        }
        self.documents[pid] = []
        return pid

    async def get_project(self, project_id):
        return self.projects.get(project_id)

    async def list_projects(self, limit=100):
        return sorted(self.projects.values(), key=lambda item: item["id"], reverse=True)

    async def update_project(self, project_id, name, description=None):
        if self.fail_writes:
            return None
        if project_id not in self.projects:
            return False
        self.projects[project_id]["name"] = name
        self.projects[project_id]["description"] = description
        self.projects[project_id]["updated_at"] = CREATED_AT
        return True

    async def delete_project(self, project_id):
        if self.fail_writes:
            return None
        if project_id not in self.projects:
            return False
        self.projects.pop(project_id)
        self.documents.pop(project_id, None)
        return True

    async def attach_document(
        self, project_id, doc_id, bundle_role, version_index=0
    ):
        if self.fail_writes:
            return None
        if project_id not in self.projects:
            return False
        for doc in self.documents[project_id]:
            if doc["doc_id"] == doc_id:
                doc["bundle_role"] = bundle_role
                doc["version_index"] = version_index
                return True
        self.documents[project_id].append(
            {
                "id": len(self.documents[project_id]) + 1,
                "project_id": project_id,
                "doc_id": doc_id,
                "bundle_role": bundle_role,
                "version_index": version_index,
                "created_at": CREATED_AT,
            }
        )
        return True

    async def detach_document(self, project_id, doc_id):
        if self.fail_writes:
            return None
        docs = self.documents.get(project_id)
        if not docs or not any(doc["doc_id"] == doc_id for doc in docs):
            return False
        self.documents[project_id] = [doc for doc in docs if doc["doc_id"] != doc_id]
        return True

    async def list_project_documents(self, project_id):
        return list(self.documents.get(project_id, []))


@pytest.fixture
def fake_store(monkeypatch):
    from api import routes

    store = FakeProjectStore()
    monkeypatch.setattr(routes, "create_project", store.create_project)
    monkeypatch.setattr(routes, "get_project", store.get_project)
    monkeypatch.setattr(routes, "list_projects", store.list_projects)
    monkeypatch.setattr(routes, "update_project", store.update_project)
    monkeypatch.setattr(routes, "delete_project", store.delete_project)
    monkeypatch.setattr(routes, "attach_document", store.attach_document)
    monkeypatch.setattr(routes, "detach_document", store.detach_document)
    monkeypatch.setattr(
        routes, "list_project_documents", store.list_project_documents
    )
    return store


def _write_manifest(routes_module, doc_id: str) -> None:
    parsed_dir = routes_module.PARSED_DIR / doc_id
    parsed_dir.mkdir(parents=True, exist_ok=True)
    (parsed_dir / "manifest.json").write_text(
        json.dumps({"doc_id": doc_id}), encoding="utf-8"
    )


def test_project_crud_success_flow(client, fake_store):
    # 创建（服务端 strip 名称；描述空串归一为 None）
    resp = client.post(
        "/api/projects",
        json={"name": "  示例招标项目  ", "description": "   "},
    )
    assert resp.status_code == 201
    body = resp.json()
    pid = body["id"]
    assert body["name"] == "示例招标项目"
    assert body["description"] is None

    # 列表 id 倒序
    second = client.post("/api/projects", json={"name": "项目乙"}).json()["id"]
    listing = client.get("/api/projects").json()
    assert [item["id"] for item in listing] == [second, pid]

    # 更新
    assert client.put(
        f"/api/projects/{pid}", json={"name": "新项目名", "description": "描述"}
    ).status_code == 200

    # 删除
    resp = client.delete(f"/api/projects/{pid}")
    assert resp.status_code == 200
    assert resp.json() == {"deleted": True}
    assert client.get(f"/api/projects/{pid}").status_code == 404


def test_get_detail_includes_documents(client, fake_store):
    from api import routes

    pid = client.post("/api/projects", json={"name": "示例项目"}).json()["id"]
    _write_manifest(routes, DOC_ID)

    resp = client.post(
        f"/api/projects/{pid}/documents",
        json={"doc_id": DOC_ID, "bundle_role": "main_tender", "version_index": 0},
    )
    assert resp.status_code == 201
    assert resp.json()["doc_id"] == DOC_ID

    detail = client.get(f"/api/projects/{pid}").json()
    assert detail["id"] == pid
    assert len(detail["documents"]) == 1
    assert detail["documents"][0]["bundle_role"] == "main_tender"


def test_attach_upsert_and_detach(client, fake_store):
    from api import routes

    pid = client.post("/api/projects", json={"name": "示例项目"}).json()["id"]
    _write_manifest(routes, DOC_ID)
    url = f"/api/projects/{pid}/documents"
    payload = {"doc_id": DOC_ID, "bundle_role": "main_tender"}

    assert client.post(url, json=payload).status_code == 201
    payload["bundle_role"] = "addendum"
    payload["version_index"] = 2
    assert client.post(url, json=payload).status_code == 201

    docs = client.get(f"/api/projects/{pid}").json()["documents"]
    assert len(docs) == 1
    assert docs[0]["bundle_role"] == "addendum"
    assert docs[0]["version_index"] == 2

    resp = client.delete(f"/api/projects/{pid}/documents/{DOC_ID}")
    assert resp.status_code == 200
    assert client.get(f"/api/projects/{pid}").json()["documents"] == []


def test_attach_without_manifest_returns_404(client, fake_store):
    pid = client.post("/api/projects", json={"name": "示例项目"}).json()["id"]
    # 不写 manifest：文档未解析，挂载必须 404
    resp = client.post(
        f"/api/projects/{pid}/documents",
        json={"doc_id": DOC_ID, "bundle_role": "main_tender"},
    )
    assert resp.status_code == 404
    # 未触碰仓储
    assert fake_store.documents[pid] == []


def test_endpoints_on_missing_project_return_404(client, fake_store):
    assert client.get("/api/projects/999").status_code == 404
    assert (
        client.put("/api/projects/999", json={"name": "名称"}).status_code == 404
    )
    assert client.delete("/api/projects/999").status_code == 404
    assert (
        client.delete(f"/api/projects/999/documents/{DOC_ID}").status_code == 404
    )


def test_detach_missing_relation_returns_404(client, fake_store):
    pid = client.post("/api/projects", json={"name": "示例项目"}).json()["id"]
    assert (
        client.delete(f"/api/projects/{pid}/documents/{DOC_ID}").status_code == 404
    )


def test_create_blank_name_returns_422(client, fake_store):
    resp = client.post("/api/projects", json={"name": "   "})
    assert resp.status_code == 422


def test_attach_validation_errors_422(client, fake_store):
    from api import routes

    pid = client.post("/api/projects", json={"name": "示例项目"}).json()["id"]
    _write_manifest(routes, DOC_ID)
    url = f"/api/projects/{pid}/documents"

    # doc_id 不符合 16 位小写 hex
    assert (
        client.post(
            url, json={"doc_id": "XYZ", "bundle_role": "main_tender"}
        ).status_code
        == 422
    )
    # bundle_role 非枚举
    assert (
        client.post(
            url, json={"doc_id": DOC_ID, "bundle_role": "not_a_role"}
        ).status_code
        == 422
    )
    # version_index 负数
    assert (
        client.post(
            url,
            json={
                "doc_id": DOC_ID,
                "bundle_role": "main_tender",
                "version_index": -1,
            },
        ).status_code
        == 422
    )


def test_create_db_unavailable_returns_503(client, fake_store):
    fake_store.fail_writes = True
    resp = client.post("/api/projects", json={"name": "示例项目"})
    assert resp.status_code == 503


def test_delete_db_unavailable_returns_503(client, fake_store):
    fake_store.fail_writes = True
    resp = client.delete("/api/projects/1")
    assert resp.status_code == 503


def test_list_projects_empty_when_no_data(client, fake_store):
    resp = client.get("/api/projects")
    assert resp.status_code == 200
    assert resp.json() == []
