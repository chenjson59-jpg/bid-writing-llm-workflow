"""T-060 真实 PDF 章节归一工具测试（内联假页面，零网络零真实文件）。"""
from __future__ import annotations

import pytest

from eval.realdata import build_chapter_markdown, normalize_cmap

_TOC = (
    "目录\n"
    "第一章 投标邀请........................................1\n"
    "第二章 投标人须知前附表........................4\n"
    "第三章 投标人须知....................................8\n"
    "第四章 评标方法和评标标准.......................25\n"
    "第五章 采购需求......................................28\n"
    "第六章 中标合同......................................45\n"
    "第七章 投标材料格式...............................63\n"
    "第八章 附件............................................77"
)
_EIGHT_TITLES = [
    "# 第一章 投标邀请",
    "# 第二章 投标人须知前附表",
    "# 第三章 投标人须知",
    "# 第四章 评标方法和评标标准",
    "# 第五章 采购需求",
    "# 第六章 中标合同",
    "# 第七章 投标材料格式",
    "# 第八章 附件",
]


def test_toc_leader_lines_are_not_headings_but_retained_as_text():
    pages = {
        1: "目录\n第一章 投标邀请........................................................................1\n第二章 评标办法....................................................................21",
        2: "第一章 投标邀请\n项目名称：测试采购项目\n采购编号：TEST-001。",
        3: "第二章 评标办法\n综合评分法，总分 100 分。",
    }
    md = build_chapter_markdown(pages)
    assert md.startswith("# 第一章 投标邀请\n")
    assert "# 第二章 评标办法" in md
    assert md.count("# 第") == 2
    assert "...." in md


def test_running_header_repeat_does_not_duplicate_heading():
    pages = {
        1: "第一章 投标邀请\n邀请正文。",
        2: "第一章 投标邀请\n页眉重复的章节名，仍是本章内容。",
        3: "第二章 评标办法\n评分内容。",
    }
    md = build_chapter_markdown(pages)
    assert md.count("# 第一章 投标邀请") == 1
    assert md.count("# 第二章 评标办法") == 1
    assert "页眉重复的章节名" in md


def test_preamble_attached_to_first_chapter():
    pages = {
        1: "封面：某采购项目采购文件\n2026 年 12 月",
        2: "第一章 投标邀请\n邀请函正文。",
    }
    md = build_chapter_markdown(pages)
    assert md.startswith("# 第一章 投标邀请")
    assert "封面：某采购项目采购文件" in md


def test_missing_chapter_heading_raises():
    with pytest.raises(ValueError, match="章节"):
        build_chapter_markdown({1: "纯文本无章节标题"})


def test_chapter_order_follows_document_sequence():
    pages = {
        1: "第三章 先出现第三章不符合顺序",
        2: "第一章 投标邀请\n正文一。",
        3: "第二章 评标办法\n正文二。",
        4: "第三章 采购需求\n正文三。",
    }
    md = build_chapter_markdown(pages)
    titles = [line for line in md.splitlines() if line.startswith("# ")]
    assert titles == ["# 第一章 投标邀请", "# 第二章 评标办法", "# 第三章 采购需求"]


def test_cmap_chapter_glyph_restored_in_headings_and_toc():
    text = "第一部分 投标邀请....1\n正文第一部分内容。"
    fixed = normalize_cmap(text)
    assert fixed.startswith("第一章 投标邀请....1")
    assert "正文第一部分内容。" in fixed


def test_legit_bufen_usage_untouched():
    text = "本章是采购文件的组成部分，分包情况见下表。"
    assert normalize_cmap(text) == text


def test_build_chapter_markdown_handles_cmap_defect():
    pages = {
        1: "目录\n第一部分 投标邀请........................................1\n第二部分 评标方法和评标标准....................21",
        2: "第一部分 投标邀请\n邀请函正文。",
        3: "第二部分 评标方法和评标标准\n评分正文。",
    }
    md = build_chapter_markdown(pages)
    titles = [line for line in md.splitlines() if line.startswith("# ")]
    assert titles == ["# 第一章 投标邀请", "# 第二章 评标方法和评标标准"]
    assert "第一章 投标邀请..." in md


def test_running_header_drives_chapter_split_without_body_headings():
    pages = {
        1: "招 标 文 件\n项目编号：GC-TEST\n封面内容。",
        2: _TOC,
        3: "投标邀请\n第 1 页\n邀请函正文 A。",
        4: "投标邀请\n第 2 页\n邀请函正文 B。",
        5: "投标人须知前附表\n第 4 页\n前附表内容。",
        6: "投标人须知\n第 10 页\n须知正文。",
        7: "评标方法和评标标准\n第 25 页\n评分标准正文。",
        8: "采购需求\n第 28 页\n技术参数正文。",
        9: "十、中标合同\n第 46 页\n合同条款正文。",
        10: "投标材料格式\n第 63 页\n格式正文。",
        11: "附件\n第 77 页\n附件正文。",
    }
    md = build_chapter_markdown(pages)
    titles = [line for line in md.splitlines() if line.startswith("# ")]
    assert titles == _EIGHT_TITLES
    assert md.count("# 第") == 8
    assert "封面内容。" in md and "目录" in md
    ch6 = md.split("# 第六章 中标合同")[1].split("# 第七章")[0]
    assert "合同条款正文。" in ch6 and "十、中标合同" in ch6
    ch2 = md.split("# 第二章 投标人须知前附表")[1].split("# 第三章")[0]
    assert "前附表内容。" in ch2


