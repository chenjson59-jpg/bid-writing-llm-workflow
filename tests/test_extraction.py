"""结构化抽取（A9–A14）测试。"""
import hashlib
import json
from pathlib import Path

import pytest

from src.config import settings
from src.errors import ExtractError
from src.extraction.extractor import (
    MIN_BISECT_CHARS,
    DeepSeekModelCaller,
    ExtractStats,
    Unit,
    _cache_tag,
    _drop_misplaced_bid_format,
    _ensure_bid_format_items,
    _extract_unit,
    _normalize_budget,
    backfill_contract_highlights,
    build_units,
    detect_blank_special_contract,
    drop_role_day_conflicts,
    ground_check,
    merge_dict,
    merge_list,
    merge_partials,
    run_extraction,
)
from src.extraction.prompts import PROMPT_VERSION, build_prompt, focus_for_chapter
from src.extraction.schema import (
    normalize_bool,
    normalize_category,
    normalize_chapter_extraction,
    normalize_number,
    normalize_str_list,
)
from src.parsing.models import ParsedDocument, Section, TocEntry

# 一段合法的模型 JSON 输出
_OK_JSON = json.dumps(
    {
        "basic": {"project_name": "测试项目"},
        "evaluation": {"factors": [], "preliminary_review": [], "score_table": []},
        "qualification": {"items": []},
        "bid_format": {"items": []},
        "contract": {"highlights": []},
        "tech": {"requirements": []},
    },
    ensure_ascii=False,
)


_EMPTY_JSON = json.dumps(
    {
        "basic": {},
        "evaluation": {"factors": [], "preliminary_review": [], "score_table": []},
        "qualification": {"items": []},
        "bid_format": {"items": []},
        "contract": {"highlights": []},
        "tech": {"requirements": []},
    },
    ensure_ascii=False,
)

_FILLED_JSON = json.dumps(
    {
        "evaluation": {
            "factors": [
                {
                    "category": "价格",
                    "name": "投标报价",
                    "score": "30",
                    "source_quote": "投标报价30分",
                }
            ],
            "preliminary_review": ["投标文件完整"],
            "score_table": [{"factor": "投标报价", "score": "30", "comment": ""}],
        }
    },
    ensure_ascii=False,
)


def _ok_result() -> dict:
    return {"content": _OK_JSON, "finish_reason": "stop", "json_mode_used": True}


def _sections() -> list[Section]:
    return [
        Section(index=0, level=1, number="第一章", title="第一章 投标邀请",
                path=[], page_start=1, page_end=1, text="项目名称为测试项目。"),
        Section(index=1, level=1, number="第二章", title="第二章 评标办法",
                path=[], page_start=2, page_end=2, text="价格因素为30分。"),
    ]


def _entries() -> list[TocEntry]:
    return [
        TocEntry(level=1, title="第一章 投标邀请", page=1, page_end=1),
        TocEntry(level=1, title="第二章 评标办法", page=2, page_end=2),
    ]


def test_focus_for_whole_document_extracts_all():
    # 无章节结构时单元标题为「全文」，必须全字段抽取而非仅 basic
    assert focus_for_chapter([], "全文") == "all"


def test_normalize_budget_takes_amount_and_unit():
    text = "项目预算金额：300 万元、项目最高限价：300 万元"
    assert _normalize_budget(text) == "300万元"
    assert _normalize_budget("人民币 50 元") == "50元"
    assert _normalize_budget("") == ""


# ---- A9 单元切分 ----


def test_build_units_empty_raises():
    with pytest.raises(ExtractError):
        build_units([], [], markdown="")


def test_build_units_by_chapters():
    units = build_units(_sections(), _entries())
    assert len(units) == 2
    assert units[0].title == "第一章 投标邀请"
    assert "测试项目" in units[0].text


def test_build_units_no_chapter_fallback():
    units = build_units([], [], markdown="第一段\n\n第二段")
    assert len(units) == 1
    assert units[0].title == "全文"
    assert "第一段" in units[0].text


# ---- A10 章节重点路由 ----


def test_focus_routing_priority():
    assert focus_for_chapter([], "第三章 评标办法") == "evaluation"
    assert focus_for_chapter([], "第八章 投标文件格式") == "bid_format"
    assert focus_for_chapter(["第七章 合同"], "合同技术条款") == "tech"
    assert focus_for_chapter([], "第五章 合同条款") == "contract"
    assert focus_for_chapter([], "第二章 投标人须知") == "qualification"
    # 服务/活动/培训类关键词
    assert focus_for_chapter([], "第一章 采购需求") == "service_spec"
    assert focus_for_chapter([], "培训课程体系与计划") == "service_spec"
    assert focus_for_chapter([], "活动日程与实施方案") == "service_spec"
    # 完全不含重点关键词 → 兜底 basic
    assert focus_for_chapter([], "第一章 总则") == "basic"
    assert focus_for_chapter([], "项目概述") == "basic"


# ---- A11 宽容归一化 ----


def test_normalize_number():
    assert normalize_number("30分") == 30.0
    assert normalize_number(45) == 45.0
    assert normalize_number(None) is None
    assert normalize_number(True) is None
    assert normalize_number("abc") is None


