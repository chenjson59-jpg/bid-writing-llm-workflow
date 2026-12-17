# eval/ — Golden Data 离线评测集

与 `tests/` 单元测试隔离的**固定样本回归基线**：用手工构造的中文合成招标文件，驱动
完整抽取链路（单元切分 → 提示词 → 归一化 → 合并 → 溯源核对），把实际产物与人工核定的
期望产物做精确比较。T-021 在本底座上叠加抽取字段指标；T-022 在每份样本下新增 `writing/` 子目录，
叠加编写阶段指标（见第 8 节）。

## 1. 合成与脱敏声明

- 全部样本为**虚构合成数据**：项目名称、编号、金额、机构名均为示例值，不对应任何真实
  采购项目、单位或人员，不含真实招标文件原文，可随仓库公开再分发；
- 样本刻意小而精（每份 3–4 章、正文数百字），目的是稳定覆盖具体工程边界，而非模拟
  真实长文档；
- 模型夹具（`llm_fixtures.json`）是**脚本化的假模型返回**，评测全程不发起任何网络请求，
  不实例化真实 DeepSeek / Embedding / MinerU。

## 2. 目录结构

```text
eval/
├── harness/                     # 评测代码（loader / runner，含单元测试见 tests/test_eval_harness.py）
├── realdata.py                  # T-060 真实 PDF 章节归一（CMap 修正/页眉切章/独立 # 标记清除，零网络）
├── desensitize.py               # T-060 确定性脱敏引擎（实体字典 + 规则，同值同码、可复跑）
├── datasets/golden/<样本>/       # 离线冻结基线（入库）
│   ├── meta.json                # doc_id、doc_type、parser、场景说明
│   ├── tender.md                # 手工构造的招标 Markdown，一级标题「# 第X章 …」分章
│   ├── llm_fixtures.json        # 按章节标题键控的假模型返回队列（抽取链）
│   ├── expected_extraction.json # 人工核定的期望 TenderDocument（稳定投影，编写链输入）
│   └── writing/                 # T-022 编写评测数据集（第 8 节；仅 01–03）
│       ├── fixtures.json                # planner/writer/reviewer/reviser 脚本夹具
│       ├── retrieval.json               # 按章节标题键控的 Fake 检索片段
│       ├── profile.json                 # 投标人资料（可空）
│       ├── config.json                  # retrieval_degraded 等开关
│       └── expected_writing_metrics.json # 人工冻结的两臂期望指标
│   （04_multidoc_engineering 为 bundle：bundle.manifest.json + documents/ 四文档
│     + gold/expected_multidoc_relations.json + provenance.md，无 writing/ 目录）
└── datasets/real/<样本>/         # T-060 真实脱敏数据集（整目录 gitignore，不入库；见 9.5）
    ├── meta.json / tender.md / llm_fixtures.json（空对象）/ expected_extraction.json
    ├── entities.json            # 显式实体字典（原值，仅本地）
    ├── mapping.json             # 原值↔假名可逆映射与计数（原值，仅本地）
    └── provenance.md            # 公告 URL、file_id、脱敏口径与 gold 边界
```

## 3. 运行方式

```powershell
uv run python -m eval.harness.runner             # 抽取链：全部样本，全匹配退出码 0，失配退出码 1
uv run python -m eval.harness.runner --out x.json   # 额外写出 JSON 报告（结果文件不入库）
uv run python -m eval.harness.writing_runner        # 编写链：01–03 三份样本两臂冻结基线（T-022）
uv run python -m eval.harness.writing_runner --out y.json
```

以上均为离线命令；真实 LLM 冒烟（`--real` / `EVAL_REAL_CALLER`，付费、非门禁、
不进 CI）见第 9 节。

pytest 的 `testpaths=["tests"]` 不收集本目录；CI 在离线测试之外单独执行本 runner。

## 4. 样本设计意图

