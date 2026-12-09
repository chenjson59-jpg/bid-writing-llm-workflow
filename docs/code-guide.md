# 代码阅读指南与核心调用链

> 2026-11-13 按当前实现修订。定位：帮助第一次接触仓库的人快速建立代码地图，再沿实际调用链深入。
>
> 本文负责“从哪里开始读、核心函数怎样串起来”；算法推导、完整接口字段和架构图由配套文档负责，避免多份文档重复维护同一细节。

## 1. 先建立四个正确认知

1. **当前不是自主多 Agent 框架。** Planner、Writer、Reviewer、Reviser 是职责固定的函数节点，流程预先定义；章节并发由标准库 `ThreadPoolExecutor` 实现，没有接入 LangGraph，也没有运行时自主选工具。
2. **业务引擎在 `src/`，入口层不只一个。** CLI 直接调用 `src/pipeline.py`；浏览器/Electron 经 FastAPI 和任务后端执行；`src/tasks.py` 是后台任务与流水线之间的适配层。
3. **HTTP 的“解析任务”可以执行三个阶段。** `run_parse_task` 根据请求选项串联解析、结构化抽取和向量入库；CLI 的 `parse`、`extract`、`ingest` 则分别对应 `run_parse`、`run_extract`、`run_ingest`。
4. **模型评分不等于合规结论。** Reviewer 只做语义评审；引用、报价禁令、事实口径和覆盖状态由确定性规则计算。生成后的 `sections/index.json` 是章节编辑、锁定和重写的事实来源，不能只改 `bid.md`。

## 2. 最快的阅读路线

### 2.1 只有 20 分钟

按顺序读以下内容，先不求覆盖所有分支：

| 顺序 | 阅读对象 | 必须看懂的内容 |
|---|---|---|
| 1 | 本文第 3～5 节 | 入口、数据流、产物目录和四层代码职责 |
| 2 | `src/pipeline.py` | `run_parse`、`run_extract`、`run_ingest`、`run_bid_writer` 四个总装函数 |
| 3 | `src/tasks.py` + `api/dispatch.py` | 一个 HTTP 请求怎样变成任务，任务状态怎样返回 |
| 4 | `src/bid_writer/graph.py` + `workflow.py::run_section_workflow` | 章节扇出，以及写作→评审→有限修订→保留较佳草稿 |
| 5 | `frontend/src/App.tsx` | 页面切换、全局任务集合和统一轮询 |

### 2.2 有一小时

在 20 分钟路线后补充：

- `src/extraction/extractor.py`：按章切单元、模型调用、JSON 容错、合并与溯源；
- `src/vectorstore/ingest.py` + `retrieval.py`：幂等入库、按 `doc_id` 检索和显式降级；
- `src/bid_writer/rules.py` + `coverage.py` + `facts.py`：不依赖模型的质量检查；
- `src/bid_writer/sections.py`：生成后的章节编辑、锁定、重写和产物重建；
- `frontend/src/lib/task_state.ts`：多任务状态转移的纯函数。

### 2.3 配套文档怎么选

| 文档 | 适合解决的问题 |
|---|---|
| [architecture.md](architecture.md) | 业务边界、模块职责、组件图、端到端时序、开发与验证流程 |
| [core-code-walkthrough.md](core-code-walkthrough.md) | 沿关键函数和精简代码片段理解主链路，适合完成代码地图后精读 |
| [algorithms.md](algorithms.md) | 解析/抽取/检索算法，以及投标编写逐阶段代码精读 |
| [api-contract.md](api-contract.md) | HTTP 字段、任务状态、JSON/文件产物、安全约束和故障排查 |
| [tech-decisions.md](tech-decisions.md) | 技术选型、ADR、依赖版本和运行时拓扑 |
| [deployment.md](deployment.md) | Redis、API、Celery worker 的单机部署与验证 |
| [../README.md](../README.md) | 安装、启动、命令行和演示入口 |

建议先用本文定位代码，再查上述文档，不要从数千行架构文档开始顺序硬读。

