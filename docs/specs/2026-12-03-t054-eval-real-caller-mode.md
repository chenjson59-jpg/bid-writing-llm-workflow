# 规格：eval runner 真实 caller 模式——双模式开关、生产 caller 复用与非门禁冒烟（T-054）

## 1. 用户场景与业务目标

路线图 W-1（真实效果评测基线）第一项要求 eval runner 支持真实模型调用，用真实 LLM
跑评测样本并产出真实效果数字，为后续脱敏样本 gold 标注、人工评分 rubric 与基线冻结
报告铺路。现有两个 runner（`eval/harness/runner.py` 抽取链、
`eval/harness/writing_runner.py` 编写链）只支持脚本化夹具、零网络，是 CI 确定性回归
基线；接入真实模型不得改变该基线，也不得让 CI 触网。

目标：同一 runner、同一套指标函数，增加显式开关的真实 caller 模式。默认离线行为零
变化；真实模式复用生产 `DeepSeekModelCaller`，失败显式化，不回退夹具、不改写 golden、
不做冻结基线门禁。

## 2. 事实基线与设计决策

- D-1 双模式开关：CLI 旗标 `--real` 与环境变量 `EVAL_REAL_CALLER`。真值集合
  `1/true/yes/on`（大小写不敏感），假值集合 `0/false/no/off/空串`，其余值启动即
  `ValueError`；CLI 显式旗标优先于环境变量；默认 `offline`。
- D-2 真实 caller 直接复用 `src/extraction/extractor.py::DeepSeekModelCaller`，eval 层
  不实现第二套 HTTP 客户端、不新增依赖。密钥只经 `src.config.settings` 从本地
  `.env` / 环境变量读取；`deepseek_api_key` 为空时抛 `RealCallerConfigError`，
  `main` 捕获后以退出码 2 失败。
- D-3 新增 `eval/harness/realmode.py` 承载模式解析、真实 caller 构造、真实运行目录
  生成；两个 runner 只做编排，离线代码路径保持原样。
- D-4 真实模式不做冻结基线 pass/fail 门禁（LLM 输出非确定性，精确匹配必然漂移）。
  冒烟判定：链路无异常跑完、产物可 JSON 序列化、`doc_id` 与样本一致、指标可计算。
  与 golden 期望的差异仍用同一 `_diff` / `compare_metrics` 计算，作为信息性 diff
  （截断前 20 条）写入报告，不决定退出码。
- D-5 真实运行产物只写 `tmp_output/eval-real/<prefix>-<UTC紧凑时间戳>[-n]/`
  （`tmp_output/` 已在 `.gitignore`）；`--out` 可指定报告文件路径。golden 目录全程
  只读，由测试做哈希守护。目录同秒碰撞加 `-2/-3` 后缀，约定同 T-051
  `next_bid_output_dir`。
- D-6 编写 runner 真实模式只替换 LLM caller；检索仍用离线 `retrieval.json` 夹具。
  真实 planner 生成的章节标题可能命中不了夹具键，真实路径改用宽松检索：未命中返回
  空列表并在报告记录 `retrieval_misses`，对应臂标记 `retrieval_degraded=true`，
  不抛 `KeyError`。真实 Embedding/Chroma 入库与检索涉及集合生命周期与重入库，明确
  列为不做项（见第 7 节），另卡处理。
- D-7 `assert_planner_consumed` 静默兜底守门只适用于脚本 caller。`execute_arm` 增加
  关键字参数 `enforce_planner_guard`（默认 `True`，离线行为不变），真实路径传
  `False`；真实 caller 不保证存在 `consumption` 属性。
- D-8 退出码：`0` 成功（离线全匹配或真实冒烟全通过）；`1` 运行期失败（401/429/
  超时/连接错误/非法 JSON 等异常透传，不吞异常、不回退夹具）；`2` 配置错误（缺
  密钥或模式参数非法）。离线两 runner 既有退出码语义不变。
- D-9 `EVAL_REAL_CALLER` 是评测 harness 开关而非应用配置：直接读 `os.environ`，
  不进 `src/config.py` 与 `.env.example`，不产生「摆设配置」；用法文档写
  `eval/README.md`。

## 3. 输入输出与副作用

输入：

- 离线：现有 golden 样本与夹具，输入集合零变化。
- 真实：同批 golden 的 `tender.md` / `meta.json` / 编写链 `retrieval.json` /
  `profile.json`；模型与密钥经 `settings` 读取。真实模式不消费
  `llm_fixtures.json` 与 `writing/fixtures.json` 的脚本输出。

输出：

- 终端：每样本 `[REAL] [OK]/[FAIL]` 行、指标与汇总、报告路径；失败时打印异常类型
  与消息。
- 抽取报告 `extraction_real_report.json`：`mode=real`、`model`、`started_at`（UTC）、
  运行目录、每样本冒烟结论、字段级指标、信息性 diff（截断）、聚合指标；每样本实际
  产物另存 `<name>/extraction.actual.json`。
