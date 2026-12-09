# 规格：事实冲突消解策略——确定性优先级与人工占位的消费侧规则（T-105）

> 状态：**已拍板，进入实现**。2026-12-09 用户回复「按推荐执行」，Q1–Q5 全部确认
> 推荐项，决策记录见 §13。此前为「设计先行」草案，按任务合同停止条件 #1 停在规格
> 阶段；拍板后按 §11 TDD 计划先红后绿实现。

## 1. 背景与目标

T-102（PR #52）交付的 `build_project_fact_ledger()` 对同 `fact_type` 异值事实只产出
`FactConflict` 标记、不做裁决，事实本身全部保留；`rules.check_fact_consistency()`
对冲突事实的口径是「任一匹配即通过」（由
`test_any_matching_fact_among_conflicts_passes` 锁定）。这带来两类风险：

1. 冲突值被写作链路静默择一进入标书正文，无留痕、无人工介入点；
2. 伪冲突（扫描误拼、简称差异）缺少确定性收口，人工无法在产物中直接看到候选。

本卡目标：在**消费侧**增加一个零 LLM、零 IO、零网络的确定性消解层，对每个
`FactConflict` 输出「可解释的自动裁决」或「显式人工占位 + warning」，并保证候选不丢失、
相同输入结果稳定。强约束事实禁止模型自动裁决（AGENTS.md §5.1），本规格不引入任何
模型判断。

## 2. 现状核查（设计约束，均已对代码核实）

1. `FactConflict` 形状为 `(fact_type, values, units, sources)`，**不含**
   `confidence`、`reviewed`、`version_index`；裁决所需信号必须从
   `ledger.by_type(fact_type)` 的 `Fact` 列表上取。
2. `FactSource` 形状为 `(doc_id, bundle_role, location)`，同样不含
   `version_index`；`version_index` 只存在于入参 `SourcedTender`，`FactLedger`
   产物层不可达。因此只消费 `FactLedger` 的纯函数**无法按文档版本号裁决**；若要使用
   该信号必须扩函数签名、额外传入 `doc_id → version_index` 映射。
3. 置信度只有两级：扁平结构化字段 `basic.*` 为 `1.0`
   （`build_fact_ledger()` 中 budget/project_name/tender_no 三处赋值），文本正则扫描
   为 `0.8`（`_add_text_facts()` 与 `_add_duration_facts()` 内硬编码）。
4. `Fact.reviewed` 全仓没有任何 `True` 置位路径（全仓 grep 零命中），首版若启用该
   信号等于摆设规则，不得纳入裁决矩阵。
5. 进入 `conflicts` 之前，T-101/T-102 已用 `EffectiveView.superseded` 过滤被补遗
   取代的 `basic.*` 旧值（仅 `basic.*` 且有 clause_key 映射的三类）。即**残余冲突
   本身就是缺少条款级覆盖证据的冲突**，对它们再按角色/版本自动择一属于无证据猜测。
6. 数值规范化口径：金额 `Fact.value` 是 `Decimal` 量化到 `0.01` 的「元」字符串、
   `unit` 恒为 `元`；工期 `unit ∈ {天, 工作日, 月}`，跨单位族不做含业务假设的换算
   （facts/rules 既有口径）；字符串类（项目名称/编号）`unit=""`。
7. 占位符正则 `schema.PLACEHOLDER_RE = r"【待填写[^】]*】"`；T-039 回填工作台
   （`sections.fill_placeholders()`）对 marker 做 `fullmatch` 校验；
   `rules.check_fact_consistency()` 对匹配文本含 `【待填写` 的条目 `continue`
   跳过。因此合规 marker 天然兼容既有占位符统计、回填与规则跳过逻辑。
8. `FactLedger.to_dict()/from_dict()` 是带测试的公开序列化契约（T-102 规格 §5），
   本卡不得改变其字典形状；旧产物反序列化得到的 ledger 必须能直接被消解函数消费。
9. T-104 已将项目级 ledger 接入四条写作链路，其规格 §2.2 明确「不做冲突消解
   （T-105）」，本卡是该预留项的承接。

