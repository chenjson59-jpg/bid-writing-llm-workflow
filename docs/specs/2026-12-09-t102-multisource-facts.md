# 规格：事实表多来源合并——跨文档事实台账与来源溯源（T-102）

## 1. 背景与目标

roadmap W-2 多文档项目聚合的第④项工作。T-029 交付的
`src/bid_writer/facts.py` 从**单份** `TenderDocument` 确定性构建六类强约束
事实（预算/保证金/工期/有效期/项目名称/项目编号），按
`(fact_type, value, unit)` 去重、同类型异值冲突全部保留。W-2 要求项目级
跨多文档合并事实并保留每条事实的文档来源，且被补遗取代的旧值不得制造
伪冲突。

硬前置 T-101 已交付 `src/extraction/multidoc.py`：`build_effective_view()`
输出项目级生效视图，生效条目在 `EffectiveView.entries`，被覆盖旧值留痕在
`EffectiveView.superseded`（含 `source_doc_id` 与 `superseded_by_doc_id`），
无法裁决的同键异值进入 `conflicts`。

已核实的现状约束（决定本卡设计边界）：

- `FactLedger` 当前**不独立落盘为 facts.json**：`assembly.build_report()`
  只把 `_fact_check_summary()` 的计数摘要（`total_facts/facts_by_type/
  mismatch_count/ledger_source`）写入 `report.json`；但 `FactLedger.to_dict()`
  / `from_dict()` 是带测试的公开序列化契约，T-101 规格亦预留「未来项目级
  产物落盘」，因此本卡把字典形状的向后兼容作为硬约束，而非只看当前磁盘。
- T-101 的 `ClauseEntry` 只承载 5 个基础标量字段
  （`project_name/tender_no/budget_amount/bid_deadline/bid_open_place`）；
  facts 六类中的保证金/工期/有效期主要来自文本列表字段正则扫描，T-101
  视图对这些字段没有 `clause_key` 级表达（T-101 规格 §10 已知限制）。
- `rules.check_fact_consistency()` 只消费 `FactLedger.is_empty`、
  `by_type()` 与 `Fact.value/unit`；`assembly._fact_check_summary()` 只消费
  `Fact.fact_type` 与 `LEDGER_SOURCE` 常量。

目标：在 `facts.py` 新增**纯加法、零 LLM、零 IO、零网络**的多来源事实构建
入口，跨文档去重并记录完整来源，冲突全部保留并显式标记，与 T-101 生效视图
联动保证 superseded 旧值不产生生效事实；单文档入口、旧序列化产物与既有
消费者全部保持兼容。本卡不接写作管线入口与 HTTP API。

## 2. 范围

### 2.1 做

1. `src/bid_writer/facts.py` 新增输入容器 `SourcedTender`、来源值对象
   `FactSource`、冲突值对象 `FactConflict` 与多来源构建函数
   `build_project_fact_ledger()`；
2. `Fact` 与 `FactLedger` 以**带默认值的纯加法字段**扩展来源与冲突信息，
   `to_dict()/from_dict()` 双向兼容；
3. `tests/test_facts.py` 追加跨源去重、来源溯源、superseded 不生效、旧产物
   兼容、输入校验与确定性用例；`tests/test_rules.py` 零改动回归；
4. 新增本规格文档；
5. 按 AGENTS.md 第 13 节更新本地 `任务清单.md` 与 `工作日志.md`。

### 2.2 不做

- 不改 `build_fact_ledger()` 单文档入口的任何行为与产出，不改锚点正则、
  Decimal 0.01 量化、单位归一、占位符跳过等确定性规则；
- 不改 LLM prompt、docx 导出、检索、任务后端、HTTP API 与前端；
- 不新增依赖、配置项、数据库迁移，不改 `LEDGER_VERSION` 与
  `LEDGER_SOURCE`（理由见 §7）；
- 不把多来源入口接入 `sections.py`/`supplement.py` 写作管线（后续集成卡
  范围）；不改 eval golden 基线；