## 3. 一张图看懂运行链路

```text
React 页面
  → frontend/src/api.ts
  → api/routes.py / api/library.py
  → api/dispatch.py                 CeleryBackend 或 LocalBackend
  → src/tasks.py                    进度、轨迹、历史摘要、Celery 包装
  → src/pipeline.py                 业务总装
      ├─ parsing                    PDF → ParsedDocument
      ├─ extraction                 ParsedDocument → TenderDocument
      ├─ vectorstore                文档 → Chroma 片段 / 检索证据
      └─ bid_writer                 规划 → 分章写作 → 汇总与导出
  → upload/ + chroma_db/ + 数据库任务历史

CLI：src/cli/* → src/pipeline.py（不经过 HTTP 和任务后端）
```

产物与标识：

```text
upload/
  files/                         源 PDF
  parsed/<doc_id>/
    content.md                   归一化全文
    manifest.json                章节、页码、解析器与告警
    extraction.json              结构化招标要点
    extraction_parts/            抽取单元缓存
  images/<doc_id>/               图片
  bids/<doc_id>-<时间戳>/
    outline.json                 章节计划
    sections/index.json          章节顺序、计划、分数、锁定状态
    sections/*.md                可独立编辑的章节正文
    facts.json                   全局事实表
    bid.md / bid.docx            汇总产物
    report.json                  覆盖、规则、占位符、用量等报告
chroma_db/                       本地 Chroma 数据
```

- `doc_id`：源 PDF 完整内容 SHA-256 的前 16 位，定位解析产物和向量片段；
- `job_id`：一次后台任务的 UUID，由 `api/dispatch.py` 生成；
- `bid_id`：`<doc_id>-<时间戳>` 形式的目录名，定位一轮编写产物。

## 4. 仓库代码地图

| 目录/文件 | 职责 | 改动时优先看的测试 |
|---|---|---|
| `src/config.py`、`src/errors.py` | 配置、路径、业务异常与 CLI 退出码 | `test_config.py`、`test_errors.py` |
| `src/pipeline.py` | 同步业务流水线总装与产物加载 | `test_pipeline.py`、`test_e2e.py` |
| `src/parsing/` | PDF 书签、云端/本地解析、分片、统一组装 | `test_toc.py`、`test_splitter.py`、`test_builder.py`、`test_local_parser.py`、`test_mineru_client.py` |
| `src/extraction/` | 按章 map-reduce 抽取、归一化、溯源、模型适配 | `test_extraction.py`、`test_prompts.py` |
| `src/vectorstore/` | 分块、Embedding、幂等入库、共享检索 | `test_vectorstore.py` |
| `src/bid_writer/` | 章节规划、写作、评审、修订、质量检查、导出与后处理 | `test_bid_writer*.py` 及对应专项测试 |
| `src/tasks.py`、`api/dispatch.py` | 四类任务执行、进度、状态视图、取消与后端切换 | `test_api.py`、`test_progress_callbacks.py` |
| `api/routes.py`、`api/library.py` | 上传与任务接口、文档库、历史、章节、资料与项目接口 | `test_api.py`、`test_bidder_profile.py`、`test_projects_api.py` |
| `src/db/`、`migrations/` | SQLAlchemy 模型、异步会话、仓储与资料清理；Alembic 迁移链 `0001_baseline` → `0002_projects` | `test_db.py`、`test_profile_sanitize.py`、`test_project_repository.py`、`test_alembic_*.py` |
| `src/observability.py` | job trace、阶段耗时和运行指标 | `test_observability.py` |
| `src/cli/` | `doctor`/`parse`/`extract`/`ingest`/`inspect`/`write` 薄命令壳 | `test_cli.py` |
| `frontend/src/` | React 页面、API 类型与请求、任务状态和展示逻辑 | `frontend/tests/` |
| `frontend/electron/` | 桌面主进程、preload、可信地址和本地路径边界 | `frontend/tests/electron_trust.test.ts` |
| `eval/` | 真实产物规格的冻结样本评测，不属于单元测试 | `test_eval_*.py` |

