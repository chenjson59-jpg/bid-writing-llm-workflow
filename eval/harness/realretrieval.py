"""T-058 真实检索模式：真实 Embedding + 运行级隔离临时 Chroma。

与 T-054 的真实 LLM 开关可组合。本模块不重写生产检索规则，而是复用
`chunk_document → ingest_document → ChromaRetriever` 全链路，仅做三件事：

- 解析 `--real-retrieval` / `EVAL_REAL_RETRIEVAL` 开关并做 embedding 密钥预检；
- 在运行目录下为每个样本构造独立 PersistentClient（绝不复用绑定生产 chroma_db/
  的进程级单例），把样本 Markdown 入库到临时集合；
- 用 GuardedRetriever 包装生产 ChromaRetriever，把其「静默降级为空列表」的生产
  语义转成评测所需的显式失败，并统计零命中查询。
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import chromadb

from eval.harness.loader import markdown_to_parsed_doc
from eval.harness.realmode import (
    MODE_REAL,
    RealCallerConfigError,
    parse_switch,
)
from src.config import settings
from src.parsing.models import ParsedDocument
from src.vectorstore.embedding import VolcengineEmbeddingFunction
from src.vectorstore.ingest import COLLECTION_DOCUMENT, ingest_document
from src.vectorstore.retrieval import ChromaRetriever

#: 真实检索环境变量开关；CLI --real-retrieval 优先
RETRIEVAL_ENV = "EVAL_REAL_RETRIEVAL"
RETRIEVAL_OFFLINE = "offline_fixture"
RETRIEVAL_REAL = "real_chroma"


class RealRetrievalError(RuntimeError):
    """真实检索构造或查询失败；生产检索可静默降级，评测必须显式失败。"""


def load_retrieval_doc(sample_root: Path) -> ParsedDocument:
    """从 golden 样本目录读 meta.json/tender.md 构造入库文档。

    真实检索只依赖招标 Markdown 与元信息，不要求抽取夹具
    （llm_fixtures.json / expected_extraction.json），避免与抽取模式耦合。
    """
    meta = json.loads((sample_root / "meta.json").read_text(encoding="utf-8"))
    markdown = (sample_root / "tender.md").read_text(encoding="utf-8")
    return markdown_to_parsed_doc(markdown, meta)


def resolve_retrieval_mode(
    *,
    real_flag: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    """解析检索模式：CLI 旗标优先；否则读环境变量；默认离线夹具。"""
    if real_flag:
        return RETRIEVAL_REAL
    env = os.environ if env is None else env
    switched = parse_switch(RETRIEVAL_ENV, env.get(RETRIEVAL_ENV, ""))
    return RETRIEVAL_REAL if switched == MODE_REAL else RETRIEVAL_OFFLINE


def ensure_embedding_configured() -> None:
    """真实检索预检：只校验 embedding 密钥，不构造客户端、不触网。"""
    if not settings.embedding_api_key:
        raise RealCallerConfigError(
            "缺少 EMBEDDING_API_KEY：真实检索模式只从 .env 或环境变量读取密钥，"
            "请先配置；离线冻结基线请勿使用 --real-retrieval。"
        )


class GuardedRetriever:
    """包装 ChromaRetriever：降级即抛错，并统计零命中查询数。

    签名 (query, top_k) -> list[dict]，与 bid_writer.graph 的 Retriever 协议兼容。
    """

    def __init__(self, inner: ChromaRetriever) -> None:
        if inner.degraded:
            raise RealRetrievalError(
                "真实检索构造失败：集合缺失或嵌入不可用（显式失败，不静默降级为空检索）"
            )
        self._inner = inner
        self.degraded = False
        self.zero_hit_queries = 0

    def __call__(self, query: str, top_k: int) -> list[dict[str, Any]]:
        chunks = self._inner.search(query, top_k)
        if self._inner.degraded:
            self.degraded = True
            raise RealRetrievalError(
                "真实检索查询失败：Embedding/Chroma 异常（显式失败，不静默降级为空检索）"
            )
        if not chunks:
            self.zero_hit_queries += 1
        return chunks


@dataclass
class RealRetrievalHandle:
    """一个样本一次真实运行的检索句柄。"""

    retriever: GuardedRetriever
    collection_name: str
    indexed_chunks: int
    chroma_dir: Path
    client: Any
    doc_id: str

    def fresh_retriever(self) -> GuardedRetriever:
        """每臂独立守卫：零命中/降级统计按臂隔离，共享同一隔离库与集合（不重复入库）。"""
        return GuardedRetriever(
            ChromaRetriever(self.collection_name, doc_id=self.doc_id, client=self.client)
        )


def _persistent_client(path: Path):
    """默认 client 工厂：指向运行目录的 PersistentClient（与生产 chroma_db/ 隔离）。"""
    return chromadb.PersistentClient(path=str(path))


def build_real_retrieval(
    parsed_doc: ParsedDocument,
    *,
    chroma_dir: Path,
    client_factory: Callable[[Path], Any] | None = None,
    embedding_factory: Callable[[], Any] | None = None,
) -> RealRetrievalHandle:
    """把样本 ParsedDocument 入库到隔离临时库并返回守卫检索句柄。

    client_factory/embedding_factory 仅测试注入（EphemeralClient + 假嵌入）；
    生产默认走 PersistentClient + VolcengineEmbeddingFunction。
    """
    chroma_dir = Path(chroma_dir)
    chroma_dir.mkdir(parents=True, exist_ok=True)
    client_factory = client_factory or _persistent_client
    embedding_factory = embedding_factory or VolcengineEmbeddingFunction

    client = client_factory(chroma_dir)
    collection = client.get_or_create_collection(
        name=COLLECTION_DOCUMENT,
        metadata={"hnsw:space": "cosine"},
        embedding_function=embedding_factory(),
    )
    # 复用生产幂等入库：分块、嵌入、content_sha256 口径与线上完全一致
    summary = ingest_document(parsed_doc, collection=collection)
    raw_retriever = ChromaRetriever(
        COLLECTION_DOCUMENT, doc_id=parsed_doc.doc_id, client=client
    )
    return RealRetrievalHandle(
        retriever=GuardedRetriever(raw_retriever),
        collection_name=COLLECTION_DOCUMENT,
        indexed_chunks=summary.total,
        chroma_dir=chroma_dir,
        client=client,
        doc_id=parsed_doc.doc_id,
    )
