# 规格：多来源事实台账接入写作管线——项目级 ledger 在生成/重写/补写链路落地（T-104）

## 1. 背景与目标

T-102（PR #52）交付了纯函数 `build_project_fact_ledger()` 与 `SourcedTender`，
具备跨文档去重、来源溯源、补遗 superseded 联动能力，但交付时**无任何生产消费者**。
T-104 把该能力接入真实写作链路，使补遗取代的旧值与跨文档来源在标书产物中生效。

### 1.1 前置核查修正（2026-12-09 用户已确认扩边）

原任务卡背景称只有三处单文档 `build_fact_ledger()` 调用点。全仓扫描证实存在
**四处**生产调用：

| # | 位置 | 链路 | ledger 用途 |
| --- | --- | --- | --- |
| 1 | `src/pipeline.py:363` `run_bid_writer` | **首次标书生成** | 传入 `run_write_pipeline`、`build_report`，并落盘 `facts.json` |
| 2 | `src/bid_writer/sections.py:244` `rebuild_artifact` | 章节编辑/锁定后重建 | `build_report` |
| 3 | `src/bid_writer/sections.py:349` `rewrite_sections` | 章节重写 | `run_section_workflow`，报告由随后的 `rebuild_artifact` 重建 |
| 4 | `src/bid_writer/supplement.py:138` `run_supplement` | 未覆盖因素补写 | `run_section_workflow` 与 `build_report` |

若只切 2/3/4，首次生成产物仍为单文档台账，首次编辑/重写后报告才换成项目级口径，
同一产物前后不一致。用户确认按推荐方案把 `src/pipeline.py` 与
`tests/test_pipeline.py` 纳入写集，四处一次切完。

### 1.2 目标

- 文档有项目归属且 bundle 含多文档时，四条链路统一使用项目级台账，行为与
  T-102 单测口径一致（含 superseded 联动）；
- 无归属、持久层不可用、多归属、兄弟文档缺抽取结果等场景**严格退化**为现状
  单文档 `build_fact_ledger(tender)` 结果，不抛异常、不跨项目串事实；
- 纯确定性、零 LLM、零 prompt 变化、零公共 API/DB 结构/配置/依赖变化；
- 单文档与无归属样本的 `report.json`/`facts.json` 语义不变，writing_runner
  冻结指标零漂移。

## 2. 范围

### 2.1 做

1. 新增 `src/bid_writer/project_facts.py`：归属解析、`EffectiveView` 构造、
   项目级台账组装与统一降级助手；
2. `src/db/repository.py` 新增异步查询 `list_document_projects(doc_id)`，
   经既有 `run_isolated()` 在同步链路驱动，不新增 `*_sync` 包装；
3. 四处调用点切换为统一入口 `resolve_project_fact_ledger()`，降级 warning
   写入既有 `report.warnings`（不新增 report.json 字段），重建链路按固定
   前缀去重；
4. 离线测试：新增 `tests/test_project_facts.py`，并在
   `test_project_repository.py`/`test_sections.py`/`test_supplement.py`/
   `test_pipeline.py` 补仓储、接线与降级用例；
5. 本规格与第 13 节本地台账更新。

### 2.2 不做

- 不改 HTTP API、任务类型/协议、数据库表结构、前端、Electron、配置、依赖；
- 不改 `facts.py`（T-102 能力已满足，见 §6.1）、不改任何 LLM prompt 与
  docx 导出模板；不扩展 T-101 文本列表字段投影（superseded 仍限 `basic.*`）；
- 不做冲突消解（T-105）；不裁决异值事实；
- 不改 eval golden 基线，出现无法解释的漂移按 AGENTS.md §4.5 停并升级；
- 不 commit/push/开 PR/合并/部署/删数据（无授权）。

## 3. 设计

### 3.1 模块放置与对外形状

新增 `src/bid_writer/project_facts.py`（bid_writer 包内小模块，规格阶段在
「sections 私有函数」与「新小模块」间选定后者：三个消费模块共享，避免
sections/supplement 间的循环导入）。模块只依赖标准库与既有 src 组件，
对 `src.pipeline`、`src.db.repository`、`src.extraction.multidoc` 采用函数内
局部导入，避免包级循环依赖。

