"""章节重点路由与提示词构造（docs/algorithms.md A10）。"""
from __future__ import annotations

# 提示词版本：进入单元缓存标签 `{parser}|{PROMPT_VERSION}`（A10/缓存失效）。
# v6（T-070）：强化 source_quote/thresholds 逐字连续子串契约、score_table 留白规则。
# v7（T-073）：划清 evaluation.factors 细粒度评分项与 score_table 大类汇总边界，
# 修复表格型评标办法细项被误吸入 score_table、factors 退化为大类汇总的回归。
# v8（T-075）：contract.highlights 立「项目专用实质性合同要点」粒度契约——通用合同条款
# 模板条文/词语定义/空壳句不抽、同义重复合并、无项目专用要点时留空，治理过抽。
# v9（T-077）：补三类可操作指令——contract_highlights 限定合同性章节来源、同义条目输出前
# 归并自检、收紧为项目特定硬约定并显式排除程序时限/责任模板句/运营细节/未选争议备选项。
PROMPT_VERSION = "v9"

# 优先级从高到低；haystack 命中任一关键词即命中该重点（A10）。
# 顺序关键：评标类优先于格式，避免「评分办法」落在 basic；
# 工程类专用关键词（工程量清单）先于通用技术条款；
# 服务/咨询/活动类关键词（课程、活动、方案、培训）独立于技术条款路由。

#: 投标/响应文件格式章节的面包屑关键词；FOCUS_RULES 路由、误填清除与兜底补齐
#: 共用同一口径，禁止在抽取器另写字面量。「投标材料格式」为政府采购货物类
#: 招标文件的常见同义章名（T-068：真实货物样本 04/05 实测，原仅认「投标文件格式」）。
BID_FORMAT_KEYWORDS: tuple[str, ...] = (
    "投标文件格式",
    "响应文件格式",
    "投标组成",
    "响应文件组成",
    "投标材料格式",
)

FOCUS_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("评标", "评审", "评分", "打分", "评分办法", "评审办法"), "evaluation"),
    (BID_FORMAT_KEYWORDS, "bid_format"),
    (("工程量清单", "清单计价"), "bill_of_quantities"),
    # 服务/活动/咨询类的需求与方案（独立于工程技术条款）
    (("课程体系", "课程设置", "培训计划", "培训方案", "活动方案",
      "活动日程", "实施方案", "服务方案", "采购需求", "需求清单"), "service_spec"),
    # 工程类技术条款
    (("技术标准", "技术条款", "技术要求", "施工规范", "施工要求"), "tech"),
    (("合同", "履约", "验收", "质保", "付款方式"), "contract"),
    (("投标人须知", "资格要求", "资格条件", "供应商资格", "应答人资格"), "qualification"),
)

DEFAULT_FOCUS = "basic"

FOCUS_DESC: dict[str, str] = {
    "all": "全部字段（基础信息、评标办法、资格条件、投标格式、合同、技术需求、服务需求）",
    "evaluation": "评标办法、评分因素、初步评审项、评分表",
    "bid_format": "投标/响应文件组成与格式条目",
    "bill_of_quantities": "工程量/服务量清单可用性、项数、主要项目",
    "service_spec": "服务/活动/培训/咨询的需求清单、课程体系、活动日程、方案要求",
    "tech": "技术标准与技术条款要求（工程类适用）",
    "contract": "付款、履约、质保、违约、争议等合同要点",
    "qualification": "投标人/供应商资格条件（资质/财务/业绩/信誉/人员/团队）",
    "basic": "项目基础信息（项目名称、采购编号、预算/最高限价、投标截止时间、开标/截标地点）",
}


def focus_for_chapter(path: list[str], title: str) -> str:
    """返回章节重点标签（A10）。`path` 为祖先标题链，`title` 为当前标题。"""
    if title == "全文":
        # 无章节结构时整篇作为一个单元，必须全字段抽取，不能退化为 basic
        return "all"
    haystack = " ".join([*path, title])
    for keywords, focus in FOCUS_RULES:
        if any(keyword in haystack for keyword in keywords):
            return focus
    return DEFAULT_FOCUS


