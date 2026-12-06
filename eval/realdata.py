"""T-060 真实 PDF → 章节归一 markdown 准备工具。

复用生产解析的页面文本清洗（src.parsing.local_parser._page_text）与目录解析
（src.parsing.toc），把无书签真实招标文件切成 eval loader 可消费的 H1 章节 markdown：

- 修正源 PDF 标题字体 ToUnicode 缺陷（行首「第X部分」还原为「第X章」）；
- 主策略：目录页解析章名，正文每页页眉标签（如「投标人须知」「十、中标合同」）
  按最长包含、单调不倒退规则归属章节；封面/目录页作为前挂并入第一章；
- 回退策略：无目录页时按正文「第X章」标题行切分，目录引导点行保留为正文，
  页眉重复章节名不产生新标题。

本模块只做结构归一，不做脱敏（脱敏由 eval.desensitize 负责）。
"""
from __future__ import annotations

import argparse
import re
from collections.abc import Mapping
from pathlib import Path

from src.parsing.local_parser import _page_text
from src.parsing.toc import SECTION_NUMBER_RES, _toc_lines_to_raw, looks_like_toc_page

CHAPTER_LINE_RE = re.compile(r"^(第[一二三四五六七八九十百]+章)(?:\s+(.+?))?$")
# 源 PDF 标题字体 ToUnicode 缺陷：行首「第X部分」实为「第X章」（仅行首章节模式，正文「组成部分」等不动）
_CMAP_CHAPTER_RE = re.compile(r"(?m)^(第[一二三四五六七八九十百]+)部分(?=\s|$)")
# PDF 符号字形被 PyMuPDF 抽成独立成行的「#」：若保留，eval loader 的 H1 正则
# （^#\s+，\s 含换行）会把它与下一行小标题拼成伪标题，使该段内容掉出抽取单元
_LONE_HASH_LINE_RE = re.compile(r"(?m)^#[ \t]*\r?\n")
_CN_NUM = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _chapter_number(heading: str) -> int | None:
    match = re.match(r"^第([一二三四五六七八九十百]+)章", heading)
    if not match:
        return None
    raw = match.group(1)
    if raw == "十":
        return 10
    if raw.startswith("十"):
        return 10 + _CN_NUM.get(raw[1:], 0)
    if raw.endswith("十"):
        return _CN_NUM.get(raw[0], 0) * 10
    if "十" in raw:
        tens, ones = raw.split("十", 1)
        return _CN_NUM.get(tens, 0) * 10 + _CN_NUM.get(ones, 0)
    return _CN_NUM.get(raw)


def normalize_cmap(text: str) -> str:
    """修正源 PDF 标题字体 ToUnicode 缺陷：行首「第X部分」还原为「第X章」。

    仅匹配行首章节编号模式；正文「组成部分」「分包」等正常用法不受影响。
    """
    return _CMAP_CHAPTER_RE.sub(r"\1章", text)


def strip_lone_hash_markers(text: str) -> str:
    """删除整行仅含「#」的 PDF 符号标记行，保留其下一行小标题正文。"""
    return _LONE_HASH_LINE_RE.sub("", text)


def _chapter_core(title: str) -> str:
    """去掉「第X章」编号前缀后的章节核心名。"""
    return SECTION_NUMBER_RES[0].sub("", title).strip()


def _toc_chapter_titles(pages: Mapping[int, str]) -> list[str]:
    """从目录页解析有序且去重的「第X章 标题」清单。"""
    titles: list[str] = []
    seen: set[str] = set()
    for page_no in sorted(pages):
        if not looks_like_toc_page(pages[page_no]):
            continue
        for _level, raw_title, _printed in _toc_lines_to_raw(pages[page_no]):
            title = raw_title.strip()
            if CHAPTER_LINE_RE.match(title) and title not in seen:
                seen.add(title)
                titles.append(title)
    return titles


def _build_from_running_headers(
    pages: Mapping[int, str], titles: list[str]
) -> str:
    """目录定章名、页眉标签定边界（真实模板正文无独立开章标题行）。"""
    cores = sorted(
        ((idx, _chapter_core(title)) for idx, title in enumerate(titles)),
        key=lambda item: len(item[1]),
        reverse=True,
    )
    groups: list[list[int]] = [[] for _ in titles]
    preamble: list[str] = []
    current = -1

    for page_no in sorted(pages):
        text = pages[page_no]
        header = next((line.strip() for line in text.splitlines() if line.strip()), "")
        matched = next(
            (idx for idx, core in cores if core and core in header and idx >= current),
            None,
        )
        if matched is not None:
            current = matched
            groups[current].append(page_no)
        elif current >= 0:
            groups[current].append(page_no)
        else:
            preamble.append(text)

    if current < 0:
        raise ValueError("目录解析到章节但正文页眉无法归属任何章节")

    sections: list[str] = []
    for idx, title in enumerate(titles):
        body_parts = list(preamble) if idx == 0 else []
        body_parts.extend(pages[page_no] for page_no in groups[idx])
        sections.append("# " + title + "\n\n" + "\n".join(body_parts).strip())
    return "\n\n".join(sections) + "\n"