| 样本 | 场景 | 专门覆盖的边界 |
|---|---|---|
| `01_engineering` | 工程施工，干净基线 | 5 评分因素、3 资格条件、确定性格式扫描（1 夹具 + 3 扫描）；全部 source_quote 逐字可溯源，期望 `ungrounded_fields=[]` |
| `02_goods` | 货物采购，脏数据归一化 | basic 包在 `project` 子对象、`"30分"` 字符串分值、`null` 列表、缺 name/非字典条目丢弃、预算与 1 条 quote 故意造假 → 期望 `ungrounded_fields=["预算金额","评分因素[3]"]` |
| `03_service` | 服务/培训，容错与缺字段 | 代码围栏 JSON（围栏剥离）、空对象触发重试、服务/师资类别、basic 三字段缺失为空串、1 条资格 quote 造假 → 期望 `ungrounded_fields=["资格条件[1]"]` |
| `04_multidoc_engineering` | 合成多文档项目：主文件+补遗+清单+图纸 | 一个顶层 bundle 内四份文档分别精确比对；2 条补遗覆盖、4 条未修改对照、1 条新增、12 条独立事实检索、覆盖留痕、项目事实来源与 T-105 冲突消解。关系输入使用冻结原文锚点，不是通用条款自动抽取；无 writing 臂 |

## 5. 期望文件的冻结流程（禁止盲快照）

1. 先写 `tender.md`（原文事实的唯一来源）与 `llm_fixtures.json`（含刻意构造的脏数据）；
2. 用 harness 跑出实际产物（临时目录，不写 `upload/`）；
3. **逐字段对照 `tender.md` 原文人工核定**：字段值、归一化结果、被丢弃条目、
   `ungrounded_fields`、`calls`（含重试次数）是否符合预期；
4. 确认无误后再冻结为 `expected_extraction.json`；
5. 之后任何实际/期望失配都应先判断是代码回归还是样本需要演进，不得直接改期望文件掩盖回归。

期望文件只保留稳定字段：`extraction_meta` 中的 `elapsed_seconds`、`cache_hit`、`model`、
`content_sha256` 由 runner 投影剔除（耗时与环境相关，不参与基线比较）。

## 6. 新增样本规范

- 在 `datasets/golden/` 下新建 `序号_场景/` 目录，runner 自动发现，无需改代码；
- 章节标题必须以「第X章」开头，否则不会被识别为抽取单元；
- 单章正文保持在 12000 字符以内，保证每章恰好一个抽取单元、夹具键控稳定；
- 可溯源的 `source_quote` 必须是 `tender.md` 的逐字片段（溯源核对会剔除空白后做连续匹配，
  注意句末标点也要一致）；不可溯源样本必须在 `meta.json` 场景说明中写明意图；
- 夹具按章节标题键控，值为按调用顺序消费的返回队列（可表达重试、围栏 JSON、空响应）；
- 新增样本后按第 5 节流程冻结期望文件，并在第 4 节登记设计意图。

## 7. 字段级评测指标（T-021）

精确匹配回答「产物是否与人工核定期望逐字段一致」，字段指标进一步回答「错了多少、
错在哪类字段、溯源可信度如何」。两者共用同一次离线运行，精确匹配仍是退出码唯一
依据，指标不设阈值门禁。实现见 `harness/metrics.py`，纯函数、零网络、可重复。

### 7.1 展平与比较口径

- **标量字段**（5 个基础字段）：精确相等；空串/`None`/空列表视为缺位，双方皆空
  不进统计；
- **字符串列表**（`preliminary_review`、三类 requirements、`contract_highlights`
  以及资格 `thresholds`）：按 multiset 比较，重复元素按出现次数配对；
- **对象列表**（评分因素/评分表/资格/格式条目）：按身份键配对——
  `evaluation_factors.name`、`score_table.factor`、`qualifications.requirement`、
  `bid_format_items.title`；重复身份键按出现次序第 k 个配第 k 个；配对后逐叶子
  比较，未配上的整条计元素缺失/多余；
- `doc_id`、`doc_type` 是输入回显，`extraction_meta` 是过程遥测，均不进 P/R
  （仍由精确匹配守门）；未在 schema 声明的键不参与指标。

差异标签：`missing_field`（FN）、`spurious_field`（FP）、`value_mismatch`
（FP+FN）、`element_missing`（FN）、`element_spurious`（FP）、
`type_mismatch`（FP+FN）。值不匹配对称双计数，Precision 与 Recall 同时受损。

### 7.2 未溯源字段率

直接复用生产函数 `src.extraction.extractor.ground_check`，不复制规则：

- 分母（证据单元）= 5 个非空基础标量 + 含非空 `source_quote` 的评分因素/资格；
- 分子 = 未溯源标签数；空 quote 条目不参与，仅以 `empty_quote_units` 披露；
- 无 quote 槽位的列表字段（评分表、格式条目、requirements 等）整体不参与。

### 7.3 聚合与当前锁定基线