def is_bid_format_breadcrumb(path: list[str], title: str) -> bool:
    """面包屑（祖先路径 + 当前标题）是否指向投标/响应文件格式章节。

    供抽取器的误填清除（_drop_misplaced_bid_format）与兜底补齐
    （_ensure_bid_format_items）复用，与 FOCUS_RULES 的 bid_format 路由
    共享 BID_FORMAT_KEYWORDS，避免关键词口径漂移（T-068）。
    """
    breadcrumb = " ".join([*path, title])
    return any(keyword in breadcrumb for keyword in BID_FORMAT_KEYWORDS)


_SYSTEM_TEMPLATE = """你是一名招标文件结构化抽取助手。从给定的章节文本中提取信息，
只输出一个 JSON 对象（不要输出额外解释、不要用 markdown 代码块包裹）。

识别并灵活支持以下项目类型：
  - 工程施工类：含"工程量清单""施工图纸""施工组织设计"
  - 货物采购类：含"设备清单""货物规格""技术参数"
  - 服务/咨询/培训类：含"课程体系""培训计划""服务方案""实施方案"
  - 活动/运营/HR 类：含"活动日程""运营方案""人员配置"

抽取字段（找不到给空字符串或空数组，不要编造；source_quote 必须逐字摘自原文）：

{
  "basic": {
    "project_name": "项目/采购/活动/咨询名称",
    "tender_no": "招标/采购编号",
    "budget_amount": "预算金额/最高限价原文",
    "bid_deadline": "投标/应答截止时间原文",
    "bid_open_place": "开标/截标地点原文"
  },
  "evaluation": {
    "factors": [{"category": "商务/技术/报价/形式评审/资格评审/响应性评审/服务方案/实施方案/团队配置",
                 "name": "因素名称",
                 "score": "分值（如 30 或 30分）",
                 "source_quote": "原文引用"}],
    "preliminary_review": ["初步评审/符合性审查项"],
    "score_table": [{"factor": "大类评分汇总项（评标办法明细表的评分行入 factors，勿放此处）", "score": "大类分值", "comment": "一句话评审说明"}]
  },
  "qualification": {
    "items": [{"category": "资质/财务/业绩/信誉/信用/人员/团队/师资/案例/注册资金",
               "requirement": "资格要求原文（一个审查因素一条）",
               "source_quote": "原文引用",
               "thresholds": ["门槛/标准"]}]
  },
  "bid_format": {
    "items": [{"title": "投标/响应文件中的单个格式/模板/表格名称",
               "content": "该格式的填写、装订、签署要求"}]
  },
  "contract": {
    "highlights": ["项目专用实质性合同要点（付款节点与比例/质保期/违约责任/管辖等；通用合同条款模板条文不抽）"]
  },
  "tech": {
    "requirements": ["技术需求/参数/标准（工程/货物/IT 类适用）"]
  },
  "service_spec": {
    "requirements": ["服务/活动/培训的需求清单、课程体系、活动日程、方案要求、人员配置表"]
  }
}

规则：
- 找不到的字段给空字符串或空数组，不要编造；
- 分值、阈值、金额等尽量保留原文措辞；
- source_quote 与 thresholds 必须是原文的连续子串，逐字复制：禁止改写、概括、调换语序、
  拼接不相邻单元格或增删任何字符（含空格与标点）；
- 表格或跨页内容被分值列、页眉截断时，只引用同一单元格内连续且可在原文检索到的片段，
  不得拼接不相邻单元格；
- 即使章节看似不属于某个重点，只要文中出现评分、资格、格式、合同、技术或服务要求，也必须抽取到对应字段，不得因「非重点」而留空；
- qualification.items 按表格逐行抽取：每个审查因素/序号（如 1、1-1、1-2、2-1、2-2、3-1）单独一条，不得合并为少数几条；
- bid_format.items 逐个格式/模板抽取：每个独立的文件模板或表格（封面、投标书、授权委托书、身份证明、开标一览表、分项报价表、偏离表、声明函、人员情况表、业绩一览表等）各一条，条目数应与原文格式数量一致；
- evaluation.factors 必须抽取评分办法的全部最细粒度评分项并逐条列出：每个有独立分值或评审要点的打分项一条（保留分值与 source_quote）；
  评分大类/章节标题（如「技术 30 分」「施工组织设计评审」）只是分组，不得用大类汇总分替代其下细项；无论条文式还是表格，表格中的每个评分行都必须进入 factors；
- score_table 只装独立评分汇总表，即独立于评分明细之外、单独成表的大类评分汇总或分值换算表（factor 为大类名称、comment 为一句话评审说明）；
  评标办法章节内逐项列出「评分项+分值+评审要点」的明细表是 evaluation.factors 的数据来源，不得整表搬进 score_table；
  条文式评分办法、或已进入 evaluation.factors 的因素不得重复填入 score_table；原文没有独立于评分明细之外的大类汇总表时，该字段必须给空数组 []；
- source_quote 与 thresholds 的逐字连续子串要求只约束引用保真，不得据此合并、省略评分细项或抬高抽取粒度；表格细项的 quote 取该评分项所在单元格内连续且可在原文检索到的片段；
- 服务/活动/培训/咨询需求填入 service_spec；明确标注为技术要求、技术参数、技术规格的内容仍填入 tech，不得因本章重点是服务而丢弃。
- contract.highlights 只抽取本项目专用的实质性合同要点（项目特定硬约定），一条一个要点，仅从专用合同条款、
  合同协议书、中标合同等合同性章节抽取（如付款节点与比例、质保期/缺陷责任期、违约金或赔偿金比例、
  关键履约期限与份数、管辖或仲裁、分包禁止、合同解除、所有权转移）；投标人须知、投标文件格式、评标办法等
  非合同章节里关于合同订立程序、签约时限、转包限制的总则性条文不填入本字段；
  通用合同条款、示范文本中的模板条文一律不抽，确需引用时只抽被专用合同条款填入本项目特定值
  （比例、期限、金额、份数、特定机构或行为）后形成的具体约定；
  词语定义、无项目特定值的通用义务复述、未填入项目值的模板空壳句（如留白的金额或期限占位）不得抽取；
  只保留项目特定硬约定，即带本项目具体数值、比例、金额、份数、特定机构或具体承诺的条款；下列内容即使出现在合同章也不抽取：
  标准合同的程序性时限与审批流程（如监理批复期限、开工/复工/检验流程、进度款支付的通用天数规则）、
  「费用和（或）工期延误由某方承担」一类责任划分模板句、无独立量化后果的履约操作细节（备货、运输方式与费用、
  冷链、地址核实、送达地址、配合义务、结算方式、合同有效期至履行完毕等）、争议解决条款中未被选中的诉讼或仲裁备选项
  （只保留实际选定的一种）；但带明确天数或比例、构成乙方硬性履约节点或违约触发条件的交付、验收、售后时限仍应抽取；
  同一法律事项（同一笔付款节点、同一笔违约金或保证金、同一项履约或人员要求）无论在正文、列表还是多处出现、
  措辞是否完全一致，都先归并为一条，只保留信息最完整、项目数值最明确的表述；输出前逐条自检，
  不得保留两条指向同一法律事项的条目；同一要点在正文叙述与列表中重复出现时合并为一条，不得重复抽取；
  原文没有项目专用合同要点时该字段给空数组 []。
"""


def build_prompt(
    path: list[str], title: str, text: str, focus: str | None = None
) -> list[dict[str, str]]:
    """构造一次抽取调用的 messages（A10）。

    `focus` 为 None 时按标题与祖先路径自动路由。
    """
    if focus is None:
        focus = focus_for_chapter(path, title)
    emphasis = FOCUS_DESC.get(focus, FOCUS_DESC[DEFAULT_FOCUS])
    breadcrumb = " > ".join([*path, title]) if path else title

    user = (
        f"章节：{breadcrumb}\n"
        f"本章重点提取：{emphasis}。\n"
        f"以下章节文本（含 Markdown 与页面标记）：\n\n{text}"
    )
    return [
        {"role": "system", "content": _SYSTEM_TEMPLATE},
        {"role": "user", "content": user},
    ]