def test_normalize_bool():
    assert normalize_bool("是") is True
    assert normalize_bool("否") is False
    assert normalize_bool(True) is True
    assert normalize_bool(None) is None
    assert normalize_bool("未知") is None


def test_normalize_str_list():
    assert normalize_str_list(None) == []
    assert normalize_str_list("abc") == ["abc"]
    assert normalize_str_list(["a", None, "b"]) == ["a", "b"]


def test_normalize_category():
    categories = ("资质", "财务", "业绩")
    assert normalize_category("资质要求", categories) == "资质"
    assert normalize_category("其他", categories) == "其他"


def test_normalize_chapter_extraction_expands_basic_container():
    raw = {
        "project": {"project_name": "某采购项目", "tender_no": "X-1"},
        "evaluation": {
            "factors": [{"name": "价格分", "score": "30分", "source_quote": "价格30分"}]
        },
    }
    norm, _warnings = normalize_chapter_extraction(raw)

    assert norm["basic"]["project_name"] == "某采购项目"
    assert norm["basic"]["tender_no"] == "X-1"
    assert norm["evaluation"]["factors"][0]["score"] == 30.0
    assert norm["qualification"]["items"] == []


# ---- A12 结果合并 ----


def test_merge_list_dedup():
    base = [{"name": "价格", "score": 30}, {"name": "技术", "score": 40}]
    extra = [{"name": "价格", "score": 30}, {"name": "商务", "score": 20}]

    merged = merge_list(base, extra)

    assert len(merged) == 3
    assert [m["name"] for m in merged] == ["价格", "技术", "商务"]


def test_merge_dict_scalar_first_wins():
    base = {"basic": {"project_name": "甲项目"}}
    extra = {"basic": {"project_name": "乙项目", "tender_no": "T-1"}}

    merged = merge_dict(base, extra)

    assert merged["basic"]["project_name"] == "甲项目"  # 先到先得
    assert merged["basic"]["tender_no"] == "T-1"


def test_merge_partials_accumulates():
    p1 = {"basic": {"project_name": "甲"}, "evaluation": {"factors": [{"name": "价格"}]}}
    p2 = {"evaluation": {"factors": [{"name": "技术"}]}}

    merged = merge_partials([p1, p2])

    assert merged["basic"]["project_name"] == "甲"
    assert [f["name"] for f in merged["evaluation"]["factors"]] == ["价格", "技术"]


# ---- A13 溯源核对 ----


def test_ground_check_normalizes_pipes_and_whitespace():
    doc = {"project_name": "智慧城市 建设项目", "evaluation_factors": [], "qualifications": []}
    full_text = "智慧城市｜建设项目"

    assert ground_check(doc, full_text) == []


def test_ground_check_reports_unverified():
    doc = {"budget_amount": "预算 100 万", "evaluation_factors": [], "qualifications": []}
    full_text = "本项目预算为壹佰万元"

    assert "预算金额" in ground_check(doc, full_text)


def test_ground_check_factor_quote():
    doc = {
        "evaluation_factors": [{"source_quote": "价格分30分"}],
        "qualifications": [],
    }
    full_text = "价格分30分"

    assert ground_check(doc, full_text) == []


# ---- 投标格式兜底（6.8）----

_EMPTY_PARTIAL = {
    "basic": {"project_name": ""},
    "evaluation": {"factors": [], "preliminary_review": [], "score_table": []},
    "qualification": {"items": []},
    "bid_format": {"items": []},
    "contract": {"highlights": []},
    "tech": {"requirements": []},
}


def test_ensure_bid_format_item_fills_blank():
    result = _ensure_bid_format_items([_EMPTY_PARTIAL], ["第八章 投标文件格式"], "法定代表人身份证明")
    assert result[0]["bid_format"]["items"] == [{"title": "法定代表人身份证明"}]


def test_ensure_bid_format_item_skips_chapter_title():
    result = _ensure_bid_format_items([_EMPTY_PARTIAL], [], "第八章 投标文件格式")
    assert result[0]["bid_format"]["items"] == []


def test_ensure_bid_format_item_skips_when_present():
    partial = {**_EMPTY_PARTIAL, "bid_format": {"items": [{"title": "已有条目"}]}}
    result = _ensure_bid_format_items([partial], ["第八章 投标文件格式"], "法定代表人身份证明")
    assert result[0]["bid_format"]["items"] == [{"title": "已有条目"}]


def test_ensure_bid_format_items_scans_chapter_text():
    text = (
        "一、资格证明文件格式\n"
        "投标文件（资格证明文件）封面（非实质性格式）\n"
        "1-2 投标人资格声明书\n"
        "投标书（实质性格式）\n"
        "附：法定代表人（单位负责人）身份证明\n"
        "开标一览表（实质性格式）\n"
    )
    result = _ensure_bid_format_items([_EMPTY_PARTIAL], [], "第七章 投标文件格式", text)

    titles = [item["title"] for item in result[0]["bid_format"]["items"]]
    # 分组标题「一、资格证明文件格式」不算具体模板
    assert len(titles) == 5
    assert "一、资格证明文件格式" not in titles
    assert "投标书（实质性格式）" in titles


