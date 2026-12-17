"""T-054 eval runner 真实 caller 模式测试。

硬约束：全程零网络、零真实 LLM/Embedding。真实构造点（build_real_caller /
DeepSeekModelCaller / REAL_EVAL_BASE）一律 monkeypatch，验证模式开关、配置校验、
非门禁冒烟、报告产物与 golden 只读守护。
"""
from __future__ import annotations

import hashlib
import json
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

from eval.harness import realmode
from eval.harness import runner as runner_mod
from eval.harness import writing_runner as writing_runner_mod
from eval.harness.loader import GoldenCaller, load_sample
from eval.harness.realmode import (
    MODE_OFFLINE,
    MODE_REAL,
    REAL_CALLER_ENV,
    RealCallerConfigError,
    build_real_caller,
    new_real_run_dir,
    resolve_mode,
)
from eval.harness.runner import main as extraction_main
from eval.harness.runner import run_real as extraction_run_real
from eval.harness.runner import run_sample
from eval.harness.writing_metrics import ARM_A, ARMS
from eval.harness.writing_runner import (
    LenientScriptedRetriever,
    WritingCaller,
    WritingSample,
    execute_arm,
    load_writing_sample,
)
from eval.harness.writing_runner import (
    main as writing_main,
)
from eval.harness.writing_runner import (
    run_real as writing_run_real,
)
from src.bid_writer.assembly import assemble_markdown
from src.bid_writer.schema import BidderProfile
from src.config import REPO_ROOT
from src.extraction.schema import TenderDocument

# ---------------------------------------------------------------------------
# 迷你样本构造（自包含，不依赖其他测试模块与 eval/ 数据集）
# ---------------------------------------------------------------------------

EXTRACTION_MARKDOWN = """# 第一章 投标邀请

项目名称：测试采购项目。
采购编号：TEST-2026-001。

# 第二章 评标办法

价格因素为 30 分，技术因素为 20 分。
"""

EXTRACTION_META = {
    "doc_id": "evaltest00000001",
    "doc_type": "tender_file",
    "parser": "local",
    "source_name": "golden_test.pdf",
    "scenario": "T-054 内联迷你样本",
}


def _llm_fixture(content: dict) -> dict:
    return {
        "content": json.dumps(content, ensure_ascii=False),
        "finish_reason": "stop",
        "json_mode_used": True,
    }