```python
REASON_PROJECT = "project"
REASON_SINGLE_NO_MEMBERSHIP = "single_no_membership"
REASON_DEGRADED_DB = "degraded_db_unavailable"
REASON_DEGRADED_MULTI = "degraded_multi_membership"
REASON_DEGRADED_MISSING = "degraded_missing_extraction"

FACT_LEDGER_WARNING_PREFIX = "项目事实台账降级："

@dataclass(frozen=True)
class ProjectLedgerResult:
    ledger: FactLedger
    reason: str
    warnings: tuple[str, ...]

def resolve_project_fact_ledger(
    doc_id: str,
    tender: Any,
    *,
    membership_loader=None,   # 默认 _load_memberships，测试可注入
    extraction_loader=None,   # 默认 pipeline.load_extraction，测试可注入
) -> ProjectLedgerResult: ...
```

两个 loader  seam 均为模块级可 monkeypatch 的函数，默认参数为 None 时在函数
体内解析全局默认实现，保证测试补丁在调用期生效。

### 3.2 仓储查询与同步边界

```python
async def list_document_projects(doc_id: str) -> list[dict[str, Any]]:
    """按 project_document.id 正序列出文档的全部项目归属行。"""
```

- 与既有 `list_project_documents` 形状一致（复用 `_project_doc_to_dict`，
  含 `project_id/doc_id/bundle_role/version_index`），但**函数体内不做
  try/except 吞异常**：本卡同步路径的失败边界统一是 `run_isolated()`
  （连接失败、SQL 错误、`database_url` 为空都收敛为 `None`），从而
  「DB 不可用」与「查询失败」对上层是同一个显式降级信号，区别于健康空结果
  `[]`；
- 默认 loader：

```python
def _load_memberships(doc_id: str) -> list[dict[str, Any]] | None:
    from src.db import repository
    return run_isolated(repository.list_document_projects(doc_id))
```

- 事件循环边界对齐 T-100/`inspect.resolve_project_scope`：四条生产链路均在
  worker 线程（Celery worker / LocalBackend 线程池）内同步执行，无运行中
  事件循环，`run_isolated()` 走独立 engine 分支，不复用 FastAPI 主循环
  连接（AGENTS.md §8）；若未来在运行中事件循环内误调用，`run_isolated()`
  返回 None，本模块按 DB 降级处理，不会假成功。

### 3.3 归属解析与降级矩阵

| 场景 | 判定 | reason | 台账 | warning |
| --- | --- | --- | --- | --- |
| 归属健康，恰好一个项目（含仅自身一个文档） | 行数≥1、distinct project_id=1 | `project` | 项目级 | 无 |
| 健康无归属 | loader 返回 `[]` | `single_no_membership` | 单文档 | **无**（见 §3.4） |
| DB 不可用/查询失败/loader 抛异常 | loader 返回 None 或抛错 | `degraded_db_unavailable` | 单文档 | 1 条 |
| 一个 doc 归属多个项目 | distinct project_id>1 | `degraded_multi_membership` | 单文档 | 1 条 |
| 兄弟归属文档缺 extraction.json | 抽取加载抛 `BidWriteError`/异常 | `degraded_missing_extraction` | 单文档 | 1 条 |

所有降级分支返回的 ledger 必须与 `build_fact_ledger(tender)` **对象级同值**
（同一输入构造），满足验收「严格退化」。任何分支都不向调用方抛异常。

### 3.4 多归属口径（用户已拍板：推荐项 a）

- distinct `project_id` 数 > 1 时，**显式 warning + 退化单文档**，禁止静默
  择一、禁止全库/跨项目事实；
- warning 文本：`项目事实台账降级：文档同时归属多个项目
  （project_id=1、project_id=2），不静默择一，已回退单文档事实表`，
  id 排序后拼接，保证确定性；
- **健康无归属不产生 warning**：对齐 T-100 规格 §3.2「空作用域不是故障
  （degraded=False）」。原任务卡「无归属也显式标记」的笼统表述按此细化——
  普通单文档上传是最常见场景，若每次产物都带降级警告，会污染 UI 与报告，
  且把业务空态误报成能力故障；真正的能力故障（DB/查询）与歧义（多归属、
  缺抽取）才告警。reason 码仍完整保留每条路径的可观测性。

### 3.5 项目级台账构造

单项目分支：

1. 逐行构造 `SourcedTender(doc_id, bundle_role, version_index, tender)`；
   当前文档复用已加载的 `tender` 入参，避免重复读盘；其余文档经
   `extraction_loader`（默认 `pipeline.load_extraction`）加载，任一失败按
   §3.3 整体降级（不做部分合并，防止 superseded 旧值因兄弟缺失而漏过滤）；
