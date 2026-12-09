"""inspect 子命令：查看索引内容或执行检索自检。"""
from __future__ import annotations

import json
import sys
from typing import Any

from src.db import repository
from src.db.session import run_isolated
from src.vectorstore.ingest import get_collection
from src.vectorstore.retrieval import ChromaRetriever


def register(subparsers) -> None:
    p = subparsers.add_parser("inspect", help="查看索引内容或执行检索自检")
    p.add_argument("collection", help="集合名，如 tender_document")
    p.add_argument("--query", help="检索查询词；缺省时列出索引内容")
    p.add_argument(
        "--project-id",
        type=int,
        help="项目级检索：按项目归属文档过滤（须与 --query 同用）",
    )
    p.add_argument("--limit", type=int, default=5, help="返回条数")
    p.add_argument("--json", action="store_true", help="以 JSON 输出")
    p.set_defaults(handler=run)


def _list_chunks(result: dict[str, Any]) -> list[dict[str, Any]]:
    """把 Chroma `get` 结果转成片段列表（无距离字段）。"""
    ids = result.get("ids") or []
    documents = result.get("documents") or []
    metadatas = result.get("metadatas") or []
    chunks: list[dict[str, Any]] = []
    for i, cid in enumerate(ids):
        chunks.append(
            {
                "id": cid,
                "text": documents[i] if i < len(documents) else "",
                "metadata": metadatas[i] if i < len(metadatas) else {},
            }
        )
    return chunks


def _print(chunks: list[dict[str, Any]], as_json: bool) -> None:
    if as_json:
        print(json.dumps(chunks, ensure_ascii=False, indent=2))
        return
    if not chunks:
        print("（无结果）")
        return
    for chunk in chunks:
        preview = chunk["text"].replace("\n", " ")[:80]
        print(f"- {chunk['id']}  {preview}")


def resolve_project_scope(
    project_id: int,
) -> tuple[dict[str, Any] | None, list[str]]:
    """解析项目归属，返回 ``(项目 dict 或 None, 归属 doc_id 纯列表)``。

    项目不存在或数据库不可用时仓储返回 None，统一短路为 ``(None, [])``；
    项目存在但无归属时返回 ``(project, [])``。经 ``run_isolated`` 在独立
    事件循环驱动异步仓储，CLI 同步进程内可安全调用，vectorstore 不依赖 DB。
    """
    project = run_isolated(repository.get_project(project_id))
    if project is None:
        return None, []
    docs = run_isolated(repository.list_project_documents(project_id)) or []
    return project, [doc["doc_id"] for doc in docs]


def _run_project_scoped(args) -> int:
    if not args.query:
        print("错误：--project-id 仅能与 --query 搭配使用", file=sys.stderr)
        return 2
    project, doc_ids = resolve_project_scope(args.project_id)
    if project is None:
        print(
            f"错误：项目 {args.project_id} 不存在或数据库不可用",
            file=sys.stderr,
        )
        return 1
    if not doc_ids:
        print(
            f"错误：项目 {args.project_id}（{project['name']}）下无归属文档",
            file=sys.stderr,
        )
        return 1
    retriever = ChromaRetriever(args.collection, doc_ids=doc_ids)
    chunks = retriever.search(args.query, limit=args.limit)
    _print(chunks, args.json)
    if retriever.degraded:
        print("警告：检索降级（集合缺失或查询失败），结果可能为空", file=sys.stderr)
    return 0


def run(args) -> int:
    if args.project_id is not None:
        return _run_project_scoped(args)
    if args.query:
        chunks = ChromaRetriever(args.collection).search(args.query, limit=args.limit)
    else:
        collection = get_collection(args.collection)
        chunks = _list_chunks(
            collection.get(limit=args.limit, include=["documents", "metadatas"])
        )
    _print(chunks, args.json)
    return 0