micro 先汇总计数再算比率（按字段量加权）；macro 对各样本比率等权平均（按文档
加权）；分母为 0 时 JSON 为 `null`、终端显示 `n/a`。当前 Golden 基线锁定值：

| 样本 | TP | FP | FN | P/R/F1 | 证据单元 | 未溯源 | 未溯源率 |
|---|---|---|---|---|---|---|---|
| `01_engineering` | 47 | 0 | 0 | 1.0000 | 13 | 0 | 0.0% |
| `02_goods` | 25 | 0 | 0 | 1.0000 | 9 | 2 | 22.2% |
| `03_service` | 31 | 0 | 0 | 1.0000 | 8 | 1 | 12.5% |
| `04_multidoc_engineering`（四文档合计） | 93 | 0 | 0 | 1.0000 | 22 | 0 | 0.0% |
| micro | 196 | 0 | 0 | 1.0000 | 52 | 3 | 5.8% |
| macro | — | — | — | 1.0000 | — | — | 8.7% |

精确匹配通过时 P/R 必然为 1.0；指标的区分度由 `tests/test_eval_metrics.py`
中的手写故障注入用例保证，而非由 Golden 现状证明。

04 的项目台账另有 1 个已解释冲突：清单行“项目名称 …”被文本规则识别为 0.8 置信度的
项目名候选，与主文件 1.0 的 `basic.project_name` 形成异值；T-105 保留候选并按置信度
选中主项目名。该冲突属于事实台账/冲突消解评测内容，不计入抽取字段 TP/FP/FN，也不等于
`EffectiveView.conflicts`（后者仍为空）。

### 7.4 JSON 报告（`--out`）

`--out` 写出版本化信封（T-020 的裸列表格式已升级，报告文件不入库、无外部契约）：

```json
{
  "schema_version": 1,
  "samples": [
    {"name": "...", "passed": true, "diffs": [],
     "field_metrics": {"counts": {"tp": 0, "fp": 0, "fn": 0},
                       "precision": null, "recall": null, "f1": null,
                       "issues": [],
                       "grounding": {"evidence_units": 0, "ungrounded": 0,
                                     "ungrounded_rate": null,
                                     "ungrounded_fields": [],
                                     "empty_quote_units": 0}},
     "actual": {}}
  ],
  "aggregate": {"micro": {}, "macro": {},
                "grounding": {"micro": {}, "macro": {}}}
}
```

同一结果两次序列化字节一致；报告不含时间戳、随机数或环境相关字段。

### 7.5 防止篡改期望文件制造指标

1. 指标逻辑测试全部使用内联手写数据，改 `expected_extraction.json` 影响不到断言；
2. Golden 锁定测试固定 TP 47/25/31/93、micro 196、未溯源 3/52 等绝对值，期望
   文件被改时精确匹配或锁定数值至少一处变红；
3. 每个单文档重算 `ground_check` 的结果必须与期望文件中的
   `extraction_meta.ungrounded_fields` 一致；bundle 按 `doc_id:字段` 展开核对，
   无法虚构溯源状态；
4. harness 对数据集只读，仓库不存在写期望文件的代码路径；期望文件变更仍须走
   第 5 节人工冻结流程。

## 8. 编写阶段评测指标（T-022）

编写评测复用同一份合成招标场景：以已冻结的 `expected_extraction.json` 构造
`TenderDocument` 作为编写链输入（不重跑抽取），用脚本化假模型与 Fake 检索驱动生产函数
`plan_sections → run_write_pipeline → build_report`。禁止调用
`src/pipeline.py::run_bid_writer`（硬构造 Chroma 并写 `upload/`）；全程零网络、
不碰 `chroma_db/`、不写 `upload/`，固定 `max_concurrency=1`。

### 8.1 A/B 两臂口径

代码中不存在 simple/advanced 模式，A/B 只是评测标签，差异仅有 `max_revisions`：

| 臂 | 固定参数 | 含义 |
|---|---|---|
| `A_single_pass` | `max_revisions=0, min_score=75, top_k=6, target_words=1200, max_sections=0` | 单轮直写：writer + 一次 reviewer 打分，零修订 |
| `B_review_revise` | 同上，仅 `max_revisions=1` | 最多一轮「评审—修订—复评」闭环 |

两臂使用同一套夹具与 Fake 检索、各自独立的 caller 队列与计量器。

### 8.2 夹具键控与失败语义

