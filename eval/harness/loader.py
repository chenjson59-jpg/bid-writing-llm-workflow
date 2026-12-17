"""Golden Data 加载器（T-020）。

职责：
- 读取 `eval/datasets/golden/<sample>/` 下的样本；
- 把手写招标 Markdown 还原为 `ParsedDocument`（与解析产物同构）；
- 提供按章节标题键控的脚本化 `ModelCaller`，全程零网络。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.parsing.models import ParsedDocument, Section, TocEntry

_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_BREADCRUMB_RE = re.compile(r"^章节：(.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class GoldenSample:
    """一份 Golden 样本：元信息、Markdown 输入与按章节键控的模型夹具。"""

    name: str
    root: Path
    meta: dict[str, Any]
    markdown: str
    fixtures: dict[str, list[dict[str, Any]]]


def load_sample(root: Path) -> GoldenSample:
    """加载单个样本目录，缺文件或 JSON 非法时抛出带样本名的明确错误。"""
    root = Path(root)
    try:
        meta = json.loads((root / "meta.json").read_text(encoding="utf-8"))
        markdown = (root / "tender.md").read_text(encoding="utf-8")
        fixtures = json.loads((root / "llm_fixtures.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Golden 样本 {root.name} 加载失败：{exc}") from exc
    if not isinstance(fixtures, dict):
        raise TypeError(f"Golden 样本 {root.name} 的 llm_fixtures.json 必须是对象")
    return GoldenSample(
        name=root.name,
        root=root,
        meta=meta,
        markdown=markdown,
        fixtures=fixtures,
    )


BUNDLE_DOCUMENT_FILES = (
    "meta.json",
    "tender.md",
    "llm_fixtures.json",
    "expected_extraction.json",
)
_BUNDLE_ROLES = frozenset(
    {"main_tender", "addendum", "boq", "drawings", "other"}
)
_REQUIRED_RELATION_LISTS = (
    "clause_overrides",
    "unchanged_controls",
    "additive_clauses",
    "independent_facts",
    "effective_view",
    "superseded_view",
)


@dataclass(frozen=True)
class GoldenBundle:
    """一个多文档 Golden bundle；documents 按 manifest 顺序排列。"""

    name: str
    root: Path
    manifest: dict[str, Any]
    documents: tuple[GoldenSample, ...]
    relations: dict[str, Any]


def _read_json_object(path: Path, description: str) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{description} {path.name} 加载失败：{exc}") from exc
    if not isinstance(raw, dict):
        raise TypeError(f"{description} {path.name} 顶层必须是 JSON 对象")
    return raw


def _safe_bundle_path(root: Path, raw: Any, field: str) -> Path:
    """把 manifest 相对路径限制在 bundle 根内，拒绝绝对路径与 .. 穿越。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"bundle manifest 的 {field} 必须是非空相对路径")
    relative = Path(raw)
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
        raise ValueError(f"bundle manifest 的 {field} 路径越界：{raw!r}")
    root_resolved = root.resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"bundle manifest 的 {field} 路径越界：{raw!r}") from exc
    return candidate