def test_drop_misplaced_bid_format_in_qualification_chapter():
    partial = {
        **_EMPTY_PARTIAL,
        "bid_format": {"items": [{"title": "营业执照等证明文件"}]},
    }
    result = _drop_misplaced_bid_format([partial], [], "第三章 资格审查")

    assert result[0]["bid_format"]["items"] == []


def test_keep_bid_format_in_format_chapter():
    partial = {
        **_EMPTY_PARTIAL,
        "bid_format": {"items": [{"title": "投标书"}]},
    }
    result = _drop_misplaced_bid_format([partial], [], "第七章 投标文件格式")

    assert result[0]["bid_format"]["items"] == [{"title": "投标书"}]


# ---- A14 截断二分 ----


class _TruncatingCaller:
    """第一次返回截断，之后返回正常结果。"""

    def __init__(self):
        self.calls = 0

    def generate(self, messages, json_mode):
        self.calls += 1
        if self.calls == 1:
            return {"content": "", "finish_reason": "length", "json_mode_used": True}
        return _ok_result()


def test_extract_unit_bisects_on_truncation():
    caller = _TruncatingCaller()
    unit = Unit("长章节", [], "章" * MIN_BISECT_CHARS)
    stats = ExtractStats()

    result = _extract_unit(unit, caller, stats)

    assert len(result) == 2  # 二分后上下两部分
    assert caller.calls == 3
    assert stats.calls == 3


def test_extract_unit_short_text_no_bisect():
    caller = _TruncatingCaller()
    unit = Unit("短章节", [], "短" * (MIN_BISECT_CHARS - 100))
    stats = ExtractStats()

    with pytest.raises(ExtractError):
        _extract_unit(unit, caller, stats)


class _EmptyThenFilledCaller:
    """第一次返回全空（模拟模型抖动），第二次返回正常结果。"""

    def __init__(self):
        self.calls = 0

    def generate(self, messages, json_mode):
        self.calls += 1
        content = _EMPTY_JSON if self.calls == 1 else _FILLED_JSON
        return {"content": content, "finish_reason": "stop", "json_mode_used": True}


def test_extract_unit_retries_when_evaluation_empty():
    caller = _EmptyThenFilledCaller()
    unit = Unit("第四章 评标办法", [], "综合评分法：投标报价30分。")
    stats = ExtractStats()

    result = _extract_unit(unit, caller, stats)

    assert caller.calls == 2
    assert result[0]["evaluation"]["factors"]

# ---- DeepSeekModelCaller 的 SDK 重试配置化（T-026，离线 monkeypatch，无真实网络）----


def test_deepseek_caller_passes_configured_max_retries(monkeypatch):
    import openai

    captured: dict = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)

    DeepSeekModelCaller()

    assert captured["max_retries"] == settings.llm_max_retries
    assert captured["timeout"] == settings.llm_timeout


def test_deepseek_caller_respects_zero_retries(monkeypatch):
    import openai

    captured: dict = {}

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(openai, "OpenAI", _FakeOpenAI)
    monkeypatch.setattr(settings, "llm_max_retries", 0)

    DeepSeekModelCaller()

    assert captured["max_retries"] == 0

# ---- T-068 投标材料格式章节路由（货物样本「投标材料格式」同义识别）----

class _BidFormatCaller:
    """格式章固定返回 bid_format 条目，模拟真实模型对格式章的输出。"""

    def generate(self, messages, json_mode):
        payload = {
            "basic": {},
            "evaluation": {"factors": [], "preliminary_review": [], "score_table": []},
            "qualification": {"items": []},
            "bid_format": {"items": [{"title": "开标一览表", "content": ""}]},
            "contract": {"highlights": []},
            "tech": {"requirements": []},
        }
        return {
            "content": json.dumps(payload, ensure_ascii=False),
            "finish_reason": "stop",
            "json_mode_used": True,
        }


def test_t068_focus_routing_bid_material_format_chapter():
    # 货物样本格式章为「投标材料格式」，与「投标文件格式」同义，须路由到 bid_format
    assert focus_for_chapter([], "第七章 投标材料格式") == "bid_format"
    # 既有口径保持不变
    assert focus_for_chapter([], "第八章 投标文件格式") == "bid_format"
    assert focus_for_chapter([], "第三章 投标人须知") == "qualification"


def test_t068_drop_keeps_bid_format_in_material_format_chapter():
    partial = {
        **_EMPTY_PARTIAL,
        "bid_format": {"items": [{"title": "投标函（上传扫描件）"}]},
    }
    result = _drop_misplaced_bid_format([partial], [], "第七章 投标材料格式")

    assert result[0]["bid_format"]["items"] == [{"title": "投标函（上传扫描件）"}]


def test_t068_ensure_bid_format_items_for_material_format_chapter():
    text = (
        "开标一览表（实质性格式）\n"
        "投标书（实质性格式）\n"
        "附：法定代表人身份证明\n"
    )
    result = _ensure_bid_format_items([_EMPTY_PARTIAL], [], "第七章 投标材料格式", text)

    titles = [item["title"] for item in result[0]["bid_format"]["items"]]
    assert "开标一览表（实质性格式）" in titles
    assert "投标书（实质性格式）" in titles


