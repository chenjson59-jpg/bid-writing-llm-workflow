"""T-058 eval 编写 runner 真实检索模式测试。

硬约束：全程零网络、零真实 Embedding。真实 Chroma 用 EphemeralClient（内存）+
确定性假 EmbeddingFunction 替代；生产 ChromaRetriever 路径通过 monkeypatch
其嵌入符号真实走通，不修改 src/ 生产代码。
"""
from __future__ import annotations

import hashlib
import json
import types
from pathlib import Path

import chromadb
import pytest
from chromadb.api.types import EmbeddingFunction, Embeddings

from eval.harness import realretrieval
from eval.harness.realretrieval import (
    RETRIEVAL_ENV,
    RETRIEVAL_OFFLINE,
    RETRIEVAL_REAL,
    GuardedRetriever,
    RealRetrievalError,
    build_real_retrieval,
    ensure_embedding_configured,
    resolve_retrieval_mode,
)
from eval.harness.writing_runner import WritingCaller
from eval.harness.writing_runner import main as writing_main
from eval.harness.writing_runner import run_real as writing_run_real
from src.parsing.models import ParsedDocument, Section

EMBED_DIM = 32


class FakeEmbedding(EmbeddingFunction):
    """确定性假嵌入：文本哈希 → 固定维度向量，零网络，同文本同向量。"""

    def __init__(self, *args, **kwargs) -> None:
        pass

    @staticmethod
    def name() -> str:
        return "fake-deterministic-embedding"

    def get_config(self) -> dict:
        return {"type": "fake-deterministic-embedding", "configuration": {}}

    @staticmethod
    def build_from_config(config: dict) -> FakeEmbedding:
        return FakeEmbedding()

    def __call__(self, input) -> Embeddings:
        vectors = []
        for text in input:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            raw = list(digest) * (EMBED_DIM // len(digest) + 1)
            vectors.append([(b - 128) / 128.0 for b in raw[:EMBED_DIM]])
        return vectors


def _section(index: int, title: str, text: str) -> Section:
    return Section(
        index=index,
        level=1,
        number=f"第{['一', '二', '三'][index]}章",
        title=title,
        path=[],
        page_start=1,
        page_end=1,
        text=text,
    )


def _parsed_doc(doc_id: str, *, project: str = "测试采购项目") -> ParsedDocument:
    return ParsedDocument(
        doc_id=doc_id,
        doc_type="tender_file",
        parser="local",
        source_name=f"{doc_id}.pdf",
        source_path="",
        source_sha256=hashlib.sha256(doc_id.encode()).hexdigest(),
        source_bytes=100,
        pages=2,
        toc=[],
        sections=[
            _section(0, "第一章 投标邀请", f"<!-- page: 1 -->\n{project}投标邀请，采购编号 TEST-2026-001。"),
            _section(1, "第二章 评标办法", "<!-- page: 2 -->\n价格因素 30 分，技术因素 20 分，施工方案需完整响应。"),
        ],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="",
    )


# ---------------------------------------------------------------------------
# 1. 模式解析
# ---------------------------------------------------------------------------

def test_resolve_retrieval_mode_defaults_offline():
    assert resolve_retrieval_mode(real_flag=False, env={}) == RETRIEVAL_OFFLINE


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "Yes", "on"])
def test_resolve_retrieval_mode_env_truthy(value):
    assert (
        resolve_retrieval_mode(real_flag=False, env={RETRIEVAL_ENV: value})
        == RETRIEVAL_REAL
    )


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_resolve_retrieval_mode_env_falsy(value):
    assert (
        resolve_retrieval_mode(real_flag=False, env={RETRIEVAL_ENV: value})
        == RETRIEVAL_OFFLINE
    )


def test_resolve_retrieval_mode_rejects_unknown_value():
    with pytest.raises(ValueError, match=RETRIEVAL_ENV):
        resolve_retrieval_mode(real_flag=False, env={RETRIEVAL_ENV: "maybe"})


def test_resolve_retrieval_mode_cli_overrides_env():
    assert (
        resolve_retrieval_mode(real_flag=True, env={RETRIEVAL_ENV: "0"})
        == RETRIEVAL_REAL
    )


# ---------------------------------------------------------------------------
# 2. 预检
# ---------------------------------------------------------------------------

def test_ensure_embedding_configured_missing_key(monkeypatch):
    monkeypatch.setattr(
        realretrieval, "settings", types.SimpleNamespace(embedding_api_key="")
    )
    with pytest.raises(realretrieval.RealCallerConfigError, match="EMBEDDING_API_KEY"):
        ensure_embedding_configured()


def test_ensure_embedding_configured_passes_with_key(monkeypatch):
    monkeypatch.setattr(
        realretrieval, "settings", types.SimpleNamespace(embedding_api_key="sk-emb")
    )
    ensure_embedding_configured()