## 3. 范围

### 3.1 做

1. 本规格：策略矩阵、优先级规则、占位格式、示例、边界与验收口径；
2. 确定性消解纯函数与结果值对象（放置位置见 §6、Q3）；
3. 全离线单测，先红后绿（§11）；
4. 库层交付。本卡**不接** workflow/assembly/graph 等生产链路（理由见 §9、Q5）。

### 3.2 不做

- 不改 T-102 的冲突检测、facts 全保留策略与 `to_dict/from_dict` 契约；
- 不接 HTTP API、DB、前端，不改配置与依赖；
- 不跑真实模型/网络，不触 eval golden（任何基线漂移按 AGENTS.md §4.5 停并升级）；
- 不 commit/push/PR（无授权）；不启用 `reviewed`、`version_index`、`bundle_role`
  择一信号（理由见 §4.3）。

## 4. 候选策略与权衡

### 4.1 方案 a：全量人工占位（不自动择一）

任何 `FactConflict` 一律生成带全部候选的 `【待填写】` marker 与 warning。

- 优点：零误裁风险，冲突必有人工介入；实现最简单。
- 缺点：对「结构化字段 1.0 vs 文本扫描 0.8」这类有明确来源质量级差的场景也强制人工，
  补遗/主文件间的低质扫描噪声会抬高人工成本；与 T-101 已有的 superseded 自动收口
  相比，口径偏保守但不矛盾。

### 4.2 方案 b：确定性优先级矩阵 + 无法裁决回落占位（任务卡原始候选）

按 `version_index`、置信度、角色等信号排序自动择一，平局回落占位。

- 优点：人工成本最低。
- 硬性约束：`version_index` 在产物层不可达（§2.2），按版本裁决必须扩签名并把
  `SourcedTender` 上下文一路带到消费侧；而条款级版本覆盖已由 superseded 处理
  （§2.5），对残余冲突再按版本/角色择一没有条款证据支撑，误裁风险直接落到标书
  强约束数字上。

### 4.3 推荐：b 的严格子集——仅「置信度级差」可裁决，其余全部回落占位（待 Q1/Q2 拍板）

保留自动裁决，但首版只开放**唯一有现成数据语义支撑**的级差信号：

- **R1（可裁决）**：同一 `fact_type` 候选按 `(value, unit)` 归并后，置信度去重恰好
  两级、最高级为 `1.0` 且该级只有一个异值候选 → 选该候选，`decision="resolved"`、
  `reason="confidence_tier"`，同时输出带依据的 warning（留痕、可人工复核）。
- **R0（回落占位）**：其余一切冲突 → `decision="placeholder"`，生成 marker 与
  warning，候选全部保留。具体含：同级异值（1.0 vs 1.0 或 0.8 vs 0.8）、最高级存在
  多个异值、三个及以上候选无级差、工期跨单位族。

明确**不启用**的信号及依据：

| 信号 | 不启用原因 |
| --- | --- |
| `version_index` | 产物层不可达（§2.2）；条款级覆盖已由 superseded 收口（§2.5） |
| `reviewed` | 无任何 `True` 置位路径（§2.4），启用即摆设；未来置位路径落地后可另卡扩展 |
| `bundle_role` 角色择一 | boq/drawings/other 是独立检索角色，无自动覆盖 main/addendum 的业务授权 |
| LLM 裁决 | AGENTS.md §5.1 明令禁止模型自动决定强约束事实 |

## 5. 推荐策略矩阵（Q1/Q2 已拍板）

消解流程对 `ledger.conflicts` 逐条执行（输入顺序不影响结果，见 §8）：

1. 取 `ledger.by_type(fact_type)` 全部 `Fact` 作为候选；
2. 工期类若候选规范单位跨多个单位族（天/工作日/月中 ≥2 族）→ 直接 R0
   （`reason="cross_unit_family"`），不跨族换算；