## 5. 核心代码详解

### 5.1 先读数据契约，再读流程

| 文件 | 核心类型 | 在链路中的作用 |
|---|---|---|
| `src/parsing/models.py` | `TocEntry`、`Section`、`ParseStage`、`ParsedDocument` | 描述目录树、章节页码、解析中间态和最终解析产物 |
| `src/extraction/schema.py` | `TenderDocument` | 提供项目名称、评分因素、资格条件、投标格式等编写输入；`extraction_meta.ungrounded_fields` 记录未通过原文核对的字段 |
| `src/bid_writer/schema.py` | `BidderProfile`、`SectionPlan`、`SectionDraft`、`WriteOptions`、`BidReport` | 贯穿规划、写作、报告和章节后处理 |
| `api/schemas.py` + `frontend/src/types.ts` | HTTP 请求/响应与 TypeScript 类型 | 后端契约和前端消费必须同步修改 |

章节策略只有三种新值：

- `generate`：检索后由 Writer 生成长正文；
- `llm_fill`：仍经过 Writer 和检索，按短章节要求填写，不是确定性模板替换；
- `placeholder`：直接生成 `【待填写：…】`，不调用模型。

`fill_template` 只作为旧数据反序列化别名归一到 `llm_fill`，新代码不得再写出。

### 5.2 文档接入：`pipeline.py` → parsing / extraction / vectorstore

#### 解析

```text
run_parse(pdf_path)
  → 计算 doc_id，复用已有产物（force 时重跑）
  → 复制源文件，读取 PDF 书签
  → _do_parse
      ├─ MinerU：splitter 分片 → mineru_client 上传/轮询/下载
      └─ auto 模式云端失败时回退 local_parser
  → builder.assemble / merge_mineru
  → content.md + manifest.json + images/
```

重点不是记住每个正则，而是看清：**书签和页码形成章节骨架，云端与本地结果最后统一为 `ParsedDocument`。** 无书签、目录页、跨分片页码等细节见 `algorithms.md` 第 2～5 节。

#### 结构化抽取

`src/extraction/extractor.py::run_extraction` 的主干是：

1. `build_units` 按章节和重点路由构造抽取单元，长文本继续切分；
2. `_extract_unit` 调用注入的 `ModelCaller`，处理非法 JSON、空结果和 `finish_reason=length`；
3. `merge_partials` 合并列表和字典，再执行格式条目兜底与字段归一化；
4. `ground_check` 对关键结果做原文核对，不能确认的字段进入 `ungrounded_fields`；
5. 单元结果缓存到 `extraction_parts/`，最终写入 `extraction.json`。

测试应注入 Fake caller，不需要真实 DeepSeek。

#### 入库与检索

- `chunking.py::chunk_document`：按章节组织检索块；
- `ingest.py::ingest_document`：新增/变化块先 upsert，再删除同 `doc_id` 的过期块，未变化块不重复嵌入；
- `retrieval.py::ChromaRetriever`：按集合和 `doc_id` 查询，进程内共享检索器并用锁串行化 Chroma 查询；
- 集合缺失、Embedding 或查询异常时返回空列表，同时设置 `degraded=True`，最终透传到 `report.json`，不能描述成“有原文依据”。

### 5.3 标书生成：先看 `run_bid_writer`，再下钻

`src/pipeline.py::run_bid_writer` 是编写链路的总装，当前顺序如下：

```text
读取 extraction.json
  → BidderProfile / WriteOptions 归一化
  → build_fact_ledger                 构建确定性事实表
  → infer_profile_schema              推断资料表单与提示词所需字段
  → plan_sections                     LLM Planner + 确定性大纲兜底 + 归一化
  → ChromaRetriever                   绑定当前 doc_id
  → run_write_pipeline                章节检索与并发写作
  → assemble_markdown / build_report  汇总正文与质量报告
  → outline/facts/sections/bid.md     落盘
  → markdown_to_docx                  可选；失败保留其他产物并记录 warning
  → report.json                       最后写入用量、选项与路径
```