# ---------------------------------------------------------------------------
# 3. 隔离临时 Chroma：入库 → 检索 → doc_id 过滤
# ---------------------------------------------------------------------------

@pytest.fixture
def ephemeral_builder(monkeypatch):
    """生产 ChromaRetriever 内部硬构造嵌入函数，测试替换为假嵌入，保持零网络。"""
    import src.vectorstore.retrieval as retrieval_mod

    monkeypatch.setattr(retrieval_mod, "VolcengineEmbeddingFunction", FakeEmbedding)

    def _build(parsed_doc, *, chroma_dir):
        return build_real_retrieval(
            parsed_doc,
            chroma_dir=chroma_dir,
            client_factory=lambda path: chromadb.EphemeralClient(),
            embedding_factory=FakeEmbedding,
        )

    return _build


def test_build_real_retrieval_ingests_and_filters_doc_id(tmp_path, ephemeral_builder):
    handle = ephemeral_builder(_parsed_doc("docreal0000001"), chroma_dir=tmp_path / "chroma-a")
    assert handle.indexed_chunks >= 1
    assert handle.chroma_dir == tmp_path / "chroma-a"
    assert handle.collection_name == "tender_document"

    chunks = handle.retriever("施工方案技术响应", top_k=6)
    assert chunks, "真实入库后向量检索应至少返回本样本片段"
    assert all(c["metadata"]["doc_id"] == "docreal0000001" for c in chunks)
    assert handle.retriever.zero_hit_queries == 0
    assert handle.retriever.degraded is False


def test_build_real_retrieval_isolates_doc_ids(tmp_path, ephemeral_builder):
    # 共享同一个内存 client 与库目录，入库两份文档，验证 where 过滤不串档
    shared_client = chromadb.EphemeralClient()
    common_kwargs = {
        "client_factory": lambda path: shared_client,
        "embedding_factory": FakeEmbedding,
    }
    handle_a = build_real_retrieval(
        _parsed_doc("docisolate000001"),
        chroma_dir=tmp_path / "chroma-shared",
        **common_kwargs,
    )
    handle_b = build_real_retrieval(
        _parsed_doc("docisolate000002", project="另一采购项目"),
        chroma_dir=tmp_path / "chroma-shared",
        **common_kwargs,
    )
    assert handle_b.indexed_chunks > handle_a.indexed_chunks
    chunks_b = handle_b.retriever("评标办法", top_k=10)
    assert chunks_b
    assert all(c["metadata"]["doc_id"] == "docisolate000002" for c in chunks_b)
    chunks_a = handle_a.retriever("投标邀请", top_k=10)
    assert chunks_a
    assert all(c["metadata"]["doc_id"] == "docisolate000001" for c in chunks_a)


# ---------------------------------------------------------------------------
# 4. 守卫：构造/查询失败显式化，零命中计数
# ---------------------------------------------------------------------------

class _DegradedRetriever:
    def __init__(self, *, degraded: bool, raise_on_search: bool = False) -> None:
        self.degraded = degraded
        self._raise = raise_on_search

    def search(self, query, limit=None):
        # 与生产 ChromaRetriever 一致：异常不外抛，置 degraded 后返回空列表
        if self._raise:
            self.degraded = True
            return []
        return []


def test_guarded_retriever_raises_when_constructed_degraded():
    with pytest.raises(RealRetrievalError, match="构造"):
        GuardedRetriever(_DegradedRetriever(degraded=True))


def test_guarded_retriever_raises_on_query_failure():
    guard = GuardedRetriever(_DegradedRetriever(degraded=False, raise_on_search=True))
    with pytest.raises(RealRetrievalError, match="查询"):
        guard("任意查询", 6)
    assert guard.degraded is True


def test_guarded_retriever_counts_zero_hits():
    guard = GuardedRetriever(_DegradedRetriever(degraded=False))
    assert guard("查不到的内容", 6) == []
    assert guard.zero_hit_queries == 1
    assert guard.degraded is False


# ---------------------------------------------------------------------------
# 5. writing run_real 真实检索编排
# ---------------------------------------------------------------------------

