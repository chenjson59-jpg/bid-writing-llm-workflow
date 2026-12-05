# 规格：eval 编写 runner 真实检索模式——真实 Embedding + 隔离临时 Chroma（T-058）

## 1. 用户场景与业务目标

T-054 让 eval runner 能调用真实 LLM，但编写链检索仍使用离线 `retrieval.json` 夹具；
真实 planner 生成的章节标题与夹具键不匹配，真实冒烟中检索全部降级为空，证据覆盖与
引用有效性指标无法反映真实 RAG 行为。路线图 W-1 要求「真实模型 × 样本」效果可度量，
本任务补齐检索侧：用真实 Embedding 把 golden 样本的招标 Markdown 入库到**运行级隔离
临时 Chroma**，写作时走真实向量检索。

目标：在不改变离线冻结基线、不让 CI 触网、不触碰生产 `chroma_db/` 的前提下，为编写
runner 增加可与 T-054 真实 LLM 开关组合的真实检索模式，复用生产分块、入库与检索代码，
失败显式化。

## 2. 事实基线与设计决策

- 事实 F-1：生产链路为 `chunk_document`（章节感知分块）→ `ingest_document`（幂等
  upsert，集合 cosine + `VolcengineEmbeddingFunction`）→ `ChromaRetriever.search`
  （按 doc_id 过滤，失败置 `degraded=True` 并静默返回空列表）。
- 事实 F-2：`ingest_document` 支持注入 collection；`ChromaRetriever` 支持注入 client；
  `get_client()` 是绑定 `settings.chroma_dir` 的进程级单例，eval 不得复用，必须显式
  构造指向运行目录的 PersistentClient。
- 事实 F-3：golden 三样本 `meta.json` 与 `expected_extraction.json` 的 doc_id 实测一致；
  `markdown_to_parsed_doc` 可把 `tender.md` 还原为 `ParsedDocument` 供入库。
- 事实 F-4：本机 chromadb 1.5.9 支持 `EphemeralClient`，零网络集成测试可行；AGENTS
  §4.2 允许「临时 Chroma 或内存对象」。
- 决策 D-1（双开关可组合）：新增 `--real-retrieval` 旗标与 `EVAL_REAL_RETRIEVAL`
  环境变量，解析口径（真值/假值/非法值/CLI 优先）与 T-054 完全一致。仅编写 runner
  识别；抽取 runner 不读取该变量（无检索环节），README 显式说明。
- 决策 D-2（四种组合）：
  1. 默认（两开关关）：脚本 LLM + 夹具检索，冻结基线，行为零变化；
  2. 仅 `--real`：真实 LLM + 宽松夹具检索，T-054 行为零变化；
  3. 仅 `--real-retrieval`：脚本 LLM + 真实 Embedding/Chroma（低成本管道验证，只付
     Embedding 费用，planner 守门保持开启）；
  4. `--real --real-retrieval`：全真实链路（planner 守门关闭，同 T-054）。
- 决策 D-3（隔离临时库）：每样本在 `<run_dir>/<sample>/chroma/` 新建 PersistentClient，
  集合名沿用生产 `tender_document`（库隔离即足够，不造新集合语义）；运行结束不自动
  删除（保留供人工复查，目录在 gitignored 的 tmp_output 内）。
- 决策 D-4（复用而非重写）：入库直接调用 `ingest_document(parsed_doc, collection=...)`，
  检索直接构造 `ChromaRetriever(COLLECTION_DOCUMENT, doc_id, client=isolated_client)`，
  eval 层不复制分块/距离/过滤规则。
- 决策 D-5（守卫型适配器）：生产 `ChromaRetriever` 的静默降级是业务需要（AGENTS 5.3），
  但真实评测必须显式失败。新增 `GuardedRetriever` 包装：构造后若 `degraded=True` 立即
  抛 `RealRetrievalError`；每次查询后若降级翻转为 True 同样抛出；并统计零命中查询数
  供报告披露。适配器签名 `(query, top_k) -> list[dict]`，与 graph 的 Retriever 协议兼容。
- 决策 D-6（doc_id 一致性守门）：入库前断言 `ParsedDocument.doc_id == WritingSample.
  tender.doc_id`，不一致直接失败，避免 where 过滤静默查空。
- 决策 D-7（预检与退出码）：新增 `ensure_embedding_configured()`，缺 `EMBEDDING_API_KEY`
  抛 `RealCallerConfigError`（复用 T-054 配置异常类，消息区分 EMBEDDING/DEEPSEEK）；
  退出码维持 0 冒烟通过 / 1 运行期失败 / 2 配置错误。
- 决策 D-8（报告演进）：编写真实信封顶层增加 `retrieval_mode`（`offline_fixture` /
  `real_chroma`）；每臂增加 `retrieval` 子对象：`mode`、`indexed_chunks`、
  `degraded`（真实模式恒 false，否则已抛错）、`zero_hit_queries`、`chroma_dir`。
  T-054 既有 `retrieval_misses`/`retrieval_degraded` 字段仅在夹具模式保留，两种模式
  字段不混用。
- 决策 D-9（模块划分）：新增 `eval/harness/realretrieval.py` 承载开关解析、预检、
  临时库构建与守卫；通用开关布尔解析下沉为 realmode 内的小工具供两处复用，T-054 对外
  函数签名不变。

## 3. 输入输出与副作用

输入：

- 样本：golden 的 `tender.md`/`meta.json`（入库来源）、writing/ 下既有文件；LLM 侧
  按组合使用脚本 fixtures 或真实 caller。