- 不 commit / push / 开 PR / 合并 / 部署 / 删数据（无授权）。

## 3. 数据结构设计（纯加法）

全部值对象为 frozen dataclass，模块继续只依赖标准库；multidoc 类型仅在
`TYPE_CHECKING` 下导入用于注解，运行时以鸭子属性访问 `view.superseded`，
避免 bid_writer 对 extraction 产生运行时硬耦合。

### 3.1 新增输入容器 `SourcedTender`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `doc_id` | `str` | 来源文档标识，必填非空白 |
| `bundle_role` | `str` | 归属角色，对齐 T-098 五值枚举；仅透传与排序，不做枚举强拒绝 |
| `version_index` | `int` | 文档版本序，非负整数，`bool` 拒绝、负数拒绝（与 T-101 同口径） |
| `tender` | `Any` | `TenderDocument` 或同形状鸭子对象（`getattr` 访问，不支持 dict） |

构造校验：空白 `doc_id` 抛 `ValueError`；`version_index` 类型错抛
`TypeError`、负值抛 `ValueError`；`tender is None` 抛 `ValueError`。

### 3.2 新增值对象

```python
@dataclass(frozen=True)
class FactSource:
    doc_id: str        # 来源文档
    bundle_role: str   # 归属角色
    location: str      # 文档内位置，即旧 Fact.source 语义（如 basic.budget_amount、contract_highlights[0]）

@dataclass(frozen=True)
class FactConflict:
    fact_type: str
    values: tuple[str, ...]            # 冲突的全部规范值，按首现顺序
    units: tuple[str, ...]             # 与 values 对齐的标准单位
    sources: tuple[FactSource, ...]    # 该类型全部候选事实的来源并集，按首现去重
```

### 3.3 既有结构的纯加法扩展

- `Fact` 在现有字段（`fact_type/label/value/unit/raw_text/source/confidence/
  reviewed`）之后新增 `sources: tuple[FactSource, ...] = ()`。旧位置参数与
  关键字构造、既有 19 个测试的 dataclass 相等断言不受影响（双方默认均为
  空元组）。`source` 字段语义不变，多来源场景填**首现**来源的 location，
  保证旧消费者始终读到有效值。
- `FactLedger` 新增 `conflicts: tuple[FactConflict, ...] = ()`，带默认值；
  既有 `facts/is_empty/by_type()` 行为不变。
- 新增模块级规范顺序常量 `FACT_TYPES`（六类事实的固定元组），用于冲突
  输出排序，保证与输入顺序无关的确定性。

## 4. 多来源合并语义

入口签名：

```python
def build_project_fact_ledger(
    documents: Iterable[SourcedTender],
    view: EffectiveView | None = None,
) -> FactLedger
```

### 4.1 确定性处理顺序

文档先按 `(角色优先级, version_index, doc_id)` 排序后依次处理，角色优先级
固定为 `main_tender → addendum → boq → drawings → other → 未知角色`，
与 T-101 `_partition_documents` 口径对齐；相同输入必然产出相同输出。

每份文档内部直接调用既有 `build_fact_ledger(tender)` 获得单文档事实列表，
完整复用现有正则、Decimal 量化与单位归一规则，本卡不复制第二套规则。

### 4.2 superseded 过滤（与 T-101 联动）

仅当传入 `view` 且 `view.superseded` 非空时启用：

1. 建立索引 `{(s.source_doc_id, map(s.field)) ...}`，字段映射仅包含有确定
   事实类型对应的三个标量：`budget_amount→budget`、`project_name→
   project_name`、`tender_no→tender_no`；`bid_deadline/bid_open_place` 在
   facts 六类中无对应类型，不产生索引项；
2. 候选事实同时满足「`location` 以 `basic.` 开头」（即扁平结构化字段事实）
   且 `(doc_id, fact_type)` 命中索引时，跳过，不进入台账；