- `fixtures.json` 键：`"planner"`（单元素队列）、`"writer:<标题>"`、
  `"reviewer:<标题>"`、`"reviser:<标题>"`；角色由 system 消息固定字样识别，标题取
  user 消息首行 `章节标题：...`；
- `json_mode` 守卫：planner/reviewer 必须为 JSON 模式，writer/reviser 必须为文本模式，
  不符抛 `TypeError`；夹具缺键/耗尽、角色或标题无法解析均显式抛错，不静默兜底；
- planner 异常会被生产 `_planner_llm` 吞掉并回退确定性大纲，runner 在 `plan_sections`
  后校验 planner 队列恰好消费 1 次，否则 `RuntimeError` 失败；
- `retrieval.json` 按章节标题键控（planner 夹具统一把 `retrieval_query` 写成标题）；
  键缺失抛 `KeyError`，键存在但值为 `[]` 表示检索无命中（用于 CITE_EMPTY 边界）；
- 响应内的 `usage` 为合成 token，逐次可复现；`duration_ms` 是易变字段，投影时剔除，
  不进信封与冻结基线。

### 8.3 指标公式（全部复用生产口径，不另立规则）

- **三层覆盖率**：直接取 `coverage_summary` 的 plan/body/evidence，
  `rate = covered / total`，分母 0 为 `null`；
- **引用有效率（章节级）**：含引用标记的章节为分母，无任何 `CITE_*` 错误的章节为分子；
  `QUOTE_FORBIDDEN` 不计入引用失效；
- **规则违规数**：`rule_error_sections`（出错章节数）、`rule_total_errors`（错误条数）、
  `rule_errors_by_code`（四码固定键：`CITE_EMPTY/CITE_OUT_OF_RANGE/CITE_DOC_MISMATCH/
  QUOTE_FORBIDDEN`，零命中为 0）；
- **无依据信号 `ungrounded_signals`**：正文已覆盖但证据层未覆盖的评分因素（确定性代理
  指标，**不是幻觉检测**，离线无语义 ground truth）；
- **占位符 P/R/F1**：以冻结文件显式声明的 `expected_placeholders.present/absent` 为期望，
  实际集合取生产 `BidReport.placeholders`；`TP=实际∩应出现`、`FN=应出现−实际`、
  `FP=实际−应出现`（含禁现占位，不重复计数），`forbidden_hits=实际∩禁现`；
- **成本**：`calls` 与三类 token 进基线；单价固定 0，不估算费用；
- **A/B 差值**：仅对显式声明的整数字段（调用数、token、修订数、规则错误数、占位符
  TP/FP/FN、三层 covered 数）做 B−A，比率字段并排比较不做差。

### 8.4 样本边界意图与锁定基线

| 样本 | 刻意构造的边界 |
|---|---|
| `01_engineering` | 干净基线：合法同 doc 引用、5 个 placeholder 章节零模型调用；B 臂施工组织设计初评 70 分触发一轮修订，复评 88 分 |
| `02_goods` | 2 条片段却输出 `[3]`（越界）、片段混入外 doc_id（错 doc）、正文「让利 5%」（报价禁令） |
| `03_service` | `retrieval_degraded=true`，培训方案无片段却输出 `[1]`（CITE_EMPTY）；师资配置 writer 故意产出禁现占位符 |

锁定基线（合成 token，逐次可复现）：

| 样本 | 臂 | 调用 | token | 修订 | 计划/正文/证据覆盖 | 引用有效率 | 规则错误 | 无依据信号 | 占位符 P/R/F1 |
|---|---|---|---|---|---|---|---|---|---|
| `01_engineering` | A | 7 | 1710 | 0 | 5/4/4 | 100.0% | 0 | 0 | 1.0000/1.0000/1.0000 |
| `01_engineering` | B | 9 | 2230 | 1 | 5/4/4 | 100.0% | 0 | 0 | 1.0000/1.0000/1.0000 |
| `02_goods` | A/B | 7 | 1710 | 0 | 4/3/2 | 66.7% | 3（越界/错 doc/报价禁令各 1） | 1（技术参数响应情况） | 1.0000/1.0000/1.0000 |
| `03_service` | A/B | 7 | 1710 | 0 | 4/3/2 | 66.7% | 1（CITE_EMPTY） | 1（培训方案） | 0.7500/1.0000/0.8571 |

聚合：A 臂 21 次调用 / 5130 token，B 臂 23 次 / 5650 token、总修订 1；macro 引用有效率
77.78%，占位符 macro P/R/F1 = 0.9167/1.0000/0.9524；02/03 的 A/B 差值全 0，仅 01 的 B 臂
增量为调用 +2、token +520、修订 +1。