def test_t068_bid_material_format_items_survive_pipeline():
    # 端到端复现 T-067 的 bid_format_items 0/23：格式章模型条目经 drop/ensure 后必须存活
    unit = Unit("第七章 投标材料格式", [], "开标一览表（实质性格式）")
    stats = ExtractStats()

    result = _extract_unit(unit, _BidFormatCaller(), stats)
    result = _drop_misplaced_bid_format(result, unit.path, unit.title)
    result = _ensure_bid_format_items(result, unit.path, unit.title, unit.text)

    titles = [item["title"] for item in result[0]["bid_format"]["items"]]
    assert "开标一览表" in titles


# ---- T-069 脱敏假名预算金额归一（【金额X】万元/元）----


def test_t069_normalize_pseudonym_budget():
    # 04 形态：预算/最高限价两个不同假名，取首个，去标签与空白
    assert _normalize_budget("预算金额：【金额A】 万元；最高限价：【金额B】 万元") == "【金额A】万元"
    # 05/06 形态：同假名两单元格拼接
    assert _normalize_budget("项目预算金额：【金额A】 万元、项目最高限价：【金额A】 万元") == "【金额A】万元"
    # 07 形态：万元/元混合单位，首个匹配保留万元
    assert _normalize_budget("投资额（如有）： 【金额A】万元；合同估算价（如有）： 【金额A】元") == "【金额A】万元"
    # 无内部空白变体，字母覆盖到 G
    assert _normalize_budget("本项目预算为人民币【金额G】万元") == "【金额G】万元"
    # 数字金额回退口径保持不变
    assert _normalize_budget("项目预算金额：300 万元、项目最高限价：300 万元") == "300万元"
    assert _normalize_budget("人民币 50 元") == "50元"
    # 假名与数字都无法匹配时回退 strip 原文；空串仍为空串
    assert _normalize_budget("待定") == "待定"
    assert _normalize_budget("") == ""


# ---- T-070 提示词逐字契约、score_table 留白与版本升级（v6）----


def test_t070_prompt_version_bumped_to_v6_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"  # T-085 再次 bump（v12→v13），当前版本在此锁定
    doc = ParsedDocument(
        doc_id="t070",
        doc_type="tender_file",
        parser="local",
        source_name="t070.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t070").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带新版本，旧提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t070_prompt_requires_verbatim_continuous_quote():
    system = build_prompt([], "第三章 投标人须知", "正文")[0]["content"]
    assert "连续子串" in system
    assert ("禁止改写" in system) or ("不得改写" in system)
    assert "不得拼接不相邻单元格" in system
    # 逐字契约同时覆盖 source_quote 与 thresholds
    assert "source_quote" in system
    assert "thresholds" in system


def test_t070_prompt_score_table_leave_empty_without_summary_table():
    system = build_prompt([], "第四章 评标办法", "正文")[0]["content"]
    # 无独立评分汇总表时必须留空，禁止把 factors 重复镜像进 score_table
    assert "独立评分汇总表" in system
    assert "空数组 []" in system

# ---- T-073 修复 07 回归：evaluation.factors 细粒度与 score_table 大类汇总边界（v7）----


def test_t073_prompt_version_bumped_to_v7_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"
    doc = ParsedDocument(
        doc_id="t073",
        doc_type="tender_file",
        parser="local",
        source_name="t073.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t073").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带当前版本（T-085 已 bump 至 v13），旧提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t073_prompt_requires_fine_grained_evaluation_factors():
    system = build_prompt([], "第三章 评标办法（综合评估法）", "正文")[0]["content"]
    # 评分办法的最细粒度评分项必须逐条进 factors，大类汇总分不得替代其下细项
    assert "最细粒度评分项" in system
    assert "不得用大类汇总分替代" in system
    # 表格型评标办法的每个评分行也是 factor，不得因表格呈现而漏抽
    assert "每个评分行" in system


def test_t073_prompt_keeps_detail_table_out_of_score_table():
    system = build_prompt([], "第三章 评标办法（综合评估法）", "正文")[0]["content"]
    # 评标办法逐项明细表是 factors 的数据来源，不得整表搬进 score_table
    assert "明细表" in system
    assert "不得整表搬进 score_table" in system
    # score_table 仅承接独立于评分明细之外的大类评分汇总/分值换算表
    assert "大类评分汇总" in system
    assert "分值换算表" in system


def test_t073_prompt_verbatim_contract_must_not_raise_granularity():
    system = build_prompt([], "第三章 评标办法（综合评估法）", "正文")[0]["content"]
    # 逐字契约只约束引用保真，不得据此合并、省略评分细项或抬高抽取粒度
    assert "抬高抽取粒度" in system
    # v6 既有逐字契约必须保留，不弱化
    assert "连续子串" in system
    assert "不得拼接不相邻单元格" in system
# ---- T-075 治理 contract_highlights 过抽：项目专用实质要点粒度契约（v8）----


def test_t075_prompt_version_bumped_to_v8_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"
    doc = ParsedDocument(
        doc_id="t075",
        doc_type="tender_file",
        parser="local",
        source_name="t075.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t075").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带 v13，v10 提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t075_prompt_contract_highlights_source_boundary_special_vs_general():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 以专用合同条款/合同协议书等项目专属约定为主要来源
    assert "专用合同条款" in system
    assert "合同协议书" in system
    # 通用合同条款/示范文本的模板条文不得逐条搬运
    assert "通用合同条款" in system
    assert "模板条文" in system