3. 文本扫描事实（`location` 非 `basic.`）**不**据此过滤：T-101 视图没有
   文本字段的 clause_key 归属，静默删除将构成臆造。该边界同时由测试守护，
   并在 §10 已知限制中声明。

`view=None` 时关闭过滤，函数退化为纯跨文档合并。

### 4.3 跨源去重与来源累积

- 全局键仍为 `(fact_type, value, unit)`；首现事实创建 `Fact`，
  `sources=(FactSource(doc_id, role, location),)`；
- 同键事实合并为一条：向 `sources` 追加来源，完全相同的
  `(doc_id, bundle_role, location)` 不重复追加；事实在列表中的位置以首现
  为准；
- 同类型不同 `(value, unit)` 的事实全部保留为独立 `Fact`（沿用 T-029
  「不裁决」口径），不静默丢弃。

### 4.4 冲突标记

全部文档处理完后，按 `fact_type` 分组，distinct `(value, unit)` 数大于 1
即生成一条 `FactConflict`，`values/units` 按首现顺序、`sources` 取该类型
全部事实来源的并集；冲突元组按 `FACT_TYPES` 固定顺序输出。冲突只做标记，
不改变 `facts` 列表（规则端「任一匹配即通过」的现有口径不回归）。

### 4.5 边界与异常

- 空文档列表返回空 `FactLedger`，不抛异常；
- 单文档输入退化为带来源标注的台账，事实值与 `build_fact_ledger()` 完全
  一致；
- 单文档构建内部沿用既有全跳过容错（缺字段/无法解析不抛异常）；
- `SourcedTender` 构造期非法输入按 §3.1 抛 `ValueError/TypeError`，属编程
  错误，不做静默吞掉；
- `view` 只允许 `EffectiveView` 或 `None`，不模拟其他形状。

## 5. 序列化形状（to_dict/from_dict）

`to_dict()` 在现有键之外纯加键：

- 每条 fact 增加 `"sources": [{"doc_id", "bundle_role", "location"}, ...]`；
- 顶层增加 `"conflicts": [{"fact_type", "values", "units", "sources"}, ...]`；
- 顶层 `version` 与 `ledger_source` 保持现值。

`from_dict()` 容错规则：`facts` 缺 `sources` 键或类型非 list 时得到 `()`，
脏元素逐条跳过；顶层缺 `conflicts` 键或非 list 时得到 `()`；既有 None/
非 dict/缺 facts 键/非法 fact 条目的容忍行为全部保留。

## 6. 规则端适配结论

经规格阶段核实，`rules.py` **无需修改**：`check_fact_consistency()` 只依赖
`is_empty/by_type/value/unit`，新字段全部带默认值；冲突仍由 facts 列表全量
承载，「任一匹配即通过、跨单位跳过」语义不变。`tests/test_rules.py`
零改动回归即作为适配验证。

## 7. LEDGER_VERSION 与 LEDGER_SOURCE 决策

**均不升版、不改值**（`LEDGER_VERSION=1`、`LEDGER_SOURCE="deterministic_v1"`）：

- 本卡变化是纯加法：旧产物（无 `sources/conflicts` 键）可被新 `from_dict`
  读取（缺键走默认）；新产物可被旧 `from_dict` 读取（未知键忽略，Fact 构造
  不接收新字段，不报错仅降级丢失来源）；
- 现有 `from_dict` 不按 version 分支，升版号没有对应读取逻辑，反而制造
  伪契约；
- `LEDGER_SOURCE` 被 `assembly._fact_check_summary()` 写入 `report.json`，
  改值会污染 writing_runner 冻结基线且无行为收益；多来源能力以
  `Fact.sources` 非空体现，不需要新 source 标签。

若未来发生破坏性形状变更，才在新卡升版并补版本分支与迁移测试。

## 8. 安全与纯函数约束

- 不新增第三方依赖，不做文件 IO、网络、子进程、模型调用；相同输入输出
  完全确定，由乱序输入等价测试与现有纯函数审查惯例守护；