3. 候选按 `(value, unit)` 归并，每个值取该值下最高 `confidence`；
4. 满足 R1 条件 → 裁决；否则 R0（同级平局 `reason="tied_confidence"`）。

| 事实类型 | 比较口径 | R1 自动裁决条件 | R0 回落占位条件 |
| --- | --- | --- | --- |
| 金额 budget/deposit | `Decimal` 元值，量化 0.01，禁止 float 直比 | 唯一 1.0 候选、其余 ≤0.8（Q2 可关闭） | 同级异值、最高级多值、多候选无级差 |
| 工期 duration/validity | 同单位族内 `Decimal` 数值比较 | 同族内唯一 1.0 候选、其余 ≤0.8 | 跨单位族；同族同级异值、最高级多值 |
| 字符串 project_name/tender_no | 精确值归并（简称容忍只在 rules 消费侧，消解层不判等） | 唯一 1.0 候选、其余 ≤0.8 | 同级异值、最高级多值 |

注意：消解层不做简称/别名判断。`rules._text_matches()` 的 60% 简称容忍属于规则校验
口径；消解层只按 `(value, unit)` 精确归并，避免把两个不同字符串擅自合并。

### 5.1 当前数据来源下的裁决可达性（影响 Q1/Q2 判断）

`build_fact_ledger()` 的 `basic.*` 1.0 级字段只有 `budget_amount`、`project_name`、
`tender_no` 三个；`deposit`、`duration`、`validity` 没有结构化字段来源，候选全部是
0.8 文本扫描事实。因此在当前代码下：

- R1 自动裁决**只可能**在 budget、project_name、tender_no 三类冲突上触发；
- deposit/duration/validity 的任何冲突必然同级（0.8 vs 0.8），一律走 R0 占位，
  Q2 的金额开关实际只影响 budget（deposit 无论如何都回落占位）；
- 矩阵保留六类的完整 R1 条件，是为未来新增结构化来源时规则无需改写；本卡不新增
  任何 fact 来源。

## 6. 模块放置与输出契约（Q3 已拍板：新建独立模块，写集扩边）

推荐新增独立小模块 `src/bid_writer/conflict_resolution.py` 与测试
`tests/test_conflict_resolution.py`：`facts.py` 已 599 行且职责为构建/合并/序列化，
消解是独立的消费侧策略层，新模块对 T-102 代码零侵入，回滚只需删文件。该方案超出
任务卡「涉及文件」清单，需用户拍板扩边；备选是在 `facts.py`/`tests/test_facts.py`
内纯加法追加（不扩边，但模块职责变重）。

拟议公开形状（纯加法、frozen 值对象、零 IO）：

```python
DECISION_RESOLVED = "resolved"
DECISION_PLACEHOLDER = "placeholder"
REASON_CONFIDENCE_TIER = "confidence_tier"
REASON_TIED_CONFIDENCE = "tied_confidence"
REASON_CROSS_UNIT_FAMILY = "cross_unit_family"
FACT_CONFLICT_WARNING_PREFIX = "事实冲突消解："

@dataclass(frozen=True)
class ConflictCandidate:
    fact_type: str
    label: str
    value: str
    unit: str
    confidence: float
    locations: tuple[str, ...]   # 取 Fact.sources 的 location 并集，确定性排序

@dataclass(frozen=True)
class ResolutionEntry:
    fact_type: str
    decision: str                # resolved / placeholder
    reason: str                  # 上表三个枚举之一
    selected: ConflictCandidate | None
    candidates: tuple[ConflictCandidate, ...]
    placeholder: str | None      # 仅 placeholder 非空，格式见 §7
    warning: str

@dataclass(frozen=True)
class ConflictResolution:
    entries: tuple[ResolutionEntry, ...]
    def to_dict(self) -> dict[str, Any]: ...
    @classmethod
    def from_dict(cls, raw: Any) -> "ConflictResolution": ...

def resolve_conflicts(ledger: FactLedger) -> ConflictResolution: ...
```

契约约束：