def _looks_like_bare_title(line: str) -> bool:
    """裸「第X章」行的下一行是否像章节短标题（短、无句末标点、非编号/点线/章节行）。"""
    if len(line) > 25 or re.search(r"[。；！？?!：]", line):
        return False
    if re.search(r"[.．·]{3,}", line) or re.match(r"^\d+(?:\.\d+)*", line):
        return False
    return not (
        re.match(r"^[一二三四五六七八九十]+、", line) or bool(CHAPTER_LINE_RE.match(line))
    )


def _build_from_body_headings(pages: Mapping[int, str]) -> str:
    """回退策略：按正文行首「第X章」标题切分（适合简单文档与合成测试）。

    额外识别示范文本中两类非开章的「第X章」行：
    - 目录条目：裸章节号的下一行为点线引导行，跳过且不占章节序号；
    - 章目枚举：「章节行+标题行+另一章节行」背靠背清单（如招标文件构成），跳过且不占序号。
    裸章节号的正文开章把下一行短标题拼为「第X章 标题」并消费该标题行。
    """
    preamble: list[str] = []
    headings: list[str] = []
    bodies: list[list[str]] = []
    expected = 1
    toc_leader_re = re.compile(r"[.．·]{3,}")

    lines: list[str] = []
    for page_no in sorted(pages):
        for raw_line in pages[page_no].splitlines():
            line = raw_line.strip()
            if line:
                lines.append(line)

    i = 0
    while i < len(lines):
        line = lines[i]
        is_toc_line = bool(toc_leader_re.search(line))
        match = None if is_toc_line else CHAPTER_LINE_RE.match(line)
        if match:
            number = _chapter_number(line)
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            nxt2 = lines[i + 2] if i + 2 < len(lines) else ""
            is_toc_entry = match.group(2) is None and bool(toc_leader_re.search(nxt))
            # 背靠背枚举的延续：上一行是短标题、再上一行是章节行（覆盖枚举末项 nxt2 非章节的情况）
            prev_is_enum_pair = (
                i >= 2
                and bool(CHAPTER_LINE_RE.match(lines[i - 2]))
                and _looks_like_bare_title(lines[i - 1])
            )
            is_enumeration = (
                number == expected
                and _looks_like_bare_title(nxt)
                and (bool(CHAPTER_LINE_RE.match(nxt2)) or prev_is_enum_pair)
            )
            if is_toc_entry or is_enumeration:
                i += 1
                continue
            if number == expected:
                if match.group(2) is None and _looks_like_bare_title(nxt):
                    headings.append(f"{match.group(1)} {nxt}")
                    bodies.append([])
                    expected += 1
                    i += 2
                    continue
                headings.append(re.sub(r"\s+", " ", line))
                bodies.append([])
                expected += 1
                i += 1
                continue
            if number is not None and number < expected:
                # 页眉重复的当前/既往章节名：跳过标题行，正文保留
                i += 1
                continue
        if headings:
            bodies[-1].append(line)
        else:
            preamble.append(line)
        i += 1

    if not headings:
        raise ValueError("未在 PDF 文本中识别到任何「第X章」正文标题，无法归一章节")

    if preamble:
        bodies[0] = preamble + bodies[0]
    sections = [
        "# " + heading + "\n\n" + "\n".join(body)
        for heading, body in zip(headings, bodies)
    ]
    return "\n\n".join(sections) + "\n"


def build_chapter_markdown(pages: Mapping[int, str]) -> str:
    """把 ``{页码: 页面文本}`` 归一为 ``# 第X章 标题`` H1 章节 markdown。"""
    normalized = {
        page_no: strip_lone_hash_markers(normalize_cmap(text))
        for page_no, text in pages.items()
    }
    titles = _toc_chapter_titles(normalized)
    if titles:
        try:
            return _build_from_running_headers(normalized, titles)
        except ValueError:
            # 每页页眉不含章节核心名（如页眉统一为项目名）时，回退正文「第X章」标题切分
            return _build_from_body_headings(normalized)
    return _build_from_body_headings(normalized)


def extract_pages(pdf_path: Path) -> dict[int, str]:
    """用生产本地解析的页面清洗逻辑抽取非空页面文本（1 基页码）。"""
    import pymupdf

    pages: dict[int, str] = {}
    with pymupdf.open(pdf_path) as doc:
        for index in range(doc.page_count):
            text = _page_text(doc.load_page(index))
            if text:
                pages[index + 1] = text
    return pages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T-060 真实 PDF 章节归一（不脱敏）")
    parser.add_argument("--pdf", type=Path, required=True, help="真实招标 PDF（gitignored）")
    parser.add_argument("--out", type=Path, required=True, help="归一 markdown 输出（建议落 tmp_output）")
    args = parser.parse_args(argv)

    pages = extract_pages(args.pdf)
    markdown = build_chapter_markdown(pages)
    chapter_count = markdown.count("\n# 第") + (1 if markdown.startswith("# 第") else 0)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(markdown, encoding="utf-8")
    print(f"章节归一完成：{args.out}；非空页 {len(pages)}，章节数 {chapter_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
