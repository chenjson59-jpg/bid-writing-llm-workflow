"""T-060 真实招标文件确定性脱敏引擎（零网络纯函数）。

设计口径（任务卡 T-060、规格 docs/specs/2026-12-06-t060-*）：
- 显式实体字典处理正则不可靠的原值（单位名、地址、项目编号等），按文本首次
  出现顺序分配稳定假名，同一原值全程同一假名，长串优先于其子串；
- 内置规则处理电话/邮箱/身份证/银行账号/联系人/万元金额，评分分值（「30 分」）
  不在金额规则内，保持原文；
- 假名统一「【类别+序号】」形态，不含数字串/邮箱特征，单趟替换避免二次命中；
- 输出脱敏文本、可逆查映射清单与计数，重复运行结果完全一致。
"""
from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

# 实体字典类别 -> 假名标签
ENTITY_LABELS: dict[str, str] = {
    "org": "单位",
    "address": "地址",
    "project_no": "编号",
    "bank_name": "开户行",
}

# 规则类别 -> 假名标签
RULE_LABELS: dict[str, str] = {
    "phone": "电话",
    "email": "邮箱",
    "id_card": "证件",
    "bank_card": "账号",
    "person": "联系人",
    "money": "金额",
}

_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_LANDLINE_RE = re.compile(r"(?<!\d)0\d{2,3}-?\d{7,8}(?!\d)")
_400_RE = re.compile(r"(?<!\d)400-?\d{3}-?\d{4}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+")
_ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_BANK_CARD_RE = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
_MONEY_RE = re.compile(r"(?<!\d)(\d[\d,]*(?:\.\d+)?)(\s*万元)")
def _spaced_label(label: str) -> str:
    """标签字符间允许 PDF 抽取产生的水平空白（如「联  系  人」），不允许跨行。"""
    return r"[ \t]*".join(re.escape(ch) for ch in label)


_CONTACT_LABELS = ("项目联系人", "项目负责人", "联系人", "负责人", "联系方式")
# 姓名后直接接下一字段标签时截断（如「周满堂联系电话：」不得吞成「周满堂联」）
_CONTACT_FIELD_SUFFIX_RE = re.compile(
    r"联[ \t]*系[ \t]*(?:电[ \t]*话|方[ \t]*式|人)|电[ \t]*话|邮[ \t]*箱|地[ \t]*址|传[ \t]*真|网[ \t]*址|开[ \t]*户|账[ \t]*号|单[ \t]*位|公[ \t]*司|名[ \t]*称|部[ \t]*门"
)
# 标签后顿号/逗号枚举的多个人名（如「项目联系人：何江敏、周满堂」）；不跨行，空字段不匹配
_CONTACT_NAME_PART = r"(?:(?!联[ \t]*系[ \t]*(?:电[ \t]*话|方[ \t]*式|人)|电[ \t]*话|邮[ \t]*箱|地[ \t]*址|传[ \t]*真|网[ \t]*址|开[ \t]*户|账[ \t]*号|单[ \t]*位|公[ \t]*司|名[ \t]*称|部[ \t]*门)[\u4e00-\u9fa5]){2,4}"
_CONTACT_ENUM_RE = re.compile(
    r"(?:"
    + "|".join(_spaced_label(name) for name in _CONTACT_LABELS)
    + r")[姓名]{0,2}[：:][ \t]*"
    r"(" + _CONTACT_NAME_PART + r"(?:[、，,][ \t]*" + _CONTACT_NAME_PART + r")*)"
)
# 电话类标签后无区号的 7-8 位座机（如「监督电话（如有）： 69057236」）；无标签裸数字不捕
_LABEL_BARE_PHONE_RE = re.compile(
    r"((?:监督电话|联系电话|联系方式|电[ \t]*话)[^。\n：:]{0,10}[：:][ \t]*)(?<!\d)(\d{7,8})(?!\d)"
)
# 预算类标签后以「元」计价的金额（如「最高投标限价…3333709.29 元」）；售价/人均标准等不捕
_LABEL_YUAN_RE = re.compile(
    r"(?:最高投标限价|投标限价|限价|估算价|预算(?:金额)?|人民币)[^。\n]{0,20}?"
    r"(\d[\d,]*(?:\.\d+)?)\s*元"
)
# 空模板字段常出现「联系人：/地址：/电话：」等标签，不得误判为人名
_NAME_STOPWORDS = frozenset(
    {"地址", "电话", "邮箱", "姓名", "名称", "邮编", "传真", "联系人", "单位", "公司"}
)

# 单趟规则匹配：身份证/银行账号优先于电话，邮箱独立；金额另走独立替换趟并保留「万元」后缀
_RULE_PATTERN = re.compile(
    "|".join(
        [
            f"(?P<email>{_EMAIL_RE.pattern})",
            f"(?P<id_card>{_ID_CARD_RE.pattern})",
            f"(?P<bank_card>{_BANK_CARD_RE.pattern})",
            f"(?P<phone_400>{_400_RE.pattern})",
            f"(?P<phone_mobile>{_MOBILE_RE.pattern})",
            f"(?P<phone_landline>{_LANDLINE_RE.pattern})",
        ]
    )
)


def _index_letter(index: int) -> str:
    """0→A、25→Z、26→AA。"""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