def _write_extraction_dataset(root: Path) -> Path:
    sample_dir = root / "mini"
    sample_dir.mkdir(parents=True)
    (sample_dir / "meta.json").write_text(
        json.dumps(EXTRACTION_META, ensure_ascii=False), encoding="utf-8"
    )
    (sample_dir / "tender.md").write_text(EXTRACTION_MARKDOWN, encoding="utf-8")
    fixtures = {
        "第一章 投标邀请": [
            _llm_fixture({"basic": {}}),
            _llm_fixture(
                {"basic": {"project_name": "测试采购项目", "tender_no": "TEST-2026-001"}}
            ),
        ],
        "第二章 评标办法": [
            _llm_fixture(
                {
                    "evaluation": {
                        "factors": [
                            {"category": "报价", "name": "价格因素", "score": "30分",
                             "source_quote": "价格因素为 30 分"},
                            {"category": "技术", "name": "技术因素", "score": 20,
                             "source_quote": "技术因素为 20 分"},
                        ]
                    }
                }
            )
        ],
    }
    (sample_dir / "llm_fixtures.json").write_text(
        json.dumps(fixtures, ensure_ascii=False), encoding="utf-8"
    )
    expected = {
        "doc_id": "evaltest00000001",
        "doc_type": "tender_file",
        "project_name": "测试采购项目",
        "tender_no": "TEST-2026-001",
        "budget_amount": "",
        "bid_deadline": "",
        "bid_open_place": "",
        "evaluation_factors": [
            {"category": "报价", "name": "价格因素", "score": 30.0,
             "source_quote": "价格因素为 30 分"},
            {"category": "技术", "name": "技术因素", "score": 20.0,
             "source_quote": "技术因素为 20 分"},
        ],
        "preliminary_review": [],
        "score_table": [],
        "qualifications": [],
        "bid_format_items": [],
        "contract_highlights": [],
        "technical_requirements": [],
        "service_requirements": [],
        "extraction_meta": {
            "prompt_version": "v13",
            "parser": "local",
            "calls": 3,
            "json_mode_used": True,
            "ungrounded_fields": [],
            "warnings": [],
        },
    }
    (sample_dir / "expected_extraction.json").write_text(
        json.dumps(expected, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return sample_dir


def _text_response(content: str, *, prompt: int = 100, completion: int = 50) -> dict:
    return {
        "content": content,
        "finish_reason": "stop",
        "json_mode_used": False,
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
        "model": "fake-model",
    }


def _json_response(payload: dict, *, prompt: int = 80, completion: int = 40) -> dict:
    return {
        "content": json.dumps(payload, ensure_ascii=False),
        "finish_reason": "stop",
        "json_mode_used": True,
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
        "model": "fake-model",
    }


def _planner_fixture() -> dict:
    return _json_response(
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
        prompt=200,
        completion=100,
    )


def _writing_fixtures() -> dict:
    content = "依据原文[1]展开施工方案。"
    return {
        "planner": [_planner_fixture()],
        "writer:施工方案": [_text_response(content)],
        "reviewer:施工方案": [
            _json_response(
                {
                    "score": 80,
                    "covered_points": [],
                    "issues": [],
                    "suggestions": [],
                    "placeholder_count": 0,
                }
            )
        ],
        "reviser:施工方案": [_text_response(content, prompt=180, completion=220)],
    }


def _writing_retrieval() -> dict:
    doc_id = "t1doc000000001"
    return {
        "施工方案": [
            {
                "id": f"{doc_id}:0000",
                "text": "施工方案原文片段",
                "metadata": {"doc_id": doc_id},
            }
        ]
    }


def _write_writing_dataset(root: Path) -> Path:
    sample_dir = root / "mini" / "writing"
    sample_dir.mkdir(parents=True)
    parent = sample_dir.parent
    (parent / "expected_extraction.json").write_text(
        json.dumps(
            {
                "doc_id": "t1doc000000001",
                "doc_type": "tender_file",
                "project_name": "测试采购项目",
                "tender_no": "TEST-2026-001",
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
    (sample_dir / "fixtures.json").write_text(
        json.dumps(_writing_fixtures(), ensure_ascii=False), encoding="utf-8"
    )
    (sample_dir / "retrieval.json").write_text(
        json.dumps(_writing_retrieval(), ensure_ascii=False), encoding="utf-8"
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


def _make_writing_sample() -> WritingSample:
    return WritingSample(
        name="inline_sample",
        tender=TenderDocument(
            doc_id="t1doc000000001",
            doc_type="tender_file",
            project_name="测试采购项目",
            tender_no="TEST-2026-001",
            evaluation_factors=[
                {"name": "施工方案", "category": "技术", "score": 40},
            ],
            bid_format_items=[],
        ),
        profile=BidderProfile(company_name="测试公司"),
        fixtures=_writing_fixtures(),
        retrieval=_writing_retrieval(),
        config={},
        expected={"expected_placeholders": {"present": [], "absent": []}},
    )


# ---------------------------------------------------------------------------
# 1. 模式解析
# ---------------------------------------------------------------------------

def test_resolve_mode_defaults_offline():
    assert resolve_mode(real_flag=False, env={}) == MODE_OFFLINE


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "Yes", "on"])
def test_resolve_mode_env_truthy(value):
    assert resolve_mode(real_flag=False, env={REAL_CALLER_ENV: value}) == MODE_REAL


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_resolve_mode_env_falsy(value):
    assert resolve_mode(real_flag=False, env={REAL_CALLER_ENV: value}) == MODE_OFFLINE


def test_resolve_mode_rejects_unknown_env_value():
    with pytest.raises(ValueError, match=REAL_CALLER_ENV):
        resolve_mode(real_flag=False, env={REAL_CALLER_ENV: "maybe"})


def test_resolve_mode_cli_flag_overrides_env():
    assert (
        resolve_mode(real_flag=True, env={REAL_CALLER_ENV: "0"}) == MODE_REAL
    )
    assert resolve_mode(real_flag=True, env={}) == MODE_REAL


# ---------------------------------------------------------------------------
# 2. 真实 caller 构造
# ---------------------------------------------------------------------------

def test_build_real_caller_raises_without_api_key(monkeypatch):
    monkeypatch.setattr(
        realmode, "settings", types.SimpleNamespace(deepseek_api_key="")
    )
    with pytest.raises(RealCallerConfigError, match="DEEPSEEK_API_KEY"):
        build_real_caller()


def test_build_real_caller_constructs_production_caller(monkeypatch):
    monkeypatch.setattr(
        realmode, "settings", types.SimpleNamespace(deepseek_api_key="sk-test")
    )
    constructed: list[object] = []

    class _FakeProductionCaller:
        def __init__(self) -> None:
            constructed.append(self)

    monkeypatch.setattr(realmode, "DeepSeekModelCaller", _FakeProductionCaller)
    caller = build_real_caller()
    assert isinstance(caller, _FakeProductionCaller)
    assert constructed == [caller]


# ---------------------------------------------------------------------------
# 3. 真实运行目录
# ---------------------------------------------------------------------------

def test_new_real_run_dir_utc_timestamp_and_collision_suffix(tmp_path):
    now = datetime(2026, 12, 3, 10, 11, 12, tzinfo=UTC)
    # base 为直接父目录；默认 REAL_EVAL_BASE 已锚定 tmp_output/eval-real
    first = new_real_run_dir("extraction", now=now, base=tmp_path)
    assert first == tmp_path / "extraction-20261203T101112Z"
    # 与 T-051 next_bid_output_dir 同约定：路径存在才探测后缀，mkdir 由 runner 负责
    first.mkdir(parents=True)
    second = new_real_run_dir("extraction", now=now, base=tmp_path)
    assert second == tmp_path / "extraction-20261203T101112Z-2"
    second.mkdir(parents=True)
    third = new_real_run_dir("extraction", now=now, base=tmp_path)
    assert third.name == "extraction-20261203T101112Z-3"


def test_new_real_run_dir_default_base_uses_tmp_output(monkeypatch, tmp_path):
    monkeypatch.setattr(realmode, "REAL_EVAL_BASE", tmp_path)
    path = new_real_run_dir(
        "writing", now=datetime(2026, 12, 3, 10, 11, 12, tzinfo=UTC)
    )
    assert path == tmp_path / "writing-20261203T101112Z"


# ---------------------------------------------------------------------------
# 4. 抽取 runner 真实模式（caller 经 seam 注入脚本 caller，零网络）
# ---------------------------------------------------------------------------

def test_extraction_run_real_smoke_and_golden_readonly(tmp_path, monkeypatch):
    datasets = tmp_path / "datasets"
    sample_dir = _write_extraction_dataset(datasets)
    expected_path = sample_dir / "expected_extraction.json"
    before = hashlib.sha256(expected_path.read_bytes()).hexdigest()
    run_dir = tmp_path / "runs"

    report = extraction_run_real(
        datasets,
        run_dir=run_dir,
        caller_factory=lambda sample: GoldenCaller(sample.fixtures),
    )

    assert report["mode"] == MODE_REAL
    assert report["kind"] == "extraction_real_eval"
    sample_report = report["samples"][0]
    assert sample_report["name"] == "mini"
    assert sample_report["smoke_passed"] is True
    assert sample_report["error"] is None
    assert sample_report["metrics"]
    assert (run_dir / "extraction_real_report.json").is_file()
    assert (run_dir / "mini" / "extraction.actual.json").is_file()
    # golden 期望文件全程只读
    assert hashlib.sha256(expected_path.read_bytes()).hexdigest() == before
    # 信息性 diff 不参与门禁：本脚本数据与期望一致，差异应为 0
    assert sample_report["diff_count"] == 0


def test_run_sample_captures_model_before_projection(tmp_path, monkeypatch):
    # extraction_meta.model 恒取 settings.deepseek_model；投影会剔除该易变键，
    # EvalResult.model 必须在投影前捕获，真实模式报告才能记录模型名
    from src.config import settings as app_settings

    monkeypatch.setattr(app_settings, "deepseek_model", "model-capture-test")
    sample_dir = _write_extraction_dataset(tmp_path / "datasets")
    result = run_sample(load_sample(sample_dir), tmp_path / "work")
    assert result.model == "model-capture-test"
    assert "model" not in result.actual["extraction_meta"]


def test_extraction_run_real_records_smoke_failure(tmp_path, monkeypatch):
    datasets = tmp_path / "datasets"
    _write_extraction_dataset(datasets)

    def _boom_factory(sample) -> GoldenCaller:
        raise RuntimeError("simulated 401")

    report = extraction_run_real(
        datasets, run_dir=tmp_path / "runs", caller_factory=_boom_factory
    )
    sample_report = report["samples"][0]
    assert sample_report["smoke_passed"] is False
    assert sample_report["error"]["type"] == "RuntimeError"
    assert "simulated 401" in sample_report["error"]["message"]


# ---------------------------------------------------------------------------
# 5. main 入口：退出码与 --out
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("main_fn", [extraction_main, writing_main])
def test_main_real_missing_key_exits_2(monkeypatch, main_fn):
    monkeypatch.setattr(
        realmode, "settings", types.SimpleNamespace(deepseek_api_key="")
    )
    monkeypatch.delenv(REAL_CALLER_ENV, raising=False)
    assert main_fn(["--real"]) == 2


@pytest.mark.parametrize("bad_value", ["maybe", "enabled"])
def test_main_rejects_invalid_env_exit_2(monkeypatch, bad_value):
    monkeypatch.setenv(REAL_CALLER_ENV, bad_value)
    assert extraction_main([]) == 2


def test_extraction_main_real_writes_report_to_out(tmp_path, monkeypatch):
    monkeypatch.setattr(realmode, "REAL_EVAL_BASE", tmp_path / "eval-real")
    monkeypatch.setattr(
        realmode, "settings", types.SimpleNamespace(deepseek_api_key="sk-test")
    )
    out_path = tmp_path / "report.json"
    monkeypatch.setattr(
        runner_mod,
        "_default_real_caller",
        lambda sample: GoldenCaller(sample.fixtures),
    )
    rc = extraction_main(["--real", "--out", str(out_path)])
    assert rc == 0
    assert out_path.is_file()
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["mode"] == MODE_REAL
    assert len(report["samples"]) == 4
    assert all(s["smoke_passed"] for s in report["samples"])


# ---------------------------------------------------------------------------
# 6. 编写 runner 真实模式
# ---------------------------------------------------------------------------

def test_writing_run_real_smoke_and_golden_readonly(tmp_path):
    datasets = tmp_path / "datasets"
    sample_dir = _write_writing_dataset(datasets)
    expected_path = sample_dir / "expected_writing_metrics.json"
    before = hashlib.sha256(expected_path.read_bytes()).hexdigest()
    run_dir = tmp_path / "runs"

    report = writing_run_real(
        datasets,
        run_dir=run_dir,
        caller_factory=lambda sample: WritingCaller(sample.fixtures),
    )

    assert report["mode"] == MODE_REAL
    assert report["kind"] == "writing_real_eval"
    assert len(report["samples"]) == 1
    sample_report = report["samples"][0]
    assert sample_report["smoke_passed"] is True
    assert set(sample_report["arms"]) == set(ARMS)
    for arm in ARMS:
        arm_report = sample_report["arms"][arm]
        assert arm_report["metrics"]["llm_usage"]["calls"] > 0
        assert (run_dir / "mini" / f"{arm}.metrics.json").is_file()
    assert "ab_delta" in sample_report
    assert (run_dir / "writing_real_report.json").is_file()
    assert hashlib.sha256(expected_path.read_bytes()).hexdigest() == before


def test_writing_main_real_writes_report_to_out(tmp_path, monkeypatch):
    monkeypatch.setattr(realmode, "REAL_EVAL_BASE", tmp_path / "eval-real")
    monkeypatch.setattr(
        realmode, "settings", types.SimpleNamespace(deepseek_api_key="sk-test")
    )
    out_path = tmp_path / "writing-report.json"
    # 默认 writing golden 数据集（3 样本），默认工厂替换为按样本注入的脚本 caller
    monkeypatch.setattr(
        writing_runner_mod,
        "_default_real_caller",
        lambda sample: WritingCaller(sample.fixtures),
    )
    rc = writing_main(["--real", "--out", str(out_path)])
    assert rc == 0
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["mode"] == MODE_REAL
    assert len(report["samples"]) == 3
    assert all(sample["smoke_passed"] for sample in report["samples"])


# ---------------------------------------------------------------------------
# 7. 宽松检索与 planner 守门开关
# ---------------------------------------------------------------------------

def test_lenient_retriever_returns_empty_on_miss_and_records():
    retriever = LenientScriptedRetriever(_writing_retrieval())
    hit = retriever("施工方案", top_k=6)
    assert len(hit) == 1 and hit[0]["metadata"]["doc_id"] == "t1doc000000001"
    assert retriever("不存在的章节", top_k=6) == []
    assert retriever.misses == ["不存在的章节"]


class _BareCaller:
    """只有 generate、没有 consumption 属性的 caller（模拟真实 DeepSeek caller）。"""

    def __init__(self, inner: WritingCaller) -> None:
        self._inner = inner

    def generate(self, messages, json_mode):
        return self._inner.generate(messages, json_mode)


def test_execute_arm_planner_guard_toggle():
    sample = _make_writing_sample()
    # 守门关闭：无 consumption 属性的真实形态 caller 可正常跑完
    execute_arm(
        sample,
        ARM_A,
        caller_factory=lambda fixtures: _BareCaller(WritingCaller(fixtures)),
        enforce_planner_guard=False,
    )
    # 守门开启（离线默认）：访问 consumption 失败，显式报错而非静默放行
    with pytest.raises(AttributeError):
        execute_arm(
            sample,
            ARM_A,
            caller_factory=lambda fixtures: _BareCaller(WritingCaller(fixtures)),
            enforce_planner_guard=True,
        )


# ---------------------------------------------------------------------------
# 8. CI 守护：工作流不得启用真实模式
# ---------------------------------------------------------------------------

def test_ci_workflow_never_enables_real_mode():
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    content = ci_path.read_text(encoding="utf-8")
    assert "--real" not in content
    assert REAL_CALLER_ENV not in content

# ---------------------------------------------------------------------------
# 9. T-089 正文导出（emit_text，默认关闭；全程脚本 caller，零网络）
# ---------------------------------------------------------------------------

def test_writing_run_real_emits_text_artifacts(tmp_path):
    datasets = tmp_path / "datasets"
    sample_dir = _write_writing_dataset(datasets)
    run_dir = tmp_path / "runs"
    clock = datetime(2026, 1, 5, tzinfo=UTC)

    report = writing_run_real(
        datasets,
        run_dir=run_dir,
        caller_factory=lambda sample: WritingCaller(sample.fixtures),
        emit_text=True,
        clock=clock,
    )
    sample = load_writing_sample(sample_dir)
    sample_report = report["samples"][0]
    assert sample_report["smoke_passed"] is True

    for arm in ARMS:
        arm_dir = run_dir / "mini" / arm
        document = arm_dir / "document.md"
        assert document.is_file()

        # 与生产组装函数在同一固定时钟下的输出逐字节相等
        projected, _report_obj, drafts = execute_arm(
            sample,
            arm,
            caller_factory=lambda fixtures: WritingCaller(fixtures),
            return_artifacts=True,
        )
        expected_doc = assemble_markdown(
            sample.tender.project_name,
            sample.profile.company_name,
            drafts,
            "2026-01-05",
        )
        assert document.read_text(encoding="utf-8") == expected_doc
        assert "测试采购项目" in expected_doc and "**日期：2026-01-05**" in expected_doc

        section_files = sorted((arm_dir / "sections").glob("*.md"))
        assert len(section_files) == len(drafts) == len(projected["sections"])
        for draft, section_file in zip(drafts, section_files):
            expected_name = f"{draft.plan.order:02d}_{draft.plan.id}.md"
            assert section_file.name == expected_name
            expected_body = f"## {draft.plan.title}\n\n{draft.markdown.strip()}\n"
            assert section_file.read_text(encoding="utf-8") == expected_body

        text_artifacts = sample_report["arms"][arm]["text_artifacts"]
        expected_sections = [
            f"mini/{arm}/sections/{d.plan.order:02d}_{d.plan.id}.md" for d in drafts
        ]
        assert text_artifacts == {
            "document": f"mini/{arm}/document.md",
            "sections": expected_sections,
        }
        for rel in [text_artifacts["document"], *text_artifacts["sections"]]:
            assert (run_dir / rel).is_file()


def test_writing_run_real_default_emits_no_text(tmp_path):
    datasets = tmp_path / "datasets"
    _write_writing_dataset(datasets)
    run_dir = tmp_path / "runs"

    report = writing_run_real(
        datasets,
        run_dir=run_dir,
        caller_factory=lambda sample: WritingCaller(sample.fixtures),
    )
    sample_report = report["samples"][0]
    for arm in ARMS:
        assert not (run_dir / "mini" / arm).exists()
        assert not list(run_dir.rglob("document.md"))
        assert "text_artifacts" not in sample_report["arms"][arm]
        assert (run_dir / "mini" / f"{arm}.metrics.json").is_file()


def test_execute_arm_return_artifacts_toggle():
    sample = _make_writing_sample()
    projected, report_obj, drafts = execute_arm(
        sample,
        ARM_A,
        caller_factory=lambda fixtures: WritingCaller(fixtures),
        return_artifacts=True,
    )
    assert isinstance(projected, dict)
    assert len(drafts) >= 1 and all(draft.markdown for draft in drafts)
    assert len(report_obj.to_dict()["sections"]) == len(drafts)

    plain = execute_arm(
        sample,
        ARM_A,
        caller_factory=lambda fixtures: WritingCaller(fixtures),
    )
    assert isinstance(plain, dict) and plain == projected


def test_writing_main_rejects_emit_text_without_real(capsys):
    rc = writing_main(["--emit-text"])
    assert rc == 2
    assert "--emit-text" in capsys.readouterr().err


def test_writing_main_real_forwards_emit_text(tmp_path, monkeypatch):
    monkeypatch.setattr(realmode, "REAL_EVAL_BASE", tmp_path / "eval-real")
    monkeypatch.setattr(
        realmode, "settings", types.SimpleNamespace(deepseek_api_key="sk-test")
    )
    captured: dict = {}

    def fake_run_real(datasets_dir, **kwargs):
        captured.update(kwargs)
        return {
            "mode": MODE_REAL,
            "retrieval_mode": "offline",
            "run_dir": str(tmp_path),
            "samples": [],
        }

    monkeypatch.setattr(writing_runner_mod, "run_real", fake_run_real)
    rc = writing_main(["--real", "--emit-text"])
    assert rc == 0
    assert captured["emit_text"] is True