def _write_writing_dataset(root: Path) -> Path:
    sample_dir = root / "mini" / "writing"
    sample_dir.mkdir(parents=True)
    parent = sample_dir.parent
    (parent / "meta.json").write_text(
        json.dumps(
            {"doc_id": "writereal000001", "doc_type": "tender_file", "parser": "local"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (parent / "tender.md").write_text(
        "# 第一章 投标邀请\n\n测试采购项目投标邀请正文，采购编号 TEST-2026-001，"
        "项目背景与投标人资格要求说明。\n\n# 第二章 评标办法\n\n"
        "价格因素 30 分，技术因素 20 分，施工方案需完整响应进度、质量与安全措施。\n",
        encoding="utf-8",
    )
    (parent / "expected_extraction.json").write_text(
        json.dumps(
            {
                "doc_id": "writereal000001",
                "doc_type": "tender_file",
                "project_name": "测试采购项目",
                "evaluation_factors": [
                    {"name": "施工方案", "category": "技术", "score": 40},
                    {"name": "投标报价", "category": "报价", "score": 20},
                ],
                "bid_format_items": [{"title": "投标书"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    fixtures = {
        "planner": [
            {
                "content": json.dumps(
                    {
                        "sections": [
                            {
                                "title": "施工方案",
                                "strategy": "generate",
                                "target_words": 1200,
                                "scoring_factors": ["施工方案"],
                                "requirements": "完整响应",
                                "retrieval_query": "施工方案",
                            },
                            {
                                "title": "投标报价",
                                "strategy": "placeholder",
                                "target_words": 0,
                                "scoring_factors": ["投标报价"],
                                "requirements": "",
                                "retrieval_query": "投标报价",
                            },
                            {
                                "title": "投标书",
                                "strategy": "placeholder",
                                "target_words": 0,
                                "scoring_factors": [],
                                "requirements": "",
                                "retrieval_query": "投标书",
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                "finish_reason": "stop",
                "json_mode_used": True,
                "usage": {"prompt_tokens": 200, "completion_tokens": 100, "total_tokens": 300},
                "model": "fake-model",
            }
        ],
        "writer:施工方案": [
            {
                "content": "依据检索原文展开施工方案。",
                "finish_reason": "stop",
                "json_mode_used": False,
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                "model": "fake-model",
            }
        ],
        "reviewer:施工方案": [
            {
                "content": json.dumps(
                    {"score": 80, "covered_points": [], "issues": [],
                     "suggestions": [], "placeholder_count": 0},
                    ensure_ascii=False,
                ),
                "finish_reason": "stop",
                "json_mode_used": True,
                "usage": {"prompt_tokens": 80, "completion_tokens": 40, "total_tokens": 120},
                "model": "fake-model",
            }
        ],
        "reviser:施工方案": [
            {
                "content": "依据检索原文修订施工方案。",
                "finish_reason": "stop",
                "json_mode_used": False,
                "usage": {"prompt_tokens": 180, "completion_tokens": 220, "total_tokens": 400},
                "model": "fake-model",
            }
        ],
    }
    (sample_dir / "fixtures.json").write_text(
        json.dumps(fixtures, ensure_ascii=False), encoding="utf-8"
    )
    (sample_dir / "retrieval.json").write_text(
        json.dumps({"施工方案": []}, ensure_ascii=False), encoding="utf-8"
    )
    (sample_dir / "profile.json").write_text(
        json.dumps({"company_name": "测试公司"}, ensure_ascii=False), encoding="utf-8"
    )
    (sample_dir / "config.json").write_text(
        json.dumps({"retrieval_degraded": False}, ensure_ascii=False), encoding="utf-8"
    )
    (sample_dir / "expected_writing_metrics.json").write_text(
        json.dumps(
            {"expected_placeholders": {"present": [], "absent": []}, "arms": {}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return sample_dir


def test_run_real_real_retrieval_smoke_and_report(tmp_path, monkeypatch, ephemeral_builder):
    datasets = tmp_path / "datasets"
    sample_dir = _write_writing_dataset(datasets)
    expected_path = sample_dir / "expected_writing_metrics.json"
    before = hashlib.sha256(expected_path.read_bytes()).hexdigest()
    run_dir = tmp_path / "runs"

    report = writing_run_real(
        datasets,
        run_dir=run_dir,
        llm_real=False,
        real_retrieval=True,
        retrieval_builder=ephemeral_builder,
    )

    assert report["mode"] == "real"
    assert report["retrieval_mode"] == RETRIEVAL_REAL
    sample_report = report["samples"][0]
    assert sample_report["smoke_passed"] is True
    assert sample_report["error"] is None
    for arm in ("A_single_pass", "B_review_revise"):
        arm_report = sample_report["arms"][arm]
        retrieval = arm_report["retrieval"]
        assert retrieval["mode"] == RETRIEVAL_REAL
        assert retrieval["indexed_chunks"] >= 1
        assert retrieval["degraded"] is False
        assert Path(retrieval["chroma_dir"]).is_dir()
        assert (run_dir / "mini" / f"{arm}.metrics.json").is_file()
        # 真实检索模式不得再出现夹具模式字段
        assert "retrieval_misses" not in arm_report
    # 临时 Chroma 落在运行目录内
    assert (run_dir / "mini" / "chroma").is_dir()
    assert hashlib.sha256(expected_path.read_bytes()).hexdigest() == before


def test_run_real_real_retrieval_doc_id_mismatch_fails(
    tmp_path, monkeypatch, ephemeral_builder
):
    datasets = tmp_path / "datasets"
    _write_writing_dataset(datasets)
    # 篡改 writing 样本的 doc_id，与 meta.json 不一致
    extraction = datasets / "mini" / "expected_extraction.json"
    data = json.loads(extraction.read_text(encoding="utf-8"))
    data["doc_id"] = "mismatched0000001"
    extraction.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    report = writing_run_real(
        datasets,
        run_dir=tmp_path / "runs",
        llm_real=False,
        real_retrieval=True,
        retrieval_builder=ephemeral_builder,
    )
    sample_report = report["samples"][0]
    assert sample_report["smoke_passed"] is False
    assert sample_report["error"]["type"] == "RealRetrievalError"


def test_run_real_fixture_mode_keeps_t054_fields(tmp_path):
    """回归守护：不开真实检索时，T-054 报告字段与行为不变。"""
    datasets = tmp_path / "datasets"
    _write_writing_dataset(datasets)
    report = writing_run_real(
        datasets,
        run_dir=tmp_path / "runs",
        llm_real=False,
        real_retrieval=False,
        caller_factory=lambda sample: WritingCaller(sample.fixtures),
    )
    arm_report = report["samples"][0]["arms"]["A_single_pass"]
    assert "retrieval_misses" in arm_report
    assert "retrieval" not in arm_report
    assert report["retrieval_mode"] == RETRIEVAL_OFFLINE


# ---------------------------------------------------------------------------
# 6. main 入口与 CI 守护
# ---------------------------------------------------------------------------

def test_main_real_retrieval_missing_key_exits_2(monkeypatch):
    monkeypatch.setattr(
        realretrieval, "settings", types.SimpleNamespace(embedding_api_key="")
    )
    monkeypatch.delenv(RETRIEVAL_ENV, raising=False)
    monkeypatch.delenv("EVAL_REAL_CALLER", raising=False)
    assert writing_main(["--real-retrieval"]) == 2


def test_main_invalid_retrieval_env_exits_2(monkeypatch):
    monkeypatch.setenv(RETRIEVAL_ENV, "maybe")
    assert writing_main([]) == 2


def test_ci_workflow_never_enables_real_retrieval():
    from src.config import REPO_ROOT

    content = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "--real-retrieval" not in content
    assert RETRIEVAL_ENV not in content

# ---------------------------------------------------------------------------
# 7. 每臂检索统计隔离（D-8：zero_hit_queries 按臂统计，不跨臂累计）
# ---------------------------------------------------------------------------

def test_handle_fresh_retriever_is_independent(tmp_path, ephemeral_builder):
    handle = ephemeral_builder(
        _parsed_doc("docfresh0000001"), chroma_dir=tmp_path / "chroma-fresh"
    )
    second = handle.fresh_retriever()
    assert isinstance(second, GuardedRetriever)
    assert second is not handle.retriever
    assert second.zero_hit_queries == 0
    assert second.degraded is False
    # 新守卫共享同一隔离库，检索仍只命中本样本片段
    chunks = second("施工方案技术响应", top_k=6)
    assert chunks
    assert all(c["metadata"]["doc_id"] == "docfresh0000001" for c in chunks)


class _StubHandle:
    """run_real 桩：fresh_retriever 每臂返回独立守卫，底层恒空（每次查询记一次零命中）。"""

    def __init__(self, chroma_dir: Path) -> None:
        self.collection_name = "tender_document"
        self.indexed_chunks = 2
        self.chroma_dir = chroma_dir
        self.retriever = GuardedRetriever(_DegradedRetriever(degraded=False))

    def fresh_retriever(self) -> GuardedRetriever:
        return GuardedRetriever(_DegradedRetriever(degraded=False))


def test_run_real_per_arm_zero_hit_counts_are_independent(tmp_path):
    datasets = tmp_path / "datasets"
    _write_writing_dataset(datasets)
    report = writing_run_real(
        datasets,
        run_dir=tmp_path / "runs",
        llm_real=False,
        real_retrieval=True,
        retrieval_builder=lambda parsed_doc, chroma_dir: _StubHandle(chroma_dir),
    )
    sample_report = report["samples"][0]
    assert sample_report["smoke_passed"] is True
    arm_a = sample_report["arms"]["A_single_pass"]["retrieval"]
    arm_b = sample_report["arms"]["B_review_revise"]["retrieval"]
    assert arm_a["zero_hit_queries"] > 0
    # 每臂独立：两臂查询口径一致则计数相等；共用守卫时 B 会累计成约 2 倍
    assert arm_b["zero_hit_queries"] == arm_a["zero_hit_queries"]
    assert arm_b["indexed_chunks"] == 2