2. 对每个 SourcedTender 调 T-101
   `clauses_from_tender_document(tender, bundle_role, version_index)` 投影
   5 个标量字段，`build_effective_view(bundles)` 生成生效视图；
3. 调 T-102 `build_project_fact_ledger(sourced, view=view)`；
4. 文本列表字段的补遗覆盖不在本卡扩展，superseded 过滤仍限 `basic.*`
   （继承 T-101/T-102 规格 §10 边界）。

### 3.6 四处调用点接线与 warning 处理

- `pipeline.run_bid_writer`：替换 L363 调用，`build_report` 后
  `report.warnings.extend(result.warnings)`；`facts.json` 落盘逻辑不变，
  项目级 ledger 经同一 `to_dict()` 序列化，形状纯加法兼容；
- `sections.rebuild_artifact`：替换 L244 调用；重建时先从旧报告过滤本卡
  前缀 warning（与既有「Word 导出失败」过滤同模式），再追加本次结果，
  防止多次重建重复累积：

```python
report.warnings = [
    str(w) for w in report_data.get("warnings") or []
    if not str(w).startswith("Word 导出失败")
    and not str(w).startswith(FACT_LEDGER_WARNING_PREFIX)
]
```

- `sections.rewrite_sections`：替换 L349 调用，工作流用项目级 ledger；
  最终报告由 `rebuild_artifact` 再解析一次并负责 warning 落盘（两次只读
  解析均为软调用，重复但自洽，规格显式接受）；
- `supplement.run_supplement`：替换 L138 调用，`build_report` 后追加
  result.warnings，再追加既有补写说明 warning。

### 3.7 warning 文案（确定性、带统一前缀）

| reason | 文案 |
| --- | --- |
| `degraded_db_unavailable` | `项目事实台账降级：归属数据库不可用或查询失败，已回退单文档事实表` |
| `degraded_multi_membership` | `项目事实台账降级：文档同时归属多个项目（project_id=…），不静默择一，已回退单文档事实表` |
| `degraded_missing_extraction` | `项目事实台账降级：归属文档 <doc_id> 缺少结构化抽取结果，已回退单文档事实表` |

## 4. 兼容性

- **report.json**：不新增 schema 字段，只使用既有 `warnings`；
  `fact_check_summary` 形状不变（计数语义在单文档/无归属路径下逐值不变）；
- **facts.json**：序列化仍走 T-102 `FactLedger.to_dict()`，无归属/降级路径
  与现状字节同值；项目级路径多出的 `sources/conflicts` 是 T-102 已定义的
  纯加法键，旧消费者容忍未知键；
- `LEDGER_VERSION=1`、`LEDGER_SOURCE="deterministic_v1"` 不变（沿用 T-102
  §7 论证，改值只会污染冻结基线且无行为收益）；
- writing_runner 不向 `build_report` 传 ledger（内部按 None 输出空
  fact_check_summary），本卡对其冻结指标零影响；
- e2e 用例测试环境 `database_url=""`，loader 返回 None 走 DB 降级，既有
  断言只检查「未覆盖」类 warning，不受新增降级 warning 影响。

## 5. 安全与确定性

- 零网络、零真实模型、零真实库 DDL；测试全部 monkeypatch loader 与
  `load_extraction`，仓储测试用临时 SQLite；
- 金额继续 Decimal 0.01 量化，禁止 float 直比；
- 任何情况下不得产生超出归属白名单的事实：多归属直接退化，项目分支只加载
  归属行内 doc_id，与 T-100「空作用域短路、不得全库查询」同哲学；
- 相同输入输出确定（乱序归属行排序由 T-102/T-101 内部固定序保证，多归属
  warning 的 id 排序本卡保证）。

## 6. 组件改动论证

### 6.1 为什么不改 facts.py

T-102 的 `build_project_fact_ledger(documents, view=None)` 已覆盖合并、
去重、冲突标记与 superseded 联动；本卡只负责「解析归属 → 准备 SourcedTender
与 view → 调用 → 失败退化」的装配逻辑，属新模块职责，facts.py 零改动。

### 6.2 为什么不新增 *_sync 仓储包装

`inspect.resolve_project_scope` 已确立「调用方直接 `run_isolated(repository.xxx())`」
模式；`*_sync` 包装用于 fire-and-forget 写路径（`_run_async`），本卡需要
返回值，直接用 `run_isolated` 与既有只读入口一致。

