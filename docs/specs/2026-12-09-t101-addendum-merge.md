# 规格：补遗条款版本优先级合并——确定性多文档生效视图（T-101）

## 1. 背景与目标

roadmap W-2 多文档项目聚合的第③项工作。T-098 已交付项目实体与项目-文档
归属关系（`project_document.bundle_role` / `version_index`，PR #48），
T-095 已在本地侧车 `expected_multidoc_relations.proposal.json` 冻结四类
关系模型与验收 oracle（`clause_overrides` / `additive_clauses` /
`unchanged_controls` / `independent_facts` / `effective_view`），但运行时
尚无项目级生效视图，抽取结果仍停留在单文档 `TenderDocument`。

已核实的两个现状约束：

- 单文档 `TenderDocument`（`src/extraction/schema.py`）是扁平 16 字段
  契约，没有 `clause_ref` 级别结构；08 bundle 补遗的标准抽取产物除
  `project_name` / `tender_no` 外几乎全空，覆盖关系只存在于 T-095 关系
  侧车，无法靠现有扁平字段自行表达补遗修改条款；
- 脱敏假名按文档独立分配，跨文档字符串不可比；T-095 §4 已冻结：合并键
  只能使用 `clause_key`（字段语义）与 `clause_ref`（条款编号），禁止用
  假名字符串或值文本做同一性判断。

目标：交付一个零 LLM、零 IO、零网络的确定性纯函数模块
`src/extraction/multidoc.py`，输入各文档的条款条目与归属元数据，输出
项目级生效视图（条目对齐 T-095 `effective_view` 的
`field/value/source_doc_id/basis` 四元组），作为 T-102 事实表多来源合并
与后续写作集成卡的输入。本卡不接 pipeline/API/写作链。

## 2. 范围

### 2.1 做

1. 新增 `src/extraction/multidoc.py`：合并数据结构、合并状态机与
   `TenderDocument` 适配函数；
2. 新增 `tests/test_multidoc_merge.py`：覆盖覆盖/新增/不变/独立事实/
   多补遗版本序/冲突标记/空输入/单文档退化/输入校验/纯函数约束；
3. 新增本规格文档；
4. 按 AGENTS.md 第 13 节更新本地 `任务清单.md` 与 `工作日志.md`。

### 2.2 不做

- 不改 `extractor.py` / `prompts.py` / `schema.py` 的单文档抽取契约，
  不改 LLM prompt；
- 不接入任务后端、HTTP API、检索与写作链路，不加配置项、依赖与数据库
  迁移，不改前端；
- 不消费 gitignored 的 eval 数据集作为 CI 依赖（测试夹具内联，仅在
  结构上镜像 T-095 oracle）；
- 不做跨文档值文本的相似度/包含判断，不引入模型仲裁；
- 不 commit / push / 开 PR / 合并 / 部署 / 删数据（除非用户当轮授权）。

## 3. 数据结构设计

全部为 frozen dataclass，构造时校验并做首尾空白归一，模块只依赖标准库
（`dataclasses` / `typing`）。

### 3.1 输入结构

| 类型 | 字段 | 说明 |
| --- | --- | --- |
| `ClauseEntry` | `clause_key` | 语义合并键，必填非空白；唯一允许的同一性判断键 |
| | `value` | 条款生效值文本，必填非空白 |
| | `source_doc_id` | 来源文档，必填非空白 |
| | `clause_ref` | 条款编号（如「第二章第2.6条」），可空，仅作溯源 |
| | `quote` | 原文片段，可空，仅作溯源 |
| `BundleDocument` | `doc_id` / `bundle_role` / `version_index` / `clauses` | 一份文档的归属元数据与其条款条目元组 |

约束：

- `version_index` 必须为非负 `int`（`bool` 拒绝），类型错抛 `TypeError`、
  负值抛 `ValueError`；空白 `doc_id` / `clause_key` / `value` /
  `source_doc_id` 抛 `ValueError`；
- 条目 `source_doc_id` 必须与所属 `BundleDocument.doc_id` 一致，否则
  `ValueError`，防止独立事实归错文档；
- `bundle_role` 取值对齐 T-098 五值枚举
  （`main_tender/addendum/boq/drawings/other`）；非法值不在构造期拒绝，
  而在合并期记 warning 并按独立来源隔离，避免单点脏数据阻断整个视图。

### 3.2 输出结构（`EffectiveView`）

| 字段 | 元素类型 | 语义 |
| --- | --- | --- |
| `entries` | `EffectiveClause(field, value, source_doc_id, basis, clause_ref)` | 项目级生效条目，`basis` ∈ override/additive/untouched_control/independent |
| `superseded` | `SupersededClause(field, value, source_doc_id, superseded_by_doc_id, clause_ref)` | 被覆盖旧值留痕，含覆盖方文档指针 |
| `conflicts` | `ConflictClause(field, candidates, reason)` | 无法裁决的同键异值，`candidates` 保留全部候选条目 |
| `warnings` | `tuple[str, ...]` | 未知角色、同值碰撞、冲突等可观测降级信息 |

`to_dict()` 提供 JSON 友好序列化；`is_empty` 供调用方快速判空。
`BASIS_CONFLICT` 常量仅作枚举完整性导出，冲突只体现在 `conflicts`，
不会出现在 `entries[].basis`，避免静默择一。

## 4. 合并语义

### 4.1 确定性处理顺序

合并结果与入参顺序无关。文档先按角色分区，再按固定键排序后依次应用：

1. `main_tender`：按 `(version_index, doc_id)` 排序；
2. `addendum`：按 `(version_index, doc_id)` 升序，高版本覆盖低版本；
3. 独立来源（`boq` / `drawings` / `other` / 未知角色）：按
   `(bundle_role, version_index, doc_id)` 排序。