def test_t075_prompt_contract_highlights_material_clause_criteria_and_exclusions():
    system = build_prompt([], "第六章 中标合同", "正文")[0]["content"]
    # 只抽项目专用的实质性合同要点
    assert "实质性合同要点" in system
    # 排除词语定义、无项目特定值的通用义务复述、未填值的模板空壳句
    assert "词语定义" in system
    assert "通用义务复述" in system
    assert "空壳句" in system


def test_t075_prompt_contract_highlights_dedup_and_leave_empty():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 同一要点重复出现（正文叙述与列表）合并为一条
    assert "合并为一条" in system
    # 无项目专用合同要点时给空数组，不得用模板条文凑数
    assert "空数组 []" in system


def test_t075_prompt_v7_rules_must_not_be_weakened():
    system = build_prompt([], "第三章 评标办法（综合评估法）", "正文")[0]["content"]
    # v7 的 factors 细粒度、score_table 边界与 v6 逐字契约必须原样保留
    assert "最细粒度评分项" in system
    assert "不得整表搬进 score_table" in system
    assert "连续子串" in system
    assert "不得拼接不相邻单元格" in system
# ---- T-077 治理 contract_highlights 残留缺口：去重自检、合同章来源限定、项目特定硬约定（v9）----


def test_t077_prompt_version_bumped_to_v9_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"
    doc = ParsedDocument(
        doc_id="t077",
        doc_type="tender_file",
        parser="local",
        source_name="t077.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t077").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带 v13，v10 提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t077_contract_highlights_limited_to_contract_chapters():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 仅从合同性章节抽取；投标人须知/格式/评标办法的签约总则不进本字段
    assert "中标合同等合同性章节" in system
    assert "投标人须知" in system
    assert "不填入本字段" in system


def test_t077_contract_highlights_dedup_self_check():
    system = build_prompt([], "第六章 中标合同", "正文")[0]["content"]
    # 同一法律事项先归并、只留信息最完整一条
    assert "同一法律事项" in system
    assert "信息最完整" in system
    # 输出前自检，不得保留两条指向同一事项
    assert "自检" in system
    assert "不得保留两条" in system


def test_t077_contract_hard_terms_vs_procedural_and_operational_exclusions():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 收紧为项目特定硬约定
    assert "项目特定硬约定" in system
    # 显式排除：程序性时限/审批流程、责任划分模板句、履约操作细节、未选争议备选项
    assert "程序性时限" in system
    assert "责任划分模板句" in system
    assert "履约操作细节" in system
    assert "未被选中的诉讼或仲裁备选项" in system
    # 带明确天数的硬性交付/售后节点仍应抽取，防止误杀服务样本 gold
    assert "硬性履约节点或违约触发条件" in system


def test_t077_v8_rules_must_not_be_weakened():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # v8 的来源边界、要点判定、排除项与去重留白必须原样保留
    assert "专用合同条款" in system
    assert "通用合同条款" in system
    assert "模板条文" in system
    assert "实质性合同要点" in system
    assert "词语定义" in system
    assert "通用义务复述" in system
    assert "空壳句" in system
    assert "合并为一条" in system
    assert "空数组 []" in system
    # v7 评分字段边界与 v6 逐字契约同样不得弱化
    assert "最细粒度评分项" in system
    assert "不得整表搬进 score_table" in system
    assert "连续子串" in system


# ---- T-079 治理 07 contract 残留：程序模板强排除、数字保真、硬约定召回与来源加固（v10）----


def test_t079_prompt_version_bumped_to_v10_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"
    doc = ParsedDocument(
        doc_id="t079",
        doc_type="tender_file",
        parser="local",
        source_name="t079.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t079").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带 v13，v10 提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t079_contract_programmatic_template_strong_exclusion():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 首要判定：只抽专用合同条款/合同协议书填入的本项目约定值
    assert "首要判定" in system
    # 通用合同条款里只规定流程天数的条文即使含数字也不抽
    assert "流程天数" in system
    # 07 实测残留反例（v9 仍被误抽的程序模板）
    assert "测量基准" in system
    assert "施工控制网" in system
    assert "暂停复工" in system
    assert "变更报价" in system


def test_t079_contract_number_fidelity_no_borrowing():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 条目数值必须在来源句逐字定位，禁止从相邻条款/其他角色套用推测
    assert "逐字定位" in system
    assert "套用" in system
    assert "角色自身条款" in system
    # 数值无法逐字定位时不得编造
    assert "不得编造" in system


def test_t079_contract_hard_terms_recall_examples():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 安全生产费用比例、人员到岗/考勤与例会要求属应抽的项目特定硬约定
    assert "安全生产费用" in system
    assert "例会" in system


def test_t079_contract_source_boundary_notice_examples():
    system = build_prompt([], "第二章 投标人须知", "正文")[0]["content"]
    # 中标通知书限期订合同、拒签/弃标保证金后果属投标人须知，即使含天数比例也不填本字段
    assert "中标通知书" in system
    assert "拒签" in system