- 空 ledger、无冲突 ledger 返回空 `entries`，不抛异常；
- 不修改入参 `ledger` 及其 `Fact` 对象；候选以快照值对象承载，不持有可变 `Fact` 引用；
- `to_dict/from_dict` 一次性定好形状并带往返测试；本卡不新增落盘文件，接线方式由
  后续卡决定；
- 不改 `FactLedger`/`FactConflict`/`Fact` 的任何字段与序列化形状。

## 7. 人工占位格式（Q4 已拍板）

```text
【待填写：<label>（候选：<值1><单位1>、<值2><单位2>）】
```

- 示例：`【待填写：工期（候选：180天、200天）】`；字符串类 `unit` 为空时不拼单位，
  如 `【待填写：项目名称（候选：甲项目、乙项目）】`；
- 必须通过 `schema.PLACEHOLDER_RE.fullmatch`，从而被 T-039 回填工作台直接识别与替换，
  并被 `extract_placeholders()` 统计、被 `check_fact_consistency()` 既有跳过逻辑放行；
- `label` 取候选首现 `Fact.label`；候选按 §8 确定性排序后拼接；
- 字符防护：候选值内出现的 `、` 替换为 `，`、`】` 替换为 `]`（数字类不会触发，
  主要防护项目名称等自由文本），由单测固化；marker 内保证不出现 `】` 之外的结构破坏。

## 8. 确定性要求

- `entries` 顺序跟随 `ledger.conflicts`（构建侧已按 `FACT_TYPES` 固定序输出）；
- 每个 entry 的候选按 `(value, unit)` 字典序排列，`locations` 排序去重；
- 两条仅文档输入顺序不同、但语义相同的 ledger，`resolve_conflicts()` 结果
  `to_dict()` 完全相等（验收标准 1 的乱序稳定性）。

## 9. 消费侧适配结论（Q5 已拍板：本卡不接线）

- `rules.py`：**零改动**。占位 marker 已被既有 `【待填写` 跳过逻辑覆盖；
  「任一匹配即通过」口径有现成测试锁定，本卡不弱化、不改写；
- `assembly.py` / `workflow.py` / `graph.py`：把 `ConflictResolution` 注入 Writer
  上下文、报告或任务 warning 属于管线行为变化，爆炸半径覆盖四条写作链路与
  writing_runner 冻结基线。任务卡前置依赖已允许「消解纯函数先在库层交付，管线接入
  随后续卡完成」，故推荐本卡只交库层 + 单测，接线另卡；
- 不可达裁剪：库层函数无任何生产 import 时，`eval.harness.writing_runner` 按
  AGENTS.md §4.4 裁剪，完成记录写明 grep 不可达证据与理由。

## 10. 边界与异常

1. 空 `documents`/空 ledger/无冲突 → 空结果，不抛；
2. 单事实类型多条同值事实（仅来源不同）→ 构建侧已去重，不产生冲突，消解层无 entry；
3. 三个及以上异值候选、最高置信度级自身并列 → R0；
4. 工期跨单位族 → R0 且 `reason="cross_unit_family"`，marker 保留各自单位；
5. 旧版本产物经 `FactLedger.from_dict()` 反序列化（含无 `conflicts` 键的 legacy
   payload）→ 正常消解，不炸；
6. 金额全程 `Decimal` 比较，禁止 float；任何分支不得静默丢弃候选。

## 11. TDD 测试计划（先红后绿，全离线、夹具内联）

测试文件位置随 Q3：新文件 `tests/test_conflict_resolution.py`（推荐）或
`tests/test_facts.py` 追加；沿用 `test_facts.py` 的 SimpleNamespace/工厂夹具风格，
不依赖 LLM、网络与真实 Chroma。

1. 空 ledger、无冲突 ledger → 空 `entries`、不抛异常；
2. 金额 1.0 vs 0.8 且 1.0 唯一 → `resolved`、`selected` 指向 1.0 候选、
   `reason=confidence_tier`、warning 含依据文案；
3. 金额 0.8 vs 0.8 同级异值 → `placeholder`、marker 合规、候选全保留；
4. 工期同单位族 1.0 vs 0.8 → R1；跨单位族（天 vs 月，任意置信度）→ R0 且
   `reason=cross_unit_family`；