### 4.2 四类关系裁决

- **untouched_control**：主文件首次引入的键，初始生效依据为主文件未受
  影响；后续被补遗覆盖时转为 override；
- **override**：补遗携带已生效的同 `clause_key` 即产生覆盖事件——旧生效
  条目进入 `superseded`（记录 `superseded_by_doc_id`），新条目以
  `basis=override` 生效；补遗同文档同值重申幂等，不重复留痕；
- **additive**：补遗引入主文件与先前补遗均不存在的键，以
  `basis=additive` 生效，不产生 `superseded` 记录；
- **independent**：清单/图纸等独立来源独有的键，以
  `basis=independent` 生效并保留归属 `source_doc_id`。

### 4.3 冲突规则（不猜解、不仲裁）

以下情形无法按角色与版本序确定性裁决，冲突键不产生生效条目，全部候选
（含原生效值与该键的历史覆盖留痕）保留在 `ConflictClause.candidates`，
并追加 warning：

1. 主文件角色内同键异值（含同一文档内重复键异值）；
2. 同一 `version_index` 的多份补遗对同键给出异值——版本序无法裁决同版本；
3. 同一补遗文档内同键异值；
4. 独立来源与已生效条目同键异值（违反 T-095 独立事实零碰撞约束）；
5. 键已处于冲突态后，后续任何文档的同键条目只能并入候选，不得自动复活
   为生效值。

同键同值的重复输入按幂等去重处理；独立来源与已生效条目同键同值时保留
原生效条目并记 warning（显式可观测，不静默吞掉）。

### 4.4 边界与降级

- 空文档列表返回全空 `EffectiveView`，不抛异常；
- 单文档（仅主文件）输入退化为全 `untouched_control` 视图；
- 未知 `bundle_role` 不抛异常，warning 后按独立来源隔离；
- 非 `BundleDocument` 元素属于编程错误，直接抛 `TypeError`。

## 5. TenderDocument 适配边界

`clauses_from_tender_document(doc, bundle_role, version_index)` 把
`TenderDocument` 实例或其 `to_dict()` 字典投影为 `BundleDocument`：

- 仅投影 5 个非空基础标量字段（`project_name/tender_no/budget_amount/
  bid_deadline/bid_open_place`，与 `schema.BASIC_SCALAR_KEYS` 对齐），
  `clause_key` 取字段名；
- 列表类字段（requirements/factors/items 等）没有稳定语义键，本函数不
  臆造 `clause_key`；补遗修改条款、清单行、图纸参数等关系型输入由上层
  集成卡基于关系侧车或结构化抽取显式构造 `ClauseEntry`；
- 缺失 `doc_id` 抛 `ValueError`。

## 6. 纯函数与安全约束

- 模块只 import 标准库，不出现文件 IO、网络、子进程、异步函数与第三方
  依赖，由代码审查与 `test_module_is_pure_without_third_party_io_or_model_
  dependencies` 双确认；
- 合并过程不调用 LLM，不做重试或概率判断，相同输入必然产出相同输出；
- 不读取脱敏 gold 数据，测试夹具全部内联；
- 不触碰文件系统、数据库、向量库与任何删除逻辑，无数据泄露面。

## 7. 测试计划（TDD）

先写 `tests/test_multidoc_merge.py` 确认红灯
（`ModuleNotFoundError: src.extraction.multidoc`），再实现转绿。21 个
离线用例覆盖：

1. 空输入空结构、单文档退化；
2. override 生效指针与 superseded 留痕、additive 无覆盖事件、
   untouched_control 保留、independent 归属；
3. 多补遗乱序输入仍按 `version_index` 裁决，且两次调用 `to_dict()`
   完全相等（确定性）；
4. 同版本补遗冲突、文档内重复键异值冲突、冲突后补遗不得复活、独立来源
   键碰撞（异值冲突/同值 warning）；
5. 假名/值文本不得作为合并键（镜像 T-095 bid_bond 场景）；
6. 构造校验（空白键值、负版本号、错误类型、来源归属不一致）；
7. 未知角色容错；TenderDocument 标量投影（对象与字典两种输入）；
8. 输出结构对齐 oracle 字段；纯函数/零第三方依赖断言。

## 8. 验收标准

1. T-095 四类关系各有确定性用例，行为与本规格 §4.2 一致；
2. 多补遗按 `version_index` 裁决有专门测试；冲突保留全部候选并打
   conflict，不静默择一；
3. 单文档退化、空输入返回空结构不抛异常；
4. 模块为纯函数，无 IO/网络/模型调用（审查与离线测试双确认）；
5. `ruff check api src tests scripts eval` 零问题；`pytest -q` 在 678
   基线上只增不减（新增 21 个用例）；`eval.harness.runner` 全部已入库
   Golden 样本通过（新模块无既有消费者，不得改变 runner 投影）；
   `git diff --check` 退出 0；
6. writing_runner 不强制（本卡不触 bid_writer，按 AGENTS.md §4.4 裁剪
   并在完成记录注明）；禁止 `--real` 与网络/真实模型调用。

## 9. 兼容性与回滚

- 纯新增模块与测试，不改任何既有公共 API、Schema、数据库结构、配置与
  依赖，无历史数据反序列化影响；
- 回滚方式：`git revert` 对应提交，删除新增三文件即可，无数据迁移与
  产物格式变更，回滚无数据影响。

## 10. 已知限制

- 本模块只提供确定性合并能力，不负责从 PDF/补遗原文中识别条款对应关系；
  `clause_key` / `clause_ref` 的生产级构造方式属于后续集成卡范围；
- 列表类抽取字段暂不投影，避免无语义键的臆造合并；
- 冲突仅标记不解决，冲突消解策略（人工确认或规则补全）另立卡决策。