两个关键下钻点：

- `graph.py::run_write_pipeline`：先为各章节准备检索结果，再用线程池执行 `run_section_workflow`；进度消息只在主线程消费 future 时聚合，避免 worker 线程交叉写进度。
- `workflow.py::run_section_workflow`：非占位章节执行 Writer → Reviewer → 最多 `max_revisions` 次 Reviser/Reviewer；只有修订后语义评分不下降才替换当前较佳草稿，最后执行确定性规则检查。Reviser 仍接收章节计划、招标要点、资料和检索证据。

`prompts.py` 只负责构造提示词，`workflow.py` 负责角色流程，`graph.py` 负责并发，三者不要混改。完整逐行说明见 `algorithms.md` 第二部分。

### 5.4 质量检查：模型语义与确定性规则分开

| 文件 | 做什么 | 不能把它理解成什么 |
|---|---|---|
| `workflow.py::_reviewer` | 输出语义分数、覆盖点、问题和建议 | 不能证明引用合法或内容合规 |
| `rules.py::check_section_rules` | 检查引用越界、无检索却引用、跨 `doc_id` 片段、具体报价/让利、占位符和事实冲突 | 不是另一个 LLM 评审 |
| `facts.py::build_fact_ledger` | 从抽取结果构建预算、保证金、工期、有效期、项目名/编号等事实及来源 | 不做有业务假设的日期/单位换算，也不生成新事实 |
| `coverage.py::compute_evaluation_coverage` | 分别计算计划、正文、证据三层覆盖和缺口 | 三层不能合并为一个“覆盖率” |
| `assembly.py::build_report` | 汇总章节、规则、覆盖、占位符、检索降级和事实检查摘要 | 不用模型分数覆盖规则错误 |

### 5.5 生成后的四条路径

| 用户动作 | 核心入口 | 关键行为 |
|---|---|---|
| 补写未覆盖评分因素 | `supplement.py::run_supplement` | 还原旧草稿，只针对缺口新增补写章节，生成一份关联原 `bid_id` 的新产物 |
| 编辑/锁定章节 | `sections.py::save_section` | 更新 `sections/`，通过 `rebuild_artifact` 重建 Markdown、Word 和报告 |
| 重写章节 | `sections.py::rewrite_sections` | 复用原编写参数，只处理目标且未锁定章节，原地更新当前产物 |
| 填充占位符 | `sections.py::fill_placeholders` | 确定性替换用户提供的值，跳过锁定章节并重建产物；不是自由生成 |

旧产物没有 `sections/` 时，`ensure_sections` 会从 `bid.md` 和 `outline.json` 反推补齐。修改章节相关逻辑时，必须同时考虑正文、索引、报告和 Word 的一致性。

### 5.6 HTTP 与后台任务：四条任务类型，一套任务视图

#### 请求路径

```text
POST /api/parse、POST /api/bids、POST /api/bids/{bid_id}/supplement、
POST /api/bids/{bid_id}/sections/rewrite
  → api/routes.py 校验
  → api/dispatch.py 生成 job_id、写任务历史、选择后端
  → Celery worker 或 local ThreadPoolExecutor
  → src/tasks.py 的 run_*_task
  → 业务流水线
  → GET /api/jobs/{job_id} 获取统一 JobStatus
```

任务类型为 `parse`、`bid`、`supplement`、`rewrite`。占位符填充、资料 CRUD、抽取结果校正等同步接口不另建后台任务类型。

#### 两个后端

- `CeleryBackend`：Redis 保存任务标记，Celery 结果后端保存执行状态与进度；worker 必须单独启动；
- `LocalBackend`：进程内字典和线程池，适合本地开发/测试，重启后内存任务视图丢失；取消运行中任务是标记取消并丢弃结果，不等于强杀线程。

`api/jobs.py::map_state` 负责 Celery 状态映射。`src/tasks.py::ProgressReporter` 以 0.5 秒节流、最多保留最近 50 条进度，上报失败不阻断业务。`src/observability.py` 的 job trace 用来定位失败阶段和异常类型。