- 金额继续以 `Decimal` 量化 0.01 比对，禁止 float 直比（沿用 T-029）；
- 不接触数据库、向量库与删除逻辑，无数据泄露面。

## 9. 测试计划（TDD）

先在 `tests/test_facts.py` 追加用例并确认红灯（新函数/新对象不存在，
`ImportError`/属性缺失），再实现转绿；既有 19 个用例与 `test_rules.py`
全程保持不改。新增用例（离线、夹具内联，沿用 `SimpleNamespace` 风格）：

1. 空文档列表返回空台账不抛异常；
2. 单文档退化：值口径与 `build_fact_ledger()` 一致，且 `sources` 正确记录
   `doc_id/bundle_role/location`；
3. 跨源同值去重为一条、来源列表完整、`source` 保留首现 location；
4. 跨源异值：事实全保留 + `FactConflict` 标记含全部值与来源并集；
5. T-101/T-102 联调：主文件预算被补遗 override 后，superseded 旧值不产生
   事实、无伪冲突，仅补遗新值生效（直接构造 `BundleDocument` →
   `build_effective_view()` 作为 view 输入）；
6. superseded 过滤仅限 `basic.*` 事实，同文档文本扫描事实不被误删；
7. `view=None` 关闭过滤，旧值保留并按冲突口径全留；
8. `boq` 独立角色来源正确落 `FactSource.bundle_role`；
9. 乱序输入两次 `to_dict()` 完全相等（确定性）；
10. 旧产物（无 `sources/conflicts` 键、version=1）反序列化得到空默认值；
11. 新产物 roundtrip：`sources/conflicts` 键齐全且 `json.dumps` 可序列化；
12. `SourcedTender` 构造校验（空白 doc_id、负版本号、bool 版本号、
    tender=None）；
13. 文本扫描事实的 `contract_highlights[0]` 等 location 透传到
    `FactSource.location`；
14. 冲突来源并集跨文档完整、去重；
15. 多类型冲突的输出顺序遵循 `FACT_TYPES` 常量（如 budget 先于
    duration），与输入顺序无关。

## 10. 已知限制

- 文本列表字段（保证金/工期/有效期等）的补遗覆盖关系在运行时没有
  clause_key 级结构化输入，本卡只对 `basic.*` 扁平事实执行 superseded
  过滤；生产级条款键构造属后续集成卡（与 T-101 §10 同一边界）；
- 多来源入口尚未接入写作管线，`sections.py`/`supplement.py` 仍调用单文档
  `build_fact_ledger()`，本卡交付能力与测试，不改线上行为；
- 冲突只标记不裁决，冲突消解策略另立卡决策。

## 11. 验收标准

1. 多文档同 `(fact_type, value, unit)` 去重为一条且来源列表完整；异值冲突
   全部保留并带 `FactConflict` 与来源标记；Decimal 0.01 量化、单位归一口径
   不变；
2. T-101 标记 superseded 的 `basic.*` 条款不产生生效事实，含 T-101/T-102
   联调用例；
3. 单文档入口与旧序列化产物反序列化兼容，既有 `test_facts.py`（19 用例）
   与 `test_rules.py` 零改动通过；版本决策见 §7 并有测试；
4. `ruff check api src tests scripts eval` 零问题；`pytest -q` 在 715 基线
   上只增不减；`eval.harness.writing_runner` 全部已入库样本 A/B 两臂通过；
   `git diff --check` 退出 0；
5. 无真实模型/网络调用，无未说明的跳过测试；eval.harness.runner 不触抽取
   链，按 AGENTS.md §4.4 裁剪并在完成记录注明。

## 12. 兼容性与回滚

- 纯加法变更，不改公共 HTTP API、数据库结构、配置与依赖；单文档入口与
  report.json 的 `fact_check_summary` 形状不变，writing_runner 基线应零
  漂移；
- 回滚方式：`git revert` 对应提交，删除新增规格即可；无数据迁移与产物格式
  破坏，回滚无数据影响。
