# T-110 多文档 bundle 入库 Golden 与离线评测契约

- 日期：2026-12-10（任务卡指定规格日期；实际实施：2026-12-17）
- 状态：已落实并通过离线门禁（2026-12-17）
- 适用范围：`eval/datasets/golden/04_multidoc_engineering/`、`eval/harness/` 及对应测试
- 关联：T-095 本地关系提案、T-098 项目归属、T-100 项目级检索、T-101 生效视图、T-102 多来源事实台账、T-104 降级、T-105 冲突消解

## 1. 背景与目标

现有离线抽取 golden 只有 `01_engineering`、`02_goods`、`03_service` 三个单文档样本。T-095 的 `eval/datasets/real/08_multidoc_engineering/` 已提供合成多文档数据，但带 `proposal_local_only` 标记且未被任何入库代码消费。

本任务把该数据包产品化为第四个抽取样本，并扩展 harness：

1. 向后兼容加载 01–03 单文档样本；
2. 发现并加载一个 bundle 内的多份文档，每份独立执行现有 `run_extraction` 精确匹配；
3. 使用 T-100/T-101/T-102/T-105 的已入库生产能力，对补遗覆盖、未修改对照、新增条款、独立来源检索、项目事实来源和冲突消解进行确定性断言；
4. 全程使用脚本模型与内存假 Chroma collection，不访问网络、真实 LLM、Embedding、MinerU、PostgreSQL 或真实 Chroma；
5. 为后续多文档 writing A/B 保留边界，不在本卡实现。

## 2. 非目标与限制

- 不改变 01–03 的任何输入、期望抽取 JSON、单文档加载路径和单文档指标；
- 不把 04 纳入 writing runner。writing 样本发现仍要求 `writing/fixtures.json`，04 没有该目录，因此 writing 继续只有 01–03 三样本、六臂；
- 不修改 `src/` 生产代码、HTTP API、DB 结构/迁移、配置、依赖、`.gitignore`；
- 不实现通用“从任意招标文件自动识别全部跨文档条款”的能力。`TenderDocument` 没有保证金、投标有效期、工期、预付款比例等完整结构化字段，本卡又禁止修改 `src/`，所以关系层使用关系 gold 中冻结的**原文锚点**构造 `ClauseEntry`。这些锚点必须在声明文档原文中逐字归一化命中；它们是评测输入选择器，不是模型自动抽取结果；
- 因此，04 的端到端含义是“四份文档的结构化抽取 + 项目级确定性关系聚合/来源归属 + 检索作用域”离线贯通，不宣称生产链路已能自动发现所有跨文档条款，也不宣称多文档 writing 已纳入评测。

## 3. 目录与文件契约

入库目录固定为：

```text
eval/datasets/golden/04_multidoc_engineering/
├── bundle.manifest.json
├── provenance.md
├── documents/
│   ├── 01_main_tender/
│   │   ├── meta.json
│   │   ├── tender.md
│   │   ├── llm_fixtures.json
│   │   └── expected_extraction.json
│   ├── 02_addendum_01/ ...同四文件
│   ├── 03_boq/         ...同四文件
│   └── 04_drawings/    ...同四文件
└── gold/
    └── expected_multidoc_relations.json
```

每个文档目录必须且只需提供上述四个评测文件。T-095 的 `mapping.json`、`entities.json`、逐文档 `provenance.md`、`SHA256SUMS.json` 与校验报告不入库；其中 `mapping.json` 含脱敏前原值，禁止进入 tracked 目录。根 `provenance.md` 只保留合成性质、文本化形态、脱敏方法和不含原值的声明。

### 3.1 `bundle.manifest.json`

```json
{
  "kind": "multidoc_bundle_manifest",
  "schema_version": "golden/v1",
  "status": "frozen",
  "consumed_by_inrepo_code": true,
  "bundle_id": "multidocengineering01",
  "synthetic": true,
  "documents": [
    {
      "dir": "documents/01_main_tender",
      "bundle_role": "main_tender",
      "version_index": 0,
      "doc_id": "golden04mdmain01",
      "files": ["meta.json", "tender.md", "llm_fixtures.json", "expected_extraction.json"],
      "sha256": {"tender.md": "..."}
    }
  ],
  "relations_gold": "gold/expected_multidoc_relations.json"
}
```

约束：

- `schema_version=golden/v1`、`status=frozen`、`consumed_by_inrepo_code=true`；不再使用 proposal 标记；
- `bundle_id` 在 golden 集内唯一；`synthetic` 必须为 `true`；
- `documents` 按 `dir` 排序，`doc_id` 唯一，并与各 `meta.json.doc_id` 一致；
- 角色使用生产枚举 `main_tender`、`addendum`、`boq`、`drawings`、`other`；`version_index` 为非负整数；
- `files` 必须恰好是四个必需文件；`sha256` 至少覆盖 `tender.md` 与 `expected_extraction.json`，loader 对列出的哈希进行校验；
- 路径必须是 bundle 根内的相对路径，禁止绝对路径、`..` 穿越和符号链接逃逸；
- `relations_gold` 指向 bundle 根内 JSON。