#### 其他接口

- `api/library.py`：扫描磁盘上的解析与标书产物，提供文档库、抽取校正、预览和白名单下载；
- `api/routes.py`：健康、指标、取消/重试、资料 CRUD、文档/标书删除及章节操作；
- 删除文档涉及文件、向量和数据库记录，向量清理失败不能静默当作删除成功；
- 失败任务重试依赖数据库中的原参数，记录缺失或数据库不可用时可能返回 404。

### 5.7 数据库不是主产物存储

`src/db/models.py` 当前定义四张表：`TaskHistory`、`BidderProfile`、`Project`、`ProjectDocument`（库表名依次为 `task_history`、`bidder_profile`、`project`、`project_document`），Alembic 迁移链为 `0001_baseline` → `0002_projects`（脚本在 `migrations/`）。解析文件、标书正文与报告仍在文件系统，向量仍在 Chroma。

阅读顺序：`session.py`（引擎、会话、跨事件循环隔离）→ `repository.py`（任务/资料仓储）→ `profile_sanitize.py`（资料敏感字段清理）。多数历史写入和查询采用尽力而为策略并记录 warning，不能据此推断所有资料写接口都会成功；重试、历史空列表等接口表现要看 `routes.py` 和测试。

### 5.8 前端与 Electron：状态集中在 `App.tsx`

推荐阅读顺序：

1. `frontend/src/types.ts` 与 `api.ts`：先对齐 HTTP 契约和统一错误处理；
2. `frontend/src/lib/task_state.ts`：理解 `TrackedJob`、任务集合、页面选中状态和终态转移；
3. `frontend/src/App.tsx`：全局 `jobs`、两个页面通道的 `selection`、1.5 秒统一 poller 和 `GlobalTaskBar`；poller 有在途锁，终态停止请求但保留任务行；
4. 页面组件：`UploadPage`（上传）、`LibraryPage` + `ExtractionEditor`（文档库与抽取校正）、`WritePage`（资料与编写）、`HistoryPage`（历史）、`ResultView`（结果与章节操作）、`PlaceholderWorkbench`（占位符填充）；
5. `frontend/src/lib/bid_quality.ts` 和 `placeholder_workbench.ts`：结果风险展示、占位符聚合与资料复用判断；
6. `frontend/electron/main.cjs`、`preload.cjs`、`trust.cjs`：桌面 IPC、本地路径白名单和可信下载 origin。

任务状态逻辑已集中到 `App.tsx` 和 `frontend/src/lib/task_state.ts`，不要再查找旧版指南中的独立 hooks 文件。当前也没有前端路由/全局状态库；页面切换由 `App.tsx` 的 `tab` 状态控制，跨页任务状态由全局任务集合维持。

## 6. 按改动目标快速定位

| 要改什么 | 先读 | 重点回归 |
|---|---|---|
| PDF 解析或页码 | `pipeline.py::run_parse`、`parsing/` | `test_toc.py`、`test_splitter.py`、`test_builder.py`、`test_local_parser.py`、`test_mineru_client.py` |
| 抽取字段或提示词 | `extraction/schema.py`、`extractor.py`、`prompts.py` | `test_extraction.py`、`test_prompts.py` + 抽取 eval |
| 分块、向量或引用 | `vectorstore/`、`bid_writer/rules.py` | `test_vectorstore.py`、`test_rules.py`、`test_coverage.py` |
| 大纲或章节策略 | `workflow.py::plan_sections`、`schema.py` | `test_strategy.py`、`test_bid_writer.py` + 编写 eval |
| 写作/评审/修订 | `workflow.py`、`prompts.py`、`graph.py` | `test_bid_writer.py`、`test_prompts.py` + 编写 eval |
| 覆盖、事实或合规 | `coverage.py`、`facts.py`、`rules.py`、`assembly.py` | `test_coverage.py`、`test_facts.py`、`test_rules.py` |
| 章节编辑/重写/占位符 | `sections.py`、`api/routes.py`、结果页组件 | `test_sections.py`、`test_api.py`、占位符前端测试 |
| 任务状态或新增任务类型 | `routes.py`、`dispatch.py`、`tasks.py`、`jobs.py`、前端 `task_state.ts` | 后端 API/进度测试 + 前端多任务/终态测试 |
| 页面交互 | `App.tsx`、对应页面和 `lib/` 纯函数 | 对应 Vitest + `npm run build`，布局问题另做真实视口验证 |
| 数据库或资料 | `db/`、`migrations/`、`api/schemas.py`、资料与项目接口 | `test_db.py`、`test_bidder_profile.py`、`test_profile_sanitize.py`、`test_project_repository.py`、`test_projects_api.py`、`test_alembic_*.py` |