def test_header_split_keeps_all_page_content():
    pages = {
        1: "目录\n第一章 投标邀请....1\n第二章 附件....2",
        2: "投标邀请\n第 1 页\n邀请内容。",
        3: "附件\n第 2 页\n附件内容。",
    }
    md = build_chapter_markdown(pages)
    assert "邀请内容。" in md and "附件内容。" in md

def test_lone_hash_marker_lines_are_not_markdown_headings():
    # PDF 符号字形被 PyMuPDF 抽成独立成行的「#」，不得与下一行小标题拼成伪 H1
    pages = {
        1: "第一章 投标邀请\n邀请正文。",
        2: "第二章 采购需求\n配置表如下：\n#\n安装方式\n支持抱杆、壁挂安装。",
    }
    md = build_chapter_markdown(pages)
    titles = [line for line in md.splitlines() if line.startswith("#")]
    assert titles == ["# 第一章 投标邀请", "# 第二章 采购需求"]
    assert "#\n安装方式" not in md
    assert "安装方式" in md and "支持抱杆、壁挂安装。" in md

def test_running_header_miss_falls_back_to_body_headings():
    # 每页页眉都是项目名（不含任何章节核心名），目录能解析出章节时应回退正文「第X章」切分而非报错
    project_header = "某单位职工普惠活动采购文件示范文本"
    pages = {
        1: f"{project_header}\n封面内容。",
        2: f"{project_header}\n目录\n第一章 投标邀请....1\n第二章 投标人须知....2\n第三章 采购需求....3",
        3: f"{project_header}\n第一章 投标邀请\n邀请函正文。",
        4: f"{project_header}\n第二章 投标人须知\n须知正文。",
        5: f"{project_header}\n第三章 采购需求\n需求正文。",
    }
    md = build_chapter_markdown(pages)
    titles = [line for line in md.splitlines() if line.startswith("# ")]
    assert titles == ["# 第一章 投标邀请", "# 第二章 投标人须知", "# 第三章 采购需求"]
    assert "邀请函正文。" in md and "需求正文。" in md

def test_bare_chapter_toc_entries_with_leader_next_line_are_skipped():
    # 示范文本目录形态：裸「第X章」行，标题与点线引导在下一行；目录条目不得消耗章节序号，
    # 正文开章的裸章节号应与下一行标题拼成「# 第X章 标题」，正文不得塌缩进末章
    header = "北京市政府采购项目公开招标文件示范文本"
    pages = {
        1: f"{header}\n封面内容。",
        2: f"{header}\n目录\n第一章\n投标邀请........2\n第二章\n投标人须知........5",
        3: f"{header}\n第一章\n投标邀请\n一、项目基本情况\n邀请函正文。",
        4: f"{header}\n第二章\n投标人须知\n须知正文条款。",
    }
    md = build_chapter_markdown(pages)
    titles = [line for line in md.splitlines() if line.startswith("# ")]
    assert titles == ["# 第一章 投标邀请", "# 第二章 投标人须知"]
    ch1, ch2 = md.split("# 第二章 投标人须知")
    assert "邀请函正文。" in ch1 and "目录" in ch1
    assert "须知正文条款。" in ch2
    # 目录点线行保留为正文文本，但不得形成额外 H1
    assert md.count("# 第") == 2 and "........" in md


def test_in_document_chapter_enumeration_does_not_hijack_boundaries():
    # 正文中间「招标文件包括以下部分」的背靠背章目枚举（裸章节号+标题+下一章节号），
    # 不得劫持 expected 章节边界；真正的开章标题在后续页面
    header = "北京市政府采购项目公开招标文件示范文本"
    pages = {
        1: f"{header}\n第一章\n投标邀请\n正文一。",
        2: (
            f"{header}\n7.1 招标文件包括以下部分：\n"
            "第一章\n投标邀请\n第二章\n投标人须知\n7.2 投标人应认真阅读全部内容。"
        ),
        3: f"{header}\n第二章\n投标人须知\n正文二。",
    }
    md = build_chapter_markdown(pages)
    titles = [line for line in md.splitlines() if line.startswith("# ")]
    assert titles == ["# 第一章 投标邀请", "# 第二章 投标人须知"]
    ch1, ch2 = md.split("# 第二章 投标人须知")
    assert "7.1 招标文件包括以下部分：" in ch1
    assert "正文二。" in ch2 and "投标人应认真阅读全部内容" in ch1