def test_t079_v9_rules_must_not_be_weakened():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # v9 来源限定/去重自检/硬约定与排除项原样保留
    assert "中标合同等合同性章节" in system
    assert "同一法律事项" in system
    assert "不得保留两条" in system
    assert "项目特定硬约定" in system
    assert "程序性时限" in system
    assert "责任划分模板句" in system
    assert "未被选中的诉讼或仲裁备选项" in system
    assert "硬性履约节点或违约触发条件" in system
    # v8 粒度契约
    assert "实质性合同要点" in system
    assert "空壳句" in system
    assert "空数组 []" in system
    # v7/v6 评分字段边界与逐字契约
    assert "最细粒度评分项" in system
    assert "不得整表搬进 score_table" in system
    assert "连续子串" in system


# ---- T-080 治理 05 空白模板零召回：未填空白句强排除、已填专用条款优先、指引句排除（v11）----


def test_t080_prompt_version_bumped_to_v11_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"
    doc = ParsedDocument(
        doc_id="t080",
        doc_type="tender_file",
        parser="local",
        source_name="t080.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t080").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带 v13，v10 提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t080_contract_blank_template_strong_exclusion():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 含未填数值/期限空位的空白模板句一律不抽
    assert "空白模板" in system
    assert "空白占位" in system
    assert "元（大写）" in system
    # 输出前再逐条检查，命中空白占位的条目直接删除
    assert "直接删除" in system


def test_t080_contract_filled_special_clause_preferred():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 同一事项通用条款空白、专用条款已填值时，只抽专用条款的已填值约定
    assert "已填值" in system
    assert "专用条款中已填" in system


def test_t080_contract_pointer_sentence_excluded():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 仅指向其他章节、本身无实质约定的指引句不抽（含争议解决占位行）
    assert "指引句" in system
    assert "见合同条款专用部分" in system


def test_t080_v10_rules_must_not_be_weakened():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # v10 四组规则原样保留
    assert "首要判定" in system
    assert "逐字定位" in system
    assert "角色自身条款" in system
    assert "安全生产费用" in system
    assert "中标通知书" in system
    # v9/v8 关键契约
    assert "项目特定硬约定" in system
    assert "同一法律事项" in system
    assert "实质性合同要点" in system
    assert "空数组 []" in system
    # v7/v6 评分字段边界与逐字契约
    assert "最细粒度评分项" in system
    assert "连续子串" in system
# ---- T-083 治理 05 合同零召回根因：空白专用部分兜底、跨章合同要点召回与实测反例（v12）----


def test_t083_prompt_version_bumped_to_v12_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"
    doc = ParsedDocument(
        doc_id="t083",
        doc_type="tender_file",
        parser="local",
        source_name="t083.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t083").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带 v13，v11 提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t083_blank_special_part_fallback_moved_to_deterministic_t085():
    # T-085：v12 规则 A 提示词段实测遵从失败且引发 04/06/07 过抽，已从提示词删除，
    # 空白专用部分兜底改由 extractor 确定性后置处理承接（见本文件 T-085 分区）。
    system = build_prompt([], "第六章 中标合同", "正文")[0]["content"]
    assert "整体为未填值的空白模板" not in system
    assert "而非其处于专用还是通用部分" not in system
    # 空白模板强排除等历史规则不弱化
    assert "空白模板" in system and "直接删除" in system


def test_t083_cross_chapter_contract_recall():
    system = build_prompt([], "第五章 采购需求", "正文")[0]["content"]
    # 采购需求/技术要求等非合同章节里的付款节点、违约、质保条款同样入 contract.highlights
    assert "非合同章节" in system
    assert "同样填入 contract.highlights" in system


def test_t083_dispute_anti_examples_from_sample_05():
    system = build_prompt([], "第六章 中标合同", "正文")[0]["content"]
    # 05 实测：指引句与两个未选定争议备选项均不抽
    assert "本项目选择解决方式：见合同条款专用部分。" in system
    assert "贸易仲裁委员会" in system


def test_t083_role_number_anti_example_from_sample_07():
    system = build_prompt([], "第六章 合同条款", "正文")[0]["content"]
    # 07 实测：项目经理 21 天不得套用到技术负责人（该角色自身条款为 15 天）
    assert "21 天" in system and "15 天" in system
    assert "项目经理" in system and "技术负责人" in system


def test_t083_v11_rules_must_not_be_weakened():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # v11 三组规则原样保留
    assert "空白模板" in system
    assert "直接删除" in system
    assert "指引句" in system
    assert "专用条款中已填" in system
    # v10 四组规则原样保留
    assert "首要判定" in system
    assert "逐字定位" in system
    assert "角色自身条款" in system
    assert "安全生产费用" in system
    assert "中标通知书" in system
    # v9/v8 关键契约
    assert "项目特定硬约定" in system
    assert "同一法律事项" in system
    assert "实质性合同要点" in system
    assert "空数组 []" in system
    # v7/v6 评分字段边界与逐字契约
    assert "最细粒度评分项" in system
    assert "连续子串" in system
# ---- T-085 v13：规则 A 确定性后置补条、工程量清单跨章召回、角色天数冲突过滤（离线 TDD）----