## 7. 调试时先看哪里

1. **任务一直 pending/running**：看 `/api/health` 的队列与 worker 状态，再看 `api/dispatch.py` 当前后端；local 模式不需要 Celery worker。
2. **任务失败**：先查 `/api/jobs/{job_id}` 的 `error_type`/`error`，再查 `/api/jobs/{job_id}/trace` 定位阶段，不要先改提示词。
3. **没有检索依据**：看 `report.json::retrieval_degraded`、Chroma 集合和片段 `doc_id`，再看 `ChromaRetriever` 是否降级。
4. **评分因素显示未覆盖**：分别检查 `coverage_summary` 的 plan/body/evidence 三层，不要只看一个总数字。
5. **正文改了但下载结果不对**：检查 `sections/index.json`、章节 Markdown 和 `rebuild_artifact` 是否都执行，不要只改 `bid.md`。
6. **抽取结果疑似编造**：检查 `extraction.json` 的 `extraction_meta.ungrounded_fields` 和对应原文，再回到 `ground_check`；不要用 Reviewer 分数替代溯源。
7. **页面切换后任务“消失”**：看 `App.tsx` 的全局 `jobs`、通道 `selection` 和 `task_state.ts`，页面自身不再各自维护一套轮询。

## 8. 最小动手闭环

### 8.1 不访问真实模型的验证

```powershell
uv run pytest -q
uv run ruff check api src tests scripts eval
cd frontend
npm test
npm run build
cd ..
```

单元/组件测试通过 Fake caller、Fake collection、临时目录或内存数据库隔离外部服务，不需要真实 LLM、Embedding、MinerU 或网络。

### 8.2 本地解析一个真实 PDF

```powershell
uv run python -m src.cli doctor
uv run python -m src.cli parse "path\to\tender.pdf" --parser local
```

`parse --parser local` 用于理解解析产物；`doctor --probe-embeddings` 和后续真实抽取/入库会访问外部服务，需要先配置本地 `.env`，不属于离线验证。

### 8.3 按改动范围执行冻结评测

```powershell
# 抽取链路变化
uv run python -m eval.harness.runner

# 编写链路变化
uv run python -m eval.harness.writing_runner
```

评测样本与指标说明见 [../eval/README.md](../eval/README.md)。不要把真实模型效果评测塞进单元测试。

## 9. 读完应能回答的问题

- 为什么 HTTP 上传解析与 CLI `parse` 的实际阶段数可能不同？
- `run_bid_writer`、`run_write_pipeline`、`run_section_workflow` 各自负责哪一层？
- 为什么修订稿分数下降时不能覆盖当前较佳草稿？
- 为什么检索返回空列表仍必须区分“正常无结果”和“检索降级”？
- 为什么计划覆盖、正文覆盖、证据覆盖不能相互替代？
- 为什么编辑章节不能只更新 `bid.md`，批量重写又必须跳过锁定章节？
- Celery 与 local 后端的任务视图、取消语义和重启持久性有什么差异？
- 前端切换页面后，任务快照和终态回调由谁保存？

能回答这些问题，就已经掌握项目主干；其余细节按第 6 节的目标路径深入即可。
