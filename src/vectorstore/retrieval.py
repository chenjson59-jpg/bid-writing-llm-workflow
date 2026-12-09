"""共享检索（docs/algorithms.md A17）。

多角色并行写作时共享一个检索器，内部持有唯一集合引用，查询用互斥锁
串行化，避免并发创建多个 PersistentClient 触发租户错误。
"""
from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any

from src.config import settings
from src.vectorstore.embedding import VolcengineEmbeddingFunction
from src.vectorstore.ingest import get_client


class ChromaRetriever:
    """一轮编写持有的检索器，查询按 ``doc_id`` 作用域过滤（可选）。

    过滤作用域两种形态互斥：

    - 单文档（既有）：``doc_id="x"``，where 为等值匹配；
    - 项目级（T-100）：``doc_ids=[...]``，where 为 Chroma ``$in`` 白名单；
      传空列表表示显式空作用域，检索直接短路为空结果，绝不退化为全库检索。
    """

    def __init__(
        self,
        collection_name: str,
        *,
        doc_id: str | None = None,
        doc_ids: Sequence[str] | None = None,
        client=None,
    ) -> None:
        if doc_id is not None and doc_ids is not None:
            raise ValueError("doc_id 与 doc_ids 互斥，不可同时指定过滤作用域")
        self._doc_id = doc_id
        # None=未启用项目级；[]=显式空作用域；构造期拷贝防外部 mutate
        self._doc_ids = list(doc_ids) if doc_ids is not None else None
        self._lock = threading.Lock()
        self.collection = None
        # T-017：检索降级必须显式标记（AGENTS 5.3），不能静默返回空列表
        self.degraded = False
        try:
            c = client or get_client()
            self.collection = c.get_collection(
                collection_name, embedding_function=VolcengineEmbeddingFunction()
            )
        except Exception:  # noqa: BLE001 - 集合不存在或嵌入不可用时检索降级为空列表
            self.collection = None
            self.degraded = True

    @property
    def scoped_doc_ids(self) -> list[str] | None:
        """项目级作用域 doc_id 副本（空列表即显式空作用域）；非项目级返回 None。"""
        if self._doc_ids is None:
            return None
        return list(self._doc_ids)

    def _build_where(self) -> dict[str, Any] | None:
        if self._doc_ids is not None:
            return {"doc_id": {"$in": list(self._doc_ids)}}
        if self._doc_id:
            return {"doc_id": self._doc_id}
        return None

    def search(self, query: str, limit: int | None = None) -> list[dict[str, Any]]:
        """按查询检索 Top-K 片段；失败返回空列表并标记降级（A17.7.3.4）。"""
        if self.collection is None:
            return []
        # T-100：显式空作用域不触碰集合，杜绝 where=None 全库退化
        if self._doc_ids is not None and not self._doc_ids:
            return []
        limit = limit or settings.bid_writer_top_k
        where = self._build_where()
        try:
            with self._lock:
                result = self.collection.query(
                    query_texts=[query], n_results=limit, where=where
                )
        except Exception:  # noqa: BLE001 - Embedding/查询失败按降级处理，不阻断写作
            self.degraded = True
            return []
        return _to_chunks(result)


def _to_chunks(result: dict[str, Any] | None) -> list[dict[str, Any]]:
    """把 Chroma `query` 结果转成结构化片段列表。"""
    if not result:
        return []
    ids = (result.get("ids") or [[]])[0]
    documents = (result.get("documents") or [[]])[0]
    metadatas = (result.get("metadatas") or [[]])[0]
    distances = (result.get("distances") or [[]])[0]

    chunks: list[dict[str, Any]] = []
    for i, cid in enumerate(ids):
        chunks.append(
            {
                "id": cid,
                "text": documents[i] if i < len(documents) else "",
                "metadata": metadatas[i] if i < len(metadatas) else {},
                "distance": distances[i] if i < len(distances) else None,
            }
        )
    return chunks
