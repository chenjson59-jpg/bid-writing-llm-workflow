# 规格：代码卫生三则——产物时间戳 UTC 统一、同秒产物目录防碰撞、tasks 分页上限（T-051）

> 流程属性：AGENTS.md §3.1 完整规格 + 严格 TDD（先红后绿）。
> 前置：T-050 已完成（工作区干净后再动代码，避免行尾噪声污染 diff）。
> 执行环境：仓库根目录；验证命令以 AGENTS.md §4.3 为准。
> 本规格经用户确认后执行；执行者按 AGENTS.md §13 登记台账。

## 1. 用户场景与业务目标

三个已核查缺陷合并治理，单项均为小改动，但涉及产物 JSON 结构与 API 行为，须走完整规格：

1. **时间戳双轨**：数据库侧统一 UTC（`src/db/repository.py:19-20` `datetime.now(UTC)`），产物侧 5 处 naive 本地时间，跨系统对账会差 8 小时；
2. **同秒产物目录碰撞**：产物目录名精确到秒且 `mkdir(exist_ok=True)`，同一文档一秒内两次任务会静默覆盖前一份产物；
3. **`GET /api/tasks` 分页无上限**：limit 参数无上界，对照 `api/library.py:33-34` 的 `_MAX_DOCUMENTS=200` / `_MAX_BIDS=100` 上限约定。

## 2. 事实基线与设计决策

### 2.1 时间戳双轨

实测（2026-11-21）：

| 位置 | 用途 | 现状 |
|---|---|---|
| src/pipeline.py:382 `now = datetime.now()` | 一变量三用：产物目录名（:399）、Word 封面日期 strftime（:389）、build_report 的 generated_at 参数（:392-393）与 facts.json generated_at（:413） | naive 本地 |
| src/bid_writer/sections.py:238 | assemble_markdown 封面日期（:241）+ build_report generated_at（:245-246） | naive 本地 |
| src/bid_writer/supplement.py:180 | 同上双用（:183、:186） | naive 本地 |
| src/parsing/builder.py:218 | manifest.json `parsed_at` | naive 本地 |
| src/vectorstore/chunking.py:136 | chunk metadata `created_at` | naive 本地 |
| src/db/repository.py:19-20 | task_history / bidder_profile | `datetime.now(UTC)` ✓（对齐目标，不动） |

消费方核查（消除隐性破坏面，均为实测）：

- `build_report` 的 generated_at 直接 `isoformat()`（src/bid_writer/assembly.py:68、:138），机器可读；
- 前端仅字符串展示，无解析与比较：HistoryPage.tsx:193（generated_at）、LibraryPage.tsx:106（parsed_at）、types.ts:136/179（`string | null`）；值出现 `+00:00` 后缀属可接受的展示变化；
- eval 金样零时间戳字段（`grep -rln 'parsed_at\|created_at\|generated_at' eval/datasets/golden/` 无命中），冻结基线不受影响；
- sections.py:248 已有旧值回填：`report.generated_at = str(report_data.get("generated_at") or report.generated_at)`，旧产物兼容路径已存在。

**设计决策**：

- **D-A 机器可读时间戳全部 UTC**：manifest.parsed_at、chunk metadata created_at、facts.json generated_at、report.json generated_at（即 build_report 的 generated_at 参数传入值）；
- **D-B 人类可读业务日期保持本地**：Word 封面日期 `strftime("%Y年%m月%d日")`、产物目录名时间戳（目录按时间排序的直观性不变）；
- **D-C 调用点拆分双变量**：`now = datetime.now()`（目录名与封面 strftime 用）+ `now_utc = datetime.now(UTC)`（传 build_report 与 facts payload）；build_report 签名不变（参数类型仍为 datetime，传入值改 UTC）；builder.py:218 与 chunking.py:136 直接改 `datetime.now(UTC)`；
- **D-D 旧产物文件不迁移**；sections.py:248 旧值回填逻辑保留（旧产物显示 naive 值属预期兼容行为）。

### 2.2 同秒产物目录碰撞

实测：src/pipeline.py:399 `output_dir = BIDS_DIR / f"{doc_id}-{now.strftime('%Y%m%d-%H%M%S')}"`，:400 `mkdir(parents=True, exist_ok=True)`；src/bid_writer/supplement.py 存在同构拼接（执行时以 `grep -n "BIDS_DIR" src/bid_writer/supplement.py` 定位，约 :192-196）。同文档同秒两次任务（write/write、write/supplement、supplement/supplement）共用目录，后写者覆盖 bid.md / report.json / sections/。

bid_id 格式契约站点（grep 实测，全部需放宽）：

| 站点 | 内容 |
|---|---|
| api/routes.py:57 | `_BID_ID_PATTERN = r"^[0-9a-f]{16}-\d{8}-\d{6}$"`（supplement / rewrite / fill-placeholders 共用） |
| api/routes.py:289 | 内联 pattern（产物摘要端点） |
| api/routes.py:390 | 内联 pattern（删除产物端点） |
| api/library.py:32 | `_BID_ID_RE = re.compile(r"^[0-9a-f]{16}-\d{8}-\d{6}$")`（files 下载） |

**设计决策**：