### 8.5 冻结流程与防篡改

冻结遵循第 5 节「禁止盲快照」：先构造夹具与 Fake 检索并登记边界意图，再跑实际指标，
逐项目人工核对章节清单、角色调用数（按队列消费推算）、token 合计、规则码、覆盖缺口、
占位符集合与 A/B 差值，确认后才写入 `expected_writing_metrics.json`。本次冻结中夹具一次
通过人工核对、未返工；冻结前修复了 runner 终端渲染的两个 dict 属性访问缺陷（不影响指标
计算与比较）。

防篡改措施：

1. 指标纯函数与故障注入测试全部使用内联数据（`tests/test_eval_writing_metrics.py`），
   改数据集期望影响不到这些断言；
2. Golden 锁定测试固定调用数、token、规则码计数、占位符 TP/FP、A/B 差值与聚合绝对值，
   期望文件被改时冻结比较或锁定数值至少一处变红；
3. harness 对数据集只读，仓库不存在写期望文件的代码路径（冻结脚本只在系统临时目录运行）；
4. 信封 `{"schema_version": 1, "kind": "writing_eval", ...}` 与抽取信封独立，同一结果
   两次序列化字节一致，全匹配退出码 0，任一臂失配退出码 1。


## 9. 真实 caller / 真实检索模式（T-054、T-058，手动评测，不进 CI）

前述各节都是**离线冻结基线**：脚本夹具、零网络、精确匹配门禁。真实 LLM 输出非确定，
不能做逐字段门禁，因此另设显式开关的真实模式，与离线模式共用同一 runner、同一套
指标函数，只替换模型调用层与检索层。T-054 接入真实 LLM caller，T-058 接入真实
Embedding + 运行级隔离临时 Chroma，两个开关可自由组合。

### 9.1 启用方式与开关

```powershell
# CLI 旗标（优先）
uv run python -m eval.harness.runner --real
uv run python -m eval.harness.writing_runner --real --out tmp_output/writing-real.json

# T-058 真实检索（仅编写 runner；可单独使用或与 --real 组合）
uv run python -m eval.harness.writing_runner --real-retrieval --out tmp_output/writing-rr.json
uv run python -m eval.harness.writing_runner --real --real-retrieval  # 全真实链路

# 或环境变量：真值 1/true/yes/on（大小写不敏感），假值 0/false/no/off/空串
$env:EVAL_REAL_CALLER = "1"        # LLM 开关
$env:EVAL_REAL_RETRIEVAL = "1"     # 检索开关（仅编写 runner 读取）
uv run python -m eval.harness.writing_runner
```

四种组合：

| LLM | 检索 | 行为 |
| --- | --- | --- |
| 离线（默认） | 离线夹具（默认） | 冻结基线，精确匹配门禁 |
| `--real` | 离线夹具（宽松降级） | T-054 真实 LLM 冒烟 |
| 离线脚本 | `--real-retrieval` | 真实 Embedding/Chroma 的低成本管道冒烟，planner 守门仍开启 |
| `--real` | `--real-retrieval` | 全真实 RAG 链路 |

- 默认（无旗标、无环境变量）始终离线；CI 工作流不设置任何真实模式开关，并有测试
  守护 `.github/workflows/ci.yml` 不得出现 `--real` / `--real-retrieval` /
  `EVAL_REAL_CALLER` / `EVAL_REAL_RETRIEVAL`；
- 环境变量取值非法时启动即报错，避免拼写错误导致意外触网；抽取 runner 无检索环节，
  不读取也不报错 `EVAL_REAL_RETRIEVAL`；
- 密钥只从本地 `.env` / 环境变量经 `src.config.settings` 读取，真实 LLM 模式不读取
  `llm_fixtures.json` / `writing/fixtures.json` 的脚本输出。

### 9.2 语义与退出码

- **非门禁冒烟**：判定标准仅为链路无异常、产物可序列化、`doc_id` 与样本一致、指标
  可计算；与冻结期望的差异作为**信息性 diff**（截断前 20 条）写入报告，不决定退出码，
  也不会回写任何 golden 文件；
- 退出码：`0` 冒烟全通过；`1` 运行期失败（401/429/超时/非法 JSON 等，异常类型与
  消息按样本落报告，不回退夹具、不跳过样本）；`2` 配置错误（缺 `DEEPSEEK_API_KEY` /
  `EMBEDDING_API_KEY` 或模式参数非法）；