def test_t085_prompt_version_bumped_to_v13_and_cache_tag_carries_it():
    assert PROMPT_VERSION == "v13"
    doc = ParsedDocument(
        doc_id="t085",
        doc_type="tender_file",
        parser="local",
        source_name="t085.pdf",
        source_path="",
        source_sha256=hashlib.sha256(b"t085").hexdigest(),
        source_bytes=4,
        pages=1,
        toc=[],
        sections=[],
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown="正文",
    )
    # 缓存标签携带 v13，v12 提示词产物自然失效（A10/A13）
    assert "|v13|" in _cache_tag(doc)


def test_t085_rule_b_cross_chapter_recall_covers_bill_of_quantities():
    system = build_prompt([], "第五章 工程量清单", "正文")[0]["content"]
    # 规则 B 跨章合同要点召回扩到工程量清单（含清单计价说明），治 07 G10 安全费 2% 漏抽
    assert "工程量清单（含清单计价说明）" in system
    assert "同样填入 contract.highlights" in system


def test_t085_rule_d_role_pairing_self_check_wording():
    system = build_prompt([], "第四章 合同条款及格式", "正文")[0]["content"]
    # 输出前角色-数值配对自检；07 实测反例保留
    assert "同一角色若出现两个不同天数" in system
    assert "21 天" in system and "15 天" in system
    assert "项目经理" in system and "技术负责人" in system


# 空白专用合同条款合成文本：13 个空白槽、0 个已填数值
_T085_BLANK_SPECIAL = (
    "合同条款专用部分\n"
    "三、合同价格\n合同总金额为人民币\n元（大写）：\n元（小写）。\n"
    "四、付款方式\n支付合同总金额的\n，即人民币\n元（大写）：\n元（小写）；\n"
    "六、质量标准\n补足或更换的货物应在签署货损证明之日起\n日内运达甲方指定地点。\n"
    "七、技术服务和保修责任\n质量保修期为验收证书签署之日起\n个月。\n"
    "乙方在接到通知后\n小时内予以答复，每周\n天\n小时提供服务。\n"
    "八、违约责任\n每逾期一天按每天\n‰的比例支付违约金，累计不超过合同总金额的\n%；\n"
    "上述逾期超过\n天且未交货的，甲方有权解除合同。\n"
    "九、履约保证金\n收到中标通知书后\n个工作日内提供合同总价\n%的履约保证金。\n"
)

# 已填值专用合同条款合成文本：13 个已填数值、0 个空白槽
_T085_FILLED_SPECIAL = (
    "合同条款专用部分\n"
    "合同总金额为人民币300 万元，履约保证金为合同总价的3%。\n"
    "质量保修期为验收证书签署之日起72 个月。\n"
    "乙方在接到通知后4 小时内予以答复，每周5 天8 小时提供服务。\n"
    "每逾期一天按每天0.5 ‰支付违约金，累计不超过合同总金额的10%；逾期超过20 天有权解除。\n"
    "收到中标通知书后5 个工作日内提供履约保证金，预付款30%、到货款30%、验收款20%。\n"
)

_T085_GENERAL = (
    "合同条款通用部分\n"
    "6.\n若发生延期交货或延期付款情形之外的任何违约时，违约方在接到对方通知时，\n"
    "均应当就每一项违约向对方支付相当于合同金额5%的违约金。\n"
    "（2）\n若货物为假冒伪劣产品，乙方应按照合同总金额的2 倍向甲方支付惩罚性赔偿金，"
    "若该赔偿不足应补足。\n"
    "（3）\n如乙方在合同规定的交货日期后10 天内仍未能交货，则视为乙方不能交货，"
    "甲方有权解除合同。\n"
    "付款比例、金额见合同条款专用部分。\n"
    "中标供应商在收到中标通知书后\n个工作日内以信汇方式提交履约担保。\n"
)


def test_t085_detect_blank_special_contract_three_states():
    blank_units = [Unit("第六章 中标合同", [], _T085_BLANK_SPECIAL + _T085_GENERAL)]
    assert detect_blank_special_contract(blank_units) is True

    filled_units = [Unit("第六章 中标合同", [], _T085_FILLED_SPECIAL + _T085_GENERAL)]
    assert detect_blank_special_contract(filled_units) is False

    no_marker_units = [Unit("第四章 服务合同", [], "甲方应于10 日内付款，违约金5%。")]
    assert detect_blank_special_contract(no_marker_units) is False

    # 非 contract 焦点单元不参与检测
    basic_units = [Unit("第一章 招标公告", [], _T085_BLANK_SPECIAL)]
    assert detect_blank_special_contract(basic_units) is False


def test_t085_backfill_appends_verbatim_hard_clauses_only_when_triggered():
    units = [Unit("第六章 中标合同", [], _T085_BLANK_SPECIAL + _T085_GENERAL)]
    out = backfill_contract_highlights(units, [])
    full_text = units[0].text
    # 三条硬约定句（5% 违约金 / 2 倍赔偿 / 10 天解除），指引句与空白句排除
    assert len(out) == 3
    assert all(isinstance(item, str) and item in full_text for item in out)
    assert any("5%的违约金" in item for item in out)
    assert any("2 倍" in item and "惩罚性赔偿金" in item for item in out)
    assert any("10 天" in item and "解除合同" in item for item in out)
    assert not any("见合同条款专用部分" in item for item in out)