- 密钥与模型：`settings.embedding_*`（.env/环境变量），不新增配置项。

输出：

- 终端：真实模式行标注检索模式（如 `[REAL] [OK] <sample>（LLM=real retrieval=real_chroma，
  入库 N 块）`），失败打印异常类型与消息。
- 报告 `writing_real_report.json`：按 D-8 演进；每臂 metrics 文件维持 T-054 路径。
- 临时向量库：`<run_dir>/<sample>/chroma/`（SQLite + HNSW 文件，gitignored）。

副作用边界：

- 真实检索模式发起 Embedding HTTPS 调用（按批，付费）；全真实组合另含 LLM 调用。
- 只写运行目录；不写 `chroma_db/`、`upload/`、`logs/`；golden 目录只读。
- 不删除任何集合或向量；临时库随 tmp_output 清理策略由人工处理。

## 4. 正常 / 异常 / 边界路径

正常：

- 仅检索真实：脚本 LLM 确定性输出 + 真实向量检索，两臂跑完，报告 indexed_chunks > 0、
  zero_hit_queries 如实统计，退出 0。
- 全真实：真实 planner 标题驱动真实检索，doc_id 过滤保证只回本样本片段。

异常：

- 缺 EMBEDDING key：预检失败退出 2，不创建运行目录之外的任何文件。
- 入库时空分块（`IngestError`）、Embedding 401/429/超时、查询异常：守卫捕获后置冒烟
  失败，错误类型/消息落报告，退出 1，不回退夹具检索、不跳过样本。
- doc_id 不一致：显式 `RealRetrievalError`，落报告退出 1。
- 开关环境变量非法：参数解析阶段退出 2。

边界：

- 检索命中数少于 top_k：按实际返回，不视为错误；零命中计入 zero_hit_queries。
- 同秒两次运行：运行目录 -2/-3 后缀（沿用 new_real_run_dir），临时库天然隔离。
- 仅 `--real-retrieval` 时 LLM 为脚本 caller，planner 守门保持开启（夹具消费断言生效）。
- 抽取 runner 收到 `EVAL_REAL_RETRIEVAL` 环境变量：不读取、不报错（该 runner 无检索环节）。

## 5. 测试计划（严格 TDD，先红后绿）

新增 `tests/test_eval_real_retrieval.py`，全程零网络：

1. `resolve_retrieval_mode`：默认离线、env 真值表、假值表、非法值 ValueError、CLI 覆盖。
2. `ensure_embedding_configured`：空 key 抛配置错误（消息含 EMBEDDING_API_KEY），有 key 通过。
3. `build_real_retrieval`（EphemeralClient + 确定性假 EmbeddingFunction + 迷你
   ParsedDocument）：返回的句柄 indexed_chunks 与入库块数一致；GuardRetriever 查询返回
   的片段 metadata.doc_id 全部等于目标 doc_id；第二份 doc 入库后 where 过滤不串档。
4. 守卫：注入构造即 degraded 的假 retriever → 构建抛 RealRetrievalError；查询期抛错的
   假集合 → 调用抛错而非返回空；零命中查询计数正确。
5. doc_id 不一致守门：篡改 WritingSample.tender.doc_id 后 run_real 记录冒烟失败。
6. writing `run_real(real_retrieval=True)`（seam 注入 EphemeralClient + 假 Embedding，
   脚本 LLM）：两臂通过、报告 retrieval_mode=real_chroma、每臂含 retrieval 子对象与
   chroma_dir、metrics 文件落盘、golden 期望文件哈希前后不变。
7. main：`--real-retrieval` 缺 embedding key 退出 2；非法 env 退出 2；正常 seam 路径退出 0。
8. CI 守护：`.github/workflows/ci.yml` 不含 `--real-retrieval` 与 `EVAL_REAL_RETRIEVAL`。
9. 回归守护：T-054 的 `tests/test_eval_realmode.py` 与离线 `test_eval_writing_metrics.py`
   零改动通过；离线 writing_runner 冻结基线不变。

手动验证（不入 CI，写入工作日志）：① `--real-retrieval` 单开对 3 个 golden 样本冒烟，
核对临时库位置、入库块数、生产 chroma_db/ 无写入；② `--real --real-retrieval` 全真实
冒烟一次；③ 不回写 golden、不更新冻结基线。

## 6. 验收标准

1. 新测试先红后绿、失败原因正确；pytest 全量（521 + 新增）与 ruff 全过。
2. 离线两 runner 冻结基线零漂移；T-054 真实 LLM+夹具路径行为与报告字段不变。
3. 真实检索模式满足 D-2~D-8：隔离临时库、doc_id 过滤、显式失败、报告字段完整、退出码正确。
4. 生产 `chroma_db/` 与 `upload/` 在真实冒烟前后无新增/修改（目录快照核对）。
5. `src/`、依赖声明、`.env.example`、CI 工作流零改动；README 第 9 节与实际行为一致。
6. 台账/日志按 §13 更新；PR 开出后停止，合并由用户逐次授权。

## 7. 不做项

- 不改生产检索降级语义、不做真实集合生命周期管理（清理/迁移/重入库）。
- 不引入脱敏真实样本、gold 标注、人工 rubric、基线冻结报告。
- 不把真实检索加入 CI、不设效果门禁阈值、不更新 golden 与冻结夹具。
- 不改抽取 runner（无检索环节）、不新增依赖与配置项。