- 真实调用为**付费 HTTPS 请求**：`--real` 触达 DeepSeek 文本模型，`--real-retrieval`
  触达 Embedding API；两种模式都不触达 MinerU，不写 `upload/`、生产 `chroma_db/`、
  `logs/`。

### 9.3 编写链的两种检索模式

- 夹具模式（默认或仅 `--real`）：使用样本内 `retrieval.json` 离线夹具。真实 planner
  生成的章节标题不固定，未命中夹具键时按检索降级处理（返回空列表、报告记录
  `retrieval_misses` 与 `retrieval_degraded=true`），不抛 `KeyError`。
- 真实检索模式（`--real-retrieval`，T-058）：把样本 `tender.md` 经生产
  `chunk_document → ingest_document` 入库到**运行目录下的隔离临时 Chroma**
  （`<run_dir>/<sample>/chroma/`），复用生产 `ChromaRetriever` 并按 `doc_id` 过滤；
  生产检索「失败静默降级为空列表」的语义在评测中由 `GuardedRetriever` 转为**显式
  冒烟失败**，同时统计 `zero_hit_queries`。入库前校验 `meta.json` 与 writing 数据的
  `doc_id` 一致，不一致直接失败。报告每臂含 `retrieval` 子对象（`mode/indexed_chunks/
  degraded/zero_hit_queries/chroma_dir`），与夹具模式字段互不混用。临时库不会写入
  生产 `chroma_db/`，也不自动删除，供人工复查后随 `tmp_output/` 清理。

### 9.4 产物位置

全部产物落在 `tmp_output/eval-real/<prefix>-<UTC时间戳>[-n]/`（`tmp_output/` 已
gitignore，同秒运行自动加 `-2/-3` 后缀）：

- 抽取：`extraction_real_report.json` + 每样本 `<name>/extraction.actual.json`；
- 编写：`writing_real_report.json` + 每样本每臂 `<name>/<arm>.metrics.json`（含真实
  token 用量、A/B 差值、检索降级或真实检索统计）；真实检索模式另在
  `<name>/chroma/` 落隔离临时向量库；
- `--out` 额外写一份报告副本到指定路径。报告信封 `kind` 分别为
  `extraction_real_eval` / `writing_real_eval`，`mode=real`，与离线信封版本独立。

### 9.5 真实脱敏数据集（T-060，`eval/datasets/real/`，仅本地、仅 `--real`）

W-1 真实评测基线的样本来自公开招标文件，经本地工具链处理后整目录 gitignore，
**不随仓库分发、CI 永不触达**：

```powershell
# 1) 真实 PDF → 8 章 H1 markdown（eval/realdata.py，零网络）
uv run --frozen python -m eval.realdata --pdf "招标文件/<file>.pdf" --out tmp_output/raw.md
# 2) 确定性脱敏（eval/desensitize.py；假名同值同码，跨进程可复跑）
uv run --frozen python -m eval.desensitize --input tmp_output/raw.md `
  --entities eval/datasets/real/<sample>/entities.json `
  --out eval/datasets/real/<sample>/tender.md `
  --mapping eval/datasets/real/<sample>/mapping.json
# 3) 仅能以真实 caller 模式冒烟（非门禁；离线 GoldenCaller 对空夹具会显式 KeyError）
uv run --frozen python -m eval.harness.runner --real --datasets-dir eval/datasets/real
```

- 脱敏口径：机构/地址/联系人/电话/邮箱/项目编号/金额替换为「【类别+字母】」稳定假名，
  评分分值、技术参数、合同通用条款与章节结构保留；`mapping.json` 可逆但仅存本地，
  残留扫描（电话/邮箱/证件/银行卡规则）须为零，法规年份、技术参数等数字保留需人工复核；
- gold 约束：`expected_extraction.json` 只依据脱敏后 `tender.md` 人工标注，所有标量与
  source_quote 必须通过与生产 `ground_check` 同口径的逐字溯源断言，缺位留空、不臆造；
- 指标语义与 9.2 一致：真实 LLM 输出非确定，只做字段级 P/R/F1 与信息性 diff，
  不做精确匹配门禁，不回写 golden；首份样本的实测基线与已知缺口见
  `docs/specs/2026-12-06-t060-real-tender-desensitization-gold.md` 第 6.1 节。