## 7. 测试计划（TDD）

先写测试确认红灯（`ModuleNotFoundError: project_facts` /
`repository.list_document_projects` 不存在），再实现转绿。

`tests/test_project_facts.py`（新增，全离线、loader 注入）：

1. loader 返回 None：ledger 与 `build_fact_ledger(tender)` 同值，
   reason=`degraded_db_unavailable`，1 条前缀 warning；
2. loader 返回 `[]`：ledger 同值，reason=`single_no_membership`，无 warning；
3. loader 抛异常：收敛为 DB 降级，不抛出；
4. 多归属（两行不同 project_id）：退单文档，warning 含排序后的两个 id，
   乱序输入文案稳定；
5. 单项目双文档（main 预算 100 万、addendum 预算 200 万）：项目级台账仅
   保留补遗新值、无旧值伪冲突，事实来源带 addendum doc_id（T-101/T-102
   联调口径）；
6. 同值事实跨文档去重为一条且 sources 含两个 doc_id；
7. 兄弟文档抽取缺失：整体退单文档 + `degraded_missing_extraction` warning，
   当前文档 tender 复用、不重复加载；
8. 单文档项目：reason=`project`，事实值与单文档入口一致且 sources 已标注；
9. 确定性：相同输入两次 `to_dict()` 相等；
10. warning 全部带统一前缀，result.warnings 为 tuple。

`tests/test_project_repository.py`（追加，临时 SQLite）：

11. 同一 doc 挂两个项目、另一个 doc 挂一个项目：`list_document_projects`
    只返回目标 doc 的行且按 id 正序；未知 doc 返回 `[]`。

`tests/test_sections.py`（追加 + fixture 补 loader 补丁）：

12. `env` fixture 补 `project_facts._load_membership → []`，既有离线用例
    零回归；loader=None 时 `rebuild_artifact` 产物 report.warnings 含降级
    前缀；连续两次重建该前缀只出现一次（去重）。

`tests/test_supplement.py`（追加 + fixture 补 loader 补丁）：

13. 既有补写用例零回归；loader=None 时新产物 report.warnings 含降级前缀。

`tests/test_pipeline.py`（追加，重依赖全部 monkeypatch）：

14. `run_bid_writer` 在 loader=None 下成功产出，report.warnings 含降级
    前缀，facts.json/report.json 正常落盘；不触真实 DB/检索/模型。

## 8. 已知限制

- 文本列表字段（保证金/工期/有效期等）的补遗覆盖仍无 clause_key 输入，
  superseded 过滤限 `basic.*`（继承 T-101/T-102 §10）；
- 冲突只标记不裁决，消解规则属 T-105；
- `rewrite_sections` 一次执行内发生两次归属软查询（工作流一次、重建一次），
  只读、可容忍，后续如引入归属缓存再优化；
- 运行中事件循环内误调用时 `run_isolated` 返回 None，按 DB 降级处理并
  告警，不会静默成功。

## 9. 验收标准

1. 文档有项目归属且 bundle 含多文档时，四处链路实际使用项目级台账，来源
   累积与 superseded 行为和 T-102 单测口径一致（含联调用例）；
2. DB 不可用/查询失败/多归属/兄弟缺抽取时严格退化单文档
   `build_fact_ledger` 结果且 report.warnings 显式标记；健康无归属不产
   warning；全部降级路径不抛异常、不跨项目串事实；
3. 单文档样本 report.json 的 fact_check_summary/rule_checks 与基线语义
   一致，writing_runner 3/3 样本 A/B 两臂全 PASS、冻结指标零漂移；
4. 一个 doc 多项目归属具备确定性退化行为与离线测试（文案 id 排序稳定）；
5. `ruff check api src tests scripts eval` 零问题；`pytest -q` 在 730
   基线上只增不减；`git diff --check` 退出 0；无真实模型/网络/真实库
   DDL，无未说明跳过；eval.harness.runner 不触抽取链，按 §4.4 裁剪并在
   完成记录注明。

## 10. 兼容性与回滚

- 纯加法新模块 + 调用点替换 + 一个新增仓储只读函数；无公共 API、DB 结构、
  配置、依赖、prompt 变化；
- 回滚：`git revert` 对应提交并删除新增规格/模块/测试，四条链路恢复单文档
  现状；无数据迁移与产物格式破坏，旧产物反序列化不受影响。