def test_t085_backfill_dedups_existing_highlight_by_normalized_containment():
    units = [Unit("第六章 中标合同", [], _T085_BLANK_SPECIAL + _T085_GENERAL)]
    existing = ["均应当就每一项违约向对方支付相当于合同金额5%的违约金。"]
    out = backfill_contract_highlights(units, existing)
    assert existing[0] in out
    # 候选长句与既有条目归一化重叠 -> 不重复追加
    assert sum("5%的违约金" in item for item in out) == 1
    assert len(out) == 3  # 既有 1 条 + 另两条候选


def test_t085_backfill_no_trigger_returns_existing_unchanged():
    units = [Unit("第六章 中标合同", [], _T085_FILLED_SPECIAL + _T085_GENERAL)]
    existing = ["已有约定30%。"]
    assert backfill_contract_highlights(units, existing) == existing


def test_t085_backfill_respects_item_cap():
    sentences = "".join(f"乙方违约应支付合同金额{i}%的违约金。" for i in range(1, 16))
    units = [Unit("第六章 中标合同", [], _T085_BLANK_SPECIAL + "合同条款通用部分\n" + sentences)]
    out = backfill_contract_highlights(units, [])
    assert len(out) == 10


def test_t085_drop_role_day_conflicts_cross_role_collision():
    items = [
        "项目经理每月在现场工作天数不得少于21 天，发包人将根据考勤记录考评。",
        "技术负责人每月在现场工作天数不得少于21 天，发包人将根据考勤记录考评。",
        "投标文件中明确的技术负责人在项目施工期间每月在现场工作天数不得少15 天且例会必须参加。",
    ]
    out = drop_role_day_conflicts(items)
    # 技术负责人 21 天与项目经理撞数 -> 丢弃套用条；15 天自身条款保留
    assert items[0] in out and items[2] in out
    assert items[1] not in out
    assert len(out) == 2


def test_t085_drop_role_day_conflicts_no_conflict_unchanged():
    items = [
        "项目经理每月在现场工作天数不得少于21 天。",
        "安全管理人员(专职安全生产管理人员)每月在现场工作天数不得少于21 天。",
    ]
    # 每个角色仅一个天数，角色内无冲突 -> 原样保留
    assert drop_role_day_conflicts(items) == items


def test_t085_drop_role_day_conflicts_ambiguous_dual_day_both_dropped():
    # 同角色两个天数且都不与其他角色撞数 -> 无法裁决，保守双弃
    items = [
        "技术负责人每月在现场工作天数不得少于21 天的安排。",
        "技术负责人每月在现场工作天数不得少于15 天的安排。",
    ]
    assert drop_role_day_conflicts(items) == []


def test_t085_drop_role_day_conflicts_keeps_non_role_items_and_input():
    items = [
        "工程预付款的总金额为签约合同价的30%，一次性支付给承包人。",
        "缺陷责任期（工程质量保修期）：壹年。",
    ]
    snapshot = list(items)
    assert drop_role_day_conflicts(items) == items
    assert items == snapshot  # 不修改入参


class _T085EmptyContractCaller:
    """每个单元都返回空 contract 的脚本化 caller。"""

    def generate(self, messages, json_mode):
        return {
            "content": json.dumps({"contract": {"highlights": []}}),
            "finish_reason": "stop",
            "json_mode_used": True,
        }


def _t085_parsed_doc(doc_id: str, text: str, tmp_path: Path) -> ParsedDocument:
    entries = [TocEntry(level=1, title="第六章 中标合同", page=1, page_end=2)]
    sections = [
        Section(
            index=0,
            level=1,
            number="第六章",
            title="第六章 中标合同",
            path=[],
            page_start=1,
            page_end=2,
            text=text,
        )
    ]
    return ParsedDocument(
        doc_id=doc_id,
        doc_type="tender_file",
        parser="local",
        source_name=f"{doc_id}.pdf",
        source_path="",
        source_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        source_bytes=len(text.encode("utf-8")),
        pages=2,
        toc=entries,
        sections=sections,
        images=[],
        warnings=[],
        artifacts_dir=str(tmp_path),
        markdown_path="",
        images_dir="",
        parsed_at="2026-01-01T00:00:00",
        parser_meta={},
        markdown=text,
    )


def test_t085_run_extraction_backfills_blank_special_and_keeps_filled_clean(tmp_path):
    # 空白专用部分：模型零产出时确定性补条在编排层生效
    blank_doc = _t085_parsed_doc(
        "t085-blank", _T085_BLANK_SPECIAL + _T085_GENERAL, tmp_path / "blank"
    )
    blank_result = run_extraction(
        blank_doc, caller=_T085EmptyContractCaller(),
        output_dir=tmp_path / "blank", force=True,
    )
    assert len(blank_result.contract_highlights) == 3
    assert all(item in blank_doc.markdown for item in blank_result.contract_highlights)

    # 已填专用部分：零污染，不触发补条
    filled_doc = _t085_parsed_doc(
        "t085-filled", _T085_FILLED_SPECIAL + _T085_GENERAL, tmp_path / "filled"
    )
    filled_result = run_extraction(
        filled_doc, caller=_T085EmptyContractCaller(),
        output_dir=tmp_path / "filled", force=True,
    )
    assert filled_result.contract_highlights == []