5. 字符串 1.0 vs 0.8 → R1；同级异值 → R0；
6. 最高级 1.0 自身存在两个异值、三候选无级差 → R0（`tied_confidence`）；
7. 乱序稳定性：两条仅输入顺序不同的 ledger，消解结果 `to_dict()` 相等；
8. marker 通过 `PLACEHOLDER_RE.fullmatch`；含 marker 的 Markdown 过
   `check_section_rules()` 不产生 `FACT_MISMATCH`（复用既有规则行为的集成断言，
   不改 `tests/test_rules.py` 既有断言）；
9. legacy payload（无 sources/conflicts 键）`from_dict()` 后可正常消解；
   `ConflictResolution.to_dict/from_dict` 往返相等；
10. 回归：`tests/test_facts.py` 既有 34 个用例与 `tests/test_rules.py` 零改动通过。

## 12. 验证命令与裁剪

实现阶段必跑（实现工作待拍板后另轮执行）：

```powershell
uv run --frozen ruff check api src tests scripts eval
uv run --frozen pytest -q
uv run --frozen pytest tests/test_facts.py tests/test_rules.py -q   # 定向回归
git diff --check
```

- `eval.harness.writing_runner`：按 §9 裁剪（纯库函数、grep 证明生产不可达），
  完成记录写明理由；若 Q5 拍板接线，则必跑且冻结指标零漂移；
- `eval.harness.runner` 不强制（不触抽取链）；禁止 `--real`、网络与真实模型；
- golden 任何变更走 AGENTS.md §4.5，先停后升级。

## 13. 拍板记录（2026-12-09，用户「按推荐执行」，Q1–Q5 全项确认推荐项）

- **Q1 总策略：已确认**「R1 置信度级差裁决 + 一律 R0 兜底」（§4.3），R1 裁决强制
  输出 warning 留痕；不启用 version_index/reviewed/bundle_role/LLM 信号。
- **Q2 金额类开关：已确认允许** budget/deposit 走 R1（矩阵条件不变），强制 warning；
  按 §5.1 可达性分析，deposit 现状无 1.0 来源，实际仍全部回落 R0，开关当前只影响
  budget。招标文件侧约束值不触碰 AGENTS.md §5.1 报价禁令的判断已获认可。
- **Q3 放置与写集：已确认扩边**，新增 `src/bid_writer/conflict_resolution.py` 与
  `tests/test_conflict_resolution.py`；任务卡写集据此扩边，台账记录授权。
- **Q4 占位 marker：已确认** §7 格式与字符防护（`、`→`，`、`】`→`]`）。
- **Q5 交付边界：已确认** 本卡只交库层 + 离线单测，不接 assembly/workflow/graph；
  writing_runner 按 §12 裁剪并在完成记录写明不可达证据，管线接线另卡。

实现细化（拍板后补充，不改变上述决策语义）：

- `Fact.sources` 为空（单文档 `build_fact_ledger()` 产物）时，`locations` 回退取
  `Fact.source` 字符串，保证单文档入口溯源不丢失；多来源入口仍取 sources 的
  location 并集。
- marker 的 `label` 在候选标签集合中按字典序取首个，保证与 Fact 输入顺序无关
  （对齐 §8 乱序稳定性）。

## 14. 验收标准映射（对齐任务卡）

| 任务卡验收标准 | 本规格落点 |
| --- | --- |
| 1. 三类冲突确定性输出、乱序 `to_dict` 相等 | §5 矩阵、§8、测试 2–7 |
| 2. 无法裁决回落占位与 warning、不丢候选、格式合规 | §6/§7、测试 3/6/8 |
| 3. test_facts 34 用例与 test_rules 零改动通过 | §9、测试 10 |
| 4. ruff 零问题、pytest 只增不减、diff --check 退出 0 | §12 |
| 5. 无真实模型/网络、无未说明跳过 | §3.2、§12 裁剪显式留痕 |