### 3.2 每文档抽取契约

四份文档继续复用单文档 `meta.json`、`tender.md`、`llm_fixtures.json`、`expected_extraction.json` 结构。`meta.json` 另含 `bundle_id`、`bundle_role`、`version_index`、`synthetic=true`。`llm_fixtures.json` 由本卡补齐为按章节标题键控的固定响应，不允许空夹具或运行时调用真实模型。

每份文档分别执行 `run_extraction`，分别与自己的 `expected_extraction.json` 做稳定投影后的精确比较。任一份失败都使整个 04 样本失败，差异路径带文档目录名/`doc_id` 前缀。

## 4. 关系 Gold 与断言口径

`expected_multidoc_relations.json` 使用：

```json
{
  "kind": "multidoc_relations_gold",
  "schema_version": "golden/v1",
  "status": "frozen",
  "consumed_by_inrepo_code": true,
  "bundle_id": "...",
  "clause_overrides": [],
  "unchanged_controls": [],
  "additive_clauses": [],
  "independent_facts": [],
  "effective_view": [],
  "superseded_view": [],
  "project_fact_expectations": {}
}
```

T-095 的 `documents` 与 `future_merge_acceptance` 不再重复放入关系文件：文档归属以 manifest 为唯一来源，验收规则已由本规格和代码断言固化。原有 `clause_overrides`、`unchanged_controls`、`additive_clauses`、`independent_facts`、`effective_view` 的语义保留。

### 4.1 原文锚点校验

- `clause_overrides`：`main_quote`、`addendum_quote` 必须分别在声明文档原文中命中；合并输入的 `clause_key` 取记录值，主文档值取 `main_quote`，补遗值取 `addendum_quote`，条款引用取对应 `*_clause_ref`；
- `unchanged_controls`：`effective_quote` 必须在 owner 文档命中；合并输入值取 `effective_value`，并额外断言它是 `effective_quote` 的子串；
- `additive_clauses`：`quote` 必须在声明文档命中；`clause_key` 由本卡以确定性规则 `additive:<topic-slug>` 生成并在 gold 中显式提供，禁止运行时使用随机值或跨文档假名推断；
- `independent_facts`：`quote` 必须在声明文档命中；`fact_key` 直接作为 `ClauseEntry.clause_key`，值为 `quote`；
- 所有原文匹配复用生产 `_normalize_for_ground` 的去空白/表格分隔符口径。锚点不存在、doc_id 不属于 bundle、角色/版本与 manifest 不一致均为评测失败。

### 4.2 生效视图与覆盖留痕

调用 `build_effective_view` 后：

- `view.entries` 投影为 `{field,value,source_doc_id,basis}`，顺序和值与 `effective_view` 精确比较；忽略仅用于溯源展示的 `clause_ref`；
- `view.superseded` 投影为 `{field,value,source_doc_id,superseded_by_doc_id}`，与新增 `superseded_view` 精确比较；
- 本样本无无法裁决冲突和合并警告，因此 `view.conflicts == []`、`view.warnings == []`；
- 两条覆盖正例均须生效于补遗，主文件旧值不得留在 `entries`；四个未涉及对照继续生效；新增条款 basis 为 `additive`；清单/图纸事实 basis 为 `independent`。

### 4.3 项目事实台账与冲突消解

用四份**实际抽取产物**构造 `SourcedTender`，调用 `build_project_fact_ledger(documents, view)`，再调用 `resolve_conflicts`。`project_fact_expectations` 冻结：

- `project_name_source_doc_ids`：应聚合到项目名称事实的全部来源；
- `tender_no_source_doc_ids`：应聚合到项目编号事实的全部来源；
- `conflict_count` 与 `conflict_fact_types`：本样本为 1、`["project_name"]`；
- `resolution_entry_count` 与逐条 `resolution_entries`：本样本为 1，决策 `resolved`、原因 `confidence_tier`，选中主文件项目名（confidence=1.0），候选数 6。

该冲突的根因已定位：清单行的“项目名称 场地平整/球墨铸铁管安装/…”被既有文本规则识别为低置信度项目名候选（0.8），与 `basic.project_name` 的 1.0 候选形成异值冲突。T-105 保留全部候选并按置信度级差选中主项目名，同时产生人工复核 warning；这不是跨项目串数据，也不是无解释漂移。本卡按现状冻结该确定行为，不为消除冲突修改 `src/` 或清单原文；文本规则把清单项目名误当项目级名称的精度问题如需治理，应另立卡。

每条事实来源的 `doc_id`、`bundle_role` 必须属于 manifest，禁止跨 bundle 串数据。`view.superseded` 对可映射的基础字段过滤继续由生产函数执行；本样本的 `bid_deadline`、`bid_bond` 不在事实类型映射内，不对其臆造台账过滤断言。