- 编写报告 `writing_real_report.json`：同样信封字段，每样本两臂的投影指标、真实
  token 用量（经 `UsageMeter`）、信息性 diff、A/B 差值、`retrieval_misses` 与
  `retrieval_degraded`。

副作用边界：

- 仅真实模式对 DeepSeek 文本模型发起 HTTPS 调用（付费）；不触达 Embedding、Chroma、
  MinerU；不写 `upload/`、`chroma_db/`、`logs/`；golden 目录只读。

## 4. 正常 / 异常 / 边界路径

正常：

- 默认离线：两 runner 行为、输出、退出码与当前完全一致（491 测试与冻结基线零漂移）。
- 真实且密钥齐备：两 runner 冒烟通过，退出 0，报告落盘。

异常：

- 真实模式缺密钥：退出码 2，stderr 提示检查 `.env` 的 `DEEPSEEK_API_KEY`；caller
  构造成功后才创建运行目录，不产生半成品。
- 401 / 429 / 超时 / 连接错误：SDK 异常透传，`main` 退出 1 并标注失败样本与阶段，
  不回退夹具、不跳过样本。
- 模型返回非法 JSON 或空内容：生产链路自身报错透传，退出 1。
- `EVAL_REAL_CALLER` 非法值：参数解析阶段抛 `ValueError`，退出 2。

边界：

- `--real --out <path>`：报告写指定路径，每样本产物仍写运行目录；未指定 `--out`
  时报告写运行目录。
- 同秒两次真实运行：目录名 `-2/-3` 防碰撞。
- 数据集为空：复用 `load_all` / `discover_sample_dirs` 既有「无样本显式报错」。
- 编写真实路径检索未命中：宽松检索返回空列表并计数，不抛错，报告显式标注降级。

## 5. 测试计划（严格 TDD，先红后绿）

新增 `tests/test_eval_realmode.py`，全程零网络，真实构造点一律 monkeypatch：

1. `resolve_mode`：默认 offline；env 真值/假值表；非法值 `ValueError`；`--real`
   覆盖 env=0。
2. `build_real_caller`：空 key 抛 `RealCallerConfigError`（消息含
   `DEEPSEEK_API_KEY`）；有 key 时构造并返回生产 caller（monkeypatch
   `realmode.DeepSeekModelCaller` 为记录型假类断言构造）。
3. `new_real_run_dir`：UTC 时间戳格式、同秒 `-2/-3` 后缀、默认锚定
   `tmp_output/eval-real`。
4. 抽取真实链路（monkeypatch `build_real_caller` 返回 `GoldenCaller`）：迷你数据集
   跑 `run_real`，断言 `mode=real`、冒烟通过、报告与 actual 文件落盘、golden
   期望文件哈希前后不变、指标存在。
5. 两 runner `main(["--real"])` 缺密钥均退出 2；正常路径退出 0 且 `--out` 报告写入。
6. 编写真实链路（monkeypatch 后经真实 seam 注入 `WritingCaller`，守门关闭）：两臂
   执行、报告含真实模式标记与 token 用量、`expected_writing_metrics.json` 哈希不变。
7. 宽松检索：命中返回夹具副本，未命中返回空列表并计数；`execute_arm` 在
   `enforce_planner_guard=False` 下接受无 `consumption` 属性的 caller，默认 `True`
   行为不变。
8. CI 守护：读取 `.github/workflows/ci.yml`，断言不含 `--real` 与
   `EVAL_REAL_CALLER`。

离线零变化由既有 `test_eval_harness.py` / `test_eval_writing_metrics.py`（含
`test_golden_writing_baseline_locked`）与两 runner 离线复跑保证。

手动验证（不进 CI，记入工作日志，不回写 golden、不宣称冻结基线）：本地 `.env` 有效
密钥下对 3 个 golden 样本各跑一次真实模式冒烟，归档报告路径与结果。

## 6. 验收标准

1. 新测试先红后绿且失败原因正确；`pytest -q` 全量通过（491 + 新增用例），
   `ruff check` 全过。
2. 离线两 runner 结果与冻结基线零漂移；CI 配置不触网且有测试守护。
3. 真实模式两 runner 在有效密钥下冒烟通过，报告含模型名、UTC 时间、指标、真实 token
   用量、信息性 diff；缺密钥退出 2，链路异常退出 1。
4. 真实运行后 golden 目录无写入（哈希守护），`upload/` 与 `chroma_db/` 无新增产物。
5. `eval/README.md` 增补真实模式用法、付费成本提示、非门禁语义、产物位置与 CI 策略。
6. 前端、HTTP API、数据库、依赖声明与 `.env.example` 零改动；台账与工作日志按
   AGENTS.md §13 更新。

## 7. 不做项

- 不接真实 Embedding / Chroma 入库与检索，不做向量集合生命周期管理；后续另卡。
- 不做 gold 标注模板、脱敏真实样本、人工评分 rubric、基线冻结对比报告（W-1 后续卡片）。
- 不把真实模式加入 CI，不设真实效果门禁阈值，不更新任何 golden / 冻结夹具。
- 不改 `src/config.py` / `.env.example`，不新增第三方依赖。