- **D-E 新增公共函数** `src/pipeline.py::next_bid_output_dir(bids_dir: Path, doc_id: str, now: datetime) -> Path`：基名 `{doc_id}-%Y%m%d-%H%M%S`，已存在则追加 `-2`、`-3`…（while 循环探测，无上限）；pipeline.py 与 supplement.py 两处调用点替换；`mkdir(parents=True, exist_ok=True)` 语义保留不变；
- **D-F bid_id 正则统一放宽**为 `^[0-9a-f]{16}-\d{8}-\d{6}(-\d+)?$`（上表四站点同步修改），旧 ID 永远合法；`bid_id.split("-")[0]` 提取 doc_id 的既有逻辑不受影响（doc_id 无连字符）；
- **D-G 文档同步**：README「产物」小节与 docs/api-contract.md 若含 bid_id 格式描述，补一句"同秒冲突时目录名追加 `-序号` 后缀"；执行时以 `grep -rn "bid_id" README.md docs/api-contract.md` 复核（实测两文档无 `\d{8}` 正则表述，预计只需 README 补一句）。

### 2.3 tasks 分页上限

实测：api/routes.py:319-320 `async def list_task_history(limit: int = 100, offset: int = 0)`，无上界；对照 api/library.py:33-34 的 200/100 上限。

**设计决策 D-H**：改为 `limit: Annotated[int, Query(ge=1, le=200)] = 100`、`offset: Annotated[int, Query(ge=0)] = 0`，越界由 FastAPI Query 校验自动返回 422，与既有 library 上限风格一致。

## 3. 输入输出与副作用

- 产物 JSON 结构微变：manifest.parsed_at、facts.json generated_at、report.json generated_at、chunk metadata created_at 从 naive ISO（`2026-11-21T22:00:00`）变为带时区 ISO（`2026-11-21T14:00:00+00:00`）；仅影响新生成的产物；
- 可能出现带 `-N` 后缀的新 bid_id；API 与前端按字符串透传（实测 frontend/src 无该正则断言）；
- 超界分页参数从原样执行变为 422。

## 4. 正常 / 异常 / 边界路径

- 正常：生成产物 → 目录名不撞、机器时间戳带 `+00:00`、封面日期仍为本地中文日期；
- 同秒碰撞：第二次任务目录带 `-2`，两份产物并存互不覆盖；
- 旧产物兼容：无 `sections/` 的旧产物反推、旧 report 的 naive generated_at 回填——行为不变；
- 极端：后缀序号无上限（while 探测），正则 `(-\d+)?` 与之一致；
- 时区对齐：UTC 化后 manifest.parsed_at 与 task_history.created_at 可直接对账（不再差 8 小时）。

## 5. 测试计划（严格 TDD，先红后绿）

红灯用例（先写并确认失败原因正确，再实现）：

1. `tests/test_builder.py`：解析产物 manifest 的 `parsed_at` 以 `+00:00` 结尾；
2. `tests/test_vectorstore.py`：chunk metadata `created_at` 以 `+00:00` 结尾；
3. `tests/test_pipeline.py`：run_bid_writer 产物 facts.json 与 report.json 的 generated_at 以 `+00:00` 结尾；封面日期仍含「年/月/日」本地格式（D-B 保护）；
4. `tests/test_pipeline.py` 新增 `next_bid_output_dir` 单测：tmp_path 下预创建同秒目录 → 返回带 `-2` 的目录；无冲突 → 返回基名目录；
5. `tests/test_sections.py` / `tests/test_supplement.py`：重建/补写产物的 generated_at 带 `+00:00`；supplement 在预创建同秒目录时产物落到后缀目录；
6. `tests/test_api.py`：带 `-2` 后缀的 bid_id 通过路由正则（不再 422；产物不存在时 404）；`GET /api/tasks?limit=201` → 422、`limit=200` → 200、`offset=-1` → 422；既有用例 `bid_id == "0123456789abcdef-20261022-120000"`（:499）保持通过（旧格式兼容）。

绿灯后门禁（AGENTS.md §4.3 全量 + 链路 runner）：

```powershell
uv run --frozen ruff check api src tests scripts eval
uv run --frozen pytest -q
uv run --frozen python -m eval.harness.runner
uv run --frozen python -m eval.harness.writing_runner
cd frontend; npm run build
```

前端无代码改动（types.ts 不动），`npm test` 可免并在完成记录说明。

## 6. 验收标准

1. 第 2.1 节表中 5 个 naive 调用点全部按 D-A/D-C 处理：机器可读字段断言带 `+00:00`，封面日期与目录名断言仍为本地；`grep -rn "datetime.now()" src/ api/` 的裸调用仅允许存在于封面/目录双用途处（人工核对语义）；
2. 第 5 节红灯用例全部转绿；全量门禁 + 两个 runner 绿；
3. 新旧 bid_id 兼容：旧格式 ID 请求既有端点行为不变（既有用例不修改断言即通过）；
4. README / api-contract 的 bid_id 说明按 D-G 更新；
5. 按 AGENTS.md §13 登记台账与工作日志（T-051 状态改已完成，记录验证输出）。

## 7. 不做项

- 不做 API_TOKEN 常数时间比较（随 W-3 认证替换一并处理）；
- 不动 src/observability.py（`time.time()` 单调时钟语义正确）与 src/db/repository.py（已 UTC）；
- 不迁移旧产物的 naive 时间戳，不改 sections.py:248 的旧值回填；
- 不改 doc_id 语义与 16 位 hex 规则；
- 不做本卡三则之外的任何重构或依赖变化。