### 4.4 项目级检索作用域

使用真实 `ChromaRetriever`，注入仅存在于内存的假 client/collection；collection 保存四份文档的原文片段和 `doc_id` 元数据，query 只实现本评测需要的确定性归一化子串匹配，并执行 `where.doc_id.$in` 过滤。

- 以 manifest 全部 doc_id 构造项目级检索器；
- 对每条 `independent_facts.quote` 查询，命中结果的 doc_id 去重集合必须恰好为记录的 `doc_id`，防止清单/图纸事实归错来源；
- 以 `doc_ids=[]` 构造空作用域，断言检索直接返回 `[]` 且假 collection 未被查询，杜绝退化为全库检索；
- 该假检索只替代向量数据库与 Embedding，不替代生产的作用域构造、where 生成、结果转换和空作用域短路逻辑。

## 5. Loader / Runner 契约

新增 `GoldenBundle`，`GoldenSample` 保持不变。`load_all` 返回 `GoldenSample | GoldenBundle` 列表，按顶层目录名排序；目录有 `meta.json` 时按单文档加载，有 `bundle.manifest.json` 时按 bundle 加载，二者同时存在属于配置错误。只有无效空目录时仍抛“未发现任何 Golden 样本”。

错误均转换为带样本/bundle 名和具体路径的 `ValueError` 或 `TypeError`：

- 缺少 manifest、关系文件、任一必需文档；
- manifest、meta、fixtures、关系 gold 为坏 JSON 或顶层类型错误；
- 文档缺 `tender.md` / `expected_extraction.json`；
- manifest 路径穿越、doc_id 重复、哈希不符、角色非法；
- 模型夹具缺失或耗尽：保留 `KeyError`，消息包含文档名/章节标题，不能静默空结果。

`run_sample` 对单文档行为保持不变；对 bundle 依次执行四文档、关系聚合、台账和检索。`EvalResult.name` 为顶层目录名，`actual` 包含 `documents`、`effective_view`、`superseded_view`、`project_fact_ledger`、`conflict_resolution`、`retrieval` 的可序列化投影。bundle 指标将四文档的 TP/FP/FN、证据单元、未溯源数相加后计算，作为一个顶层样本参与 macro 聚合；同时在 `documents` 指标映射中保留每文档明细。

真实 `--real` 模式仍是非门禁冒烟：bundle 内每份文档分别通过 caller factory 构造 caller；所有 doc_id 与实际产物一致才算 smoke 通过。该模式不使用脚本夹具、不比较冻结指标，也不在本卡执行。

## 6. 安全与数据来源

- 04 全部内容必须为合成数据，根 `provenance.md` 明确“合成、非真实采购项目”；
- 入库前复用 T-095 的电话、邮箱、证件、银行卡、金额上下文及 mapping/entities 原值扫描口径，要求零命中；
- 禁止 `.env`、密钥、令牌、服务器地址、`mapping.json`、原始 `entities.json`、真实公司/人员/联系方式进入 tracked golden；
- `git status` 中新增数据只能位于 `eval/datasets/golden/04_multidoc_engineering/`。

## 7. 基线变更与回滚

01–03 的每文档指标和 writing A/B 指标必须逐字不变。预期变化仅包括：

1. 新增 04 的四文档抽取结果及其字段/溯源计数；
2. 抽取 `run_all` 的顶层样本数 3→4；04 内四份文档合计 TP=93、FP=0、FN=0、证据单元 22、未溯源 0，micro 变为 TP=196、证据单元 52、未溯源 3；macro 未溯源率按四样本等权；
3. `test_eval_realmode.py` 中默认抽取真实模式报告样本数 3→4；writing 仍为 3；
4. `test_eval_metrics.py` 的聚合绝对值按上述 04 实测更新；另将 T-095 提案中“不接受联合体投标”的资格类别从“联合体”修正为现行 normalization 枚举确定产出的“其他”（仅新 04，不涉及 01–03）；
5. README/eval 文档的样本表、聚合表和能力说明。

不得为让测试转绿修改 01–03 golden、固定 LLM 响应或既有指标断言。若出现无法解释的 01–03 漂移，停止并按 T-110 升级。

回滚时移除 04 目录、恢复 loader/runner/测试/文档即可；无 DB、API、配置或迁移影响。未提交状态下按用户授权还原工作区，已提交时通过 revert 回滚。

## 8. 验收命令

```powershell
uv run --frozen ruff check api src tests scripts eval
uv run --frozen pytest -q
uv run --frozen python -m eval.harness.runner
uv run --frozen python -m eval.harness.writing_runner
git diff --check
```

另运行 `tmp_output/t110_multidoc_golden/` 下的路径/哈希/PII 扫描脚本，要求零命中。两个 eval runner 必须分别达到抽取 `4/4`（顶层样本，04 内四文档全过）和 writing `3/3` 六臂全匹配。