@dataclass
class DesensitizeResult:
    """脱敏结果：text 为脱敏文本，mapping 为类别→原值→假名，counts 为各类别去重计数。"""

    text: str
    mapping: dict[str, dict[str, str]] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    def pseudonym(self, category: str, original: str) -> str:
        """按类别内首次出现顺序分配/取回稳定假名。"""
        bucket = self.mapping.setdefault(category, {})
        existing = bucket.get(original)
        if existing is not None:
            return existing
        label = ENTITY_LABELS.get(category) or RULE_LABELS.get(category) or category
        code = f"【{label}{_index_letter(len(bucket))}】"
        bucket[original] = code
        return code

    def refresh_counts(self) -> None:
        self.counts = {category: len(values) for category, values in self.mapping.items() if values}


def _replace_entities(text: str, entities: Mapping[str, list[str]], result: DesensitizeResult) -> str:
    literals: list[tuple[str, str]] = []
    for category, values in entities.items():
        if category not in ENTITY_LABELS:
            raise ValueError(f"未知实体类别：{category}；允许 {sorted(ENTITY_LABELS)}")
        for value in values:
            value = str(value).strip()
            if value:
                literals.append((category, value))
    if not literals:
        return text
    # 长字面量优先，避免短子串先替换破坏长串
    literals.sort(key=lambda item: len(item[1]), reverse=True)
    pattern = re.compile("|".join(re.escape(value) for _, value in literals))
    category_of = {value: category for category, value in literals}

    def _sub(match: re.Match[str]) -> str:
        return result.pseudonym(category_of[match.group(0)], match.group(0))

    return pattern.sub(_sub, text)


def _replace_persons(text: str, result: DesensitizeResult) -> str:
    # 按文本首次出现顺序去重（含顿号枚举人名）：dict 插入序确定性，避免 PYTHONHASHSEED 漂移
    ordered_names: dict[str, int] = {}
    for match in _CONTACT_ENUM_RE.finditer(text):
        for raw_name in re.split(r"[、，,][ 	]*", match.group(1)):
            name = raw_name.strip()
            suffix = _CONTACT_FIELD_SUFFIX_RE.search(name)
            if suffix:
                name = name[: suffix.start()]
            if len(name) >= 2 and name not in _NAME_STOPWORDS and name not in ordered_names:
                ordered_names[name] = len(ordered_names)
    if not ordered_names:
        return text
    # 假名按文本首次出现顺序登记，保证同值同码且跨进程稳定
    for name in ordered_names:
        result.pseudonym("person", name)
    # 替换串长名优先，避免短名子串先替换；同长度按首次出现次序
    ordered = sorted(ordered_names, key=lambda item: (-len(item), ordered_names[item]))
    name_pattern = re.compile("|".join(re.escape(name) for name in ordered))
    return name_pattern.sub(lambda m: result.mapping["person"][m.group(0)], text)


def _replace_rules(text: str, result: DesensitizeResult) -> str:
    def _sub(match: re.Match[str]) -> str:
        groups = match.groupdict()
        if groups.get("email"):
            return result.pseudonym("email", groups["email"])
        if groups.get("id_card"):
            return result.pseudonym("id_card", groups["id_card"])
        if groups.get("bank_card"):
            return result.pseudonym("bank_card", groups["bank_card"])
        if groups.get("phone_400"):
            return result.pseudonym("phone", groups["phone_400"])
        if groups.get("phone_mobile"):
            return result.pseudonym("phone", groups["phone_mobile"])
        if groups.get("phone_landline"):
            return result.pseudonym("phone", groups["phone_landline"])
        raise RuntimeError("规则匹配出现未分派分组")  # pragma: no cover - 防御性

    masked = _RULE_PATTERN.sub(_sub, text)

    def _bare_phone_sub(bare_match: re.Match[str]) -> str:
        return bare_match.group(1) + result.pseudonym("phone", bare_match.group(2))

    masked = _LABEL_BARE_PHONE_RE.sub(_bare_phone_sub, masked)

    def _money_sub(money_match: re.Match[str]) -> str:
        number, suffix = money_match.group(1), money_match.group(2)
        return result.pseudonym("money", number) + suffix

    masked = _MONEY_RE.sub(_money_sub, masked)

    def _yuan_sub(yuan_match: re.Match[str]) -> str:
        number = yuan_match.group(1)
        return yuan_match.group(0).replace(number, result.pseudonym("money", number), 1)

    return _LABEL_YUAN_RE.sub(_yuan_sub, masked)


def desensitize(text: str, entities: Mapping[str, list[str]] | None = None) -> DesensitizeResult:
    """对单份招标 markdown 执行确定性脱敏。

    entities 形如 ``{"org": ["中央财经大学"], "project_no": ["GC-HGX261607"]}``；
    处理顺序：显式实体 → 联系人姓名 → 内置规则，单趟替换保证假名不被二次命中。
    """
    result = DesensitizeResult(text="")
    if not text:
        return result
    masked = _replace_entities(text, entities or {}, result)
    masked = _replace_persons(masked, result)
    masked = _replace_rules(masked, result)
    result.text = masked
    result.refresh_counts()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T-060 真实招标文件确定性脱敏")
    parser.add_argument("--input", type=Path, required=True, help="待脱敏 markdown")
    parser.add_argument("--entities", type=Path, default=None, help="实体字典 JSON（类别→原值列表）")
    parser.add_argument("--out", type=Path, required=True, help="脱敏后 markdown 输出")
    parser.add_argument("--mapping", type=Path, required=True, help="映射清单 JSON 输出（gitignored）")
    args = parser.parse_args(argv)

    entities = json.loads(args.entities.read_text(encoding="utf-8")) if args.entities else {}
    result = desensitize(args.input.read_text(encoding="utf-8"), entities=entities)
    args.out.write_text(result.text, encoding="utf-8")
    args.mapping.write_text(
        json.dumps({"mapping": result.mapping, "counts": result.counts}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"脱敏完成：{args.out}；类别计数 {result.counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