def _validate_sha256(
    doc_dir: Path,
    entry: dict[str, Any],
    files: list[str],
) -> None:
    hashes = entry.get("sha256")
    if not isinstance(hashes, dict):
        raise TypeError(f"bundle 文档 {doc_dir.name} 的 sha256 必须是对象")
    for name in ("tender.md", "expected_extraction.json"):
        if name not in hashes:
            raise ValueError(f"bundle 文档 {doc_dir.name} 的 sha256 缺少 {name}")
    for name, expected in hashes.items():
        if name not in files:
            raise ValueError(f"bundle 文档 {doc_dir.name} 的哈希包含未声明文件 {name}")
        if not isinstance(expected, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected
        ):
            raise ValueError(f"bundle 文档 {doc_dir.name} 的 {name} SHA-256 非法")
        actual = hashlib.sha256((doc_dir / name).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(
                f"bundle 文档 {doc_dir.name} 的 {name} 哈希不匹配："
                f"actual={actual} expected={expected}"
            )


def load_bundle(root: Path) -> GoldenBundle:
    """加载并校验多文档 bundle；proposal 标记与路径逃逸均不得进入评测。"""
    root = Path(root)
    label = f"Golden bundle {root.name}"
    manifest_path = root / "bundle.manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"{label} 缺少 bundle.manifest.json")
    if not (root / "provenance.md").is_file():
        raise ValueError(f"{label} 缺少 provenance.md")

    manifest = _read_json_object(manifest_path, label)
    if manifest.get("kind") != "multidoc_bundle_manifest":
        raise ValueError(f"{label} 的 kind 必须为 multidoc_bundle_manifest")
    if manifest.get("schema_version") != "golden/v1":
        raise ValueError(f"{label} 仅支持 schema_version=golden/v1")
    if manifest.get("status") != "frozen" or manifest.get(
        "consumed_by_inrepo_code"
    ) is not True:
        raise ValueError(f"{label} 必须是 frozen 且 consumed_by_inrepo_code=true")
    if manifest.get("synthetic") is not True:
        raise ValueError(f"{label} 必须显式声明 synthetic=true")
    bundle_id = str(manifest.get("bundle_id") or "").strip()
    if not bundle_id:
        raise ValueError(f"{label} 缺少 bundle_id")

    entries = manifest.get("documents")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{label} 的 documents 必须是非空数组")

    documents: list[GoldenSample] = []
    seen_doc_ids: set[str] = set()
    seen_dirs: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError(f"{label} 的 documents 元素必须是对象")
        doc_dir = _safe_bundle_path(root, entry.get("dir"), "documents[].dir")
        if not doc_dir.is_dir():
            raise ValueError(f"{label} 的文档目录不存在：{entry.get('dir')!r}")
        dir_key = str(doc_dir)
        if dir_key in seen_dirs:
            raise ValueError(f"{label} 的文档目录重复：{entry.get('dir')!r}")
        seen_dirs.add(dir_key)

        role = entry.get("bundle_role")
        if role not in _BUNDLE_ROLES:
            raise ValueError(f"{label} 的文档 {doc_dir.name} 角色非法：{role!r}")
        version = entry.get("version_index")
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ValueError(
                f"{label} 的文档 {doc_dir.name} version_index 必须为非负整数"
            )
        doc_id = str(entry.get("doc_id") or "").strip()
        if not doc_id or doc_id in seen_doc_ids:
            raise ValueError(f"{label} 的 doc_id 为空或重复：{doc_id!r}")
        seen_doc_ids.add(doc_id)

        files = entry.get("files")
        if not isinstance(files, list) or any(not isinstance(f, str) for f in files):
            raise ValueError(f"{label} 的文档 {doc_dir.name} files 必须是字符串数组")
        if len(files) != len(set(files)) or set(files) != set(BUNDLE_DOCUMENT_FILES):
            raise ValueError(
                f"{label} 的文档 {doc_dir.name} files 必须恰好为 "
                f"{list(BUNDLE_DOCUMENT_FILES)}"
            )
        expected_path = doc_dir / "expected_extraction.json"
        if not expected_path.is_file():
            raise ValueError(
                f"{label} 的文档 {doc_dir.name} 缺少 expected_extraction.json"
            )

        sample = load_sample(doc_dir)
        if sample.meta.get("doc_id") != doc_id:
            raise ValueError(
                f"{label} 文档 {doc_dir.name} 的 manifest/meta doc_id 不一致"
            )
        if sample.meta.get("bundle_id") != bundle_id:
            raise ValueError(f"{label} 文档 {doc_dir.name} 的 bundle_id 不一致")
        if sample.meta.get("bundle_role") != role:
            raise ValueError(f"{label} 文档 {doc_dir.name} 的 bundle_role 不一致")
        if sample.meta.get("version_index") != version:
            raise ValueError(f"{label} 文档 {doc_dir.name} 的 version_index 不一致")
        if sample.meta.get("synthetic") is not True:
            raise ValueError(f"{label} 文档 {doc_dir.name} 缺少 synthetic=true")
        _validate_sha256(doc_dir, entry, files)
        documents.append(sample)

    relations_path = _safe_bundle_path(
        root, manifest.get("relations_gold"), "relations_gold"
    )
    if not relations_path.is_file():
        raise ValueError(f"{label} 缺少关系 gold：{manifest.get('relations_gold')!r}")
    relations = _read_json_object(relations_path, label)
    if relations.get("kind") != "multidoc_relations_gold":
        raise ValueError(f"{label} 关系 gold 的 kind 非法")
    if relations.get("schema_version") != "golden/v1":
        raise ValueError(f"{label} 关系 gold 仅支持 schema_version=golden/v1")
    if relations.get("status") != "frozen" or relations.get(
        "consumed_by_inrepo_code"
    ) is not True:
        raise ValueError(f"{label} 关系 gold 必须为 frozen 且允许入库代码消费")
    if relations.get("bundle_id") != bundle_id:
        raise ValueError(f"{label} 关系 gold 与 manifest 的 bundle_id 不一致")
    for key in _REQUIRED_RELATION_LISTS:
        if not isinstance(relations.get(key), list):
            raise TypeError(f"{label} 关系 gold 的 {key} 必须是数组")
    expectations = relations.get("project_fact_expectations")
    if not isinstance(expectations, dict):
        raise TypeError(f"{label} 关系 gold 的 project_fact_expectations 必须是对象")

    return GoldenBundle(
        name=root.name,
        root=root,
        manifest=manifest,
        documents=tuple(documents),
        relations=relations,
    )


def load_all(datasets_dir: Path | None = None) -> list[GoldenSample | GoldenBundle]:
    """发现数据集目录下的单文档样本与 bundle，按目录名排序。"""
    datasets_dir = datasets_dir or Path(__file__).resolve().parents[1] / "datasets" / "golden"
    samples: list[GoldenSample | GoldenBundle] = []
    for child in sorted(datasets_dir.iterdir()):
        if not child.is_dir():
            continue
        has_meta = (child / "meta.json").is_file()
        has_manifest = (child / "bundle.manifest.json").is_file()
        if has_meta and has_manifest:
            raise ValueError(
                f"Golden 目录 {child.name} 不能同时包含 meta.json 与 bundle.manifest.json"
            )
        if has_manifest:
            samples.append(load_bundle(child))
        elif has_meta:
            samples.append(load_sample(child))
    if not samples:
        raise ValueError(f"未在 {datasets_dir} 发现任何 Golden 样本")
    return samples


def markdown_to_parsed_doc(markdown: str, meta: dict[str, Any]) -> ParsedDocument:
    """把 `# 第X章 标题` 一级标题切分为章节树，下级标题保留在章节正文中。

    只识别一级标题；生产侧 `chapter_indices` 同样要求标题匹配「第X章」，
    因此样本标题必须遵守该约定才能形成抽取单元。
    """
    headings = list(_H1_RE.finditer(markdown))
    if not headings:
        raise ValueError("tender.md 至少需要一个 '# 第X章 标题' 一级标题")

    toc: list[TocEntry] = []
    sections: list[Section] = []
    for index, match in enumerate(headings):
        title = match.group(1).strip()
        body_start = match.end()
        body_end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        body = markdown[body_start:body_end].strip()
        toc.append(TocEntry(level=1, title=title, page=1, page_end=1))
        sections.append(
            Section(
                index=index,
                level=1,
                number="",
                title=title,
                path=[],
                page_start=1,
                page_end=1,
                text=body,
            )
        )

    encoded = markdown.encode("utf-8")
    return ParsedDocument(
        doc_id=str(meta["doc_id"]),
        doc_type=str(meta.get("doc_type") or "tender_file"),
        parser=str(meta.get("parser") or "local"),
        source_name=str(meta.get("source_name") or "golden.pdf"),
        source_path="",
        source_sha256=hashlib.sha256(encoded).hexdigest(),
        source_bytes=len(encoded),
        pages=len(sections),
        toc=toc,
        sections=sections,
        images=[],
        warnings=[],
        artifacts_dir="",
        markdown_path="",
        images_dir="",
        parsed_at=str(meta.get("parsed_at") or "2026-01-01T00:00:00"),
        parser_meta={},
        markdown=markdown,
    )


class GoldenCaller:
    """脚本化 ModelCaller：按单元标题消费夹具队列，可表达重试与脏数据。

    夹具形如 `{"第X章 标题": [{"content": "...", "finish_reason": "stop",
    "json_mode_used": true}, ...]}`，每次调用弹出队首；标题无夹具或队列耗尽时
    抛出 KeyError，让数据集与 Markdown 漂移显式失败。
    """

    def __init__(self, fixtures: dict[str, list[dict[str, Any]]]) -> None:
        self._queues: dict[str, list[dict[str, Any]]] = {
            title: list(responses) for title, responses in fixtures.items()
        }

    @staticmethod
    def _title_of(messages: list[dict[str, str]]) -> str:
        user_content = messages[-1]["content"] if messages else ""
        match = _BREADCRUMB_RE.search(user_content)
        if not match:
            raise KeyError("无法从提示词解析章节标题，夹具键控失败")
        return match.group(1).strip()

    def generate(self, messages: list[dict[str, str]], json_mode: bool) -> dict[str, Any]:
        title = self._title_of(messages)
        queue = self._queues.get(title)
        if not queue:
            raise KeyError(f"Golden 夹具缺失或已耗尽：{title}")
        response = queue.pop(0)
        return dict(response)
