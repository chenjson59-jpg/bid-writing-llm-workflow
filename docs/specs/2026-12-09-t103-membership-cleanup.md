# T-103 规格：文档删除级联清理项目归属行（无外键场景的孤儿归属治理）

- 任务：T-103（风险级别：高；删除语义与跨表一致性，纯加法逻辑，不改既有向量/文件删除成功语义）
- 日期：2026-12-09
- 状态：**已拍板（2026-12-09，用户回复「按推荐执行」，Q1–Q6 全部采纳推荐，见 §13 拍板记录）**
- 关联：T-098（项目实体与归属 API，提交 7917270，已知边界见其规格 §12）、T-016（向量级联删除）、T-100（项目级检索，非本卡前置）
- 写集（9 个路径，以任务卡为准）：`src/db/repository.py`、`api/routes.py`、`scripts/cleanup.py`、`tests/test_project_repository.py`、`tests/test_api.py`、`docs/api-contract.md`、本规格（新增）、`任务清单.md`、`工作日志.md`（后两者仅本地、gitignored）

## 1. 背景与目标

T-098 沿用 baseline 无数据库外键风格：`project_document.doc_id` 的父级实体（解析目录与上传原件）位于文件系统而非数据库，引用完整性由仓储同事务与应用层校验保证。T-098 规格 §12 明确记录了已知边界：

> 已挂载文档事后被 `DELETE /documents` 删除时，归属行会保留（无外键级联），这是已知边界，由后续检索/聚合卡评估是否补清理钩子，本卡不静默删除。

现状下经 `DELETE /api/documents/{doc_id}` 或 `scripts/cleanup.py` 删除文档后，`project_document` 中引用该 `doc_id` 的全部归属行残留为孤儿。本卡目标：在两条既有删除链路内补上归属清理，使**文件、向量、归属三者生命周期一致**，同时：

- 不删 `project` 表行本身；
- 不新增数据库外键、迁移、配置项或依赖；
- 不改变 Chroma 集合结构与既有向量/文件删除的成功语义；
- 失败显式化、可安全重试，不允许半删假成功。

## 2. 现状分析与孤儿行产生机制

### 2.1 现状删除链路（实现前）

路由链路（`api/routes.py::delete_document`，同步 `def`，运行于 FastAPI 线程池）：

```text
DELETE /api/documents/{doc_id}
  1. 存在性检查：PARSED_DIR/<doc_id> 目录或 FILES_DIR/<doc_id>_* 原件均不存在 → 404 短路
  2. delete_document_vectors(doc_id)         # 同步阻塞，Chroma 两个已知集合
       抛 IngestError → 503，磁盘文件全部保留，可重试
  3. shutil.rmtree(PARSED_DIR/<doc_id>)      # 解析目录
  4. path.unlink() 全部 <doc_id>_* 原件
  → 200 {"deleted": true}
（全程不触碰 project_document；doc_id 经 ^[0-9a-f]{16}$ 白名单正则约束）
```

脚本链路（`scripts/cleanup.py::main`，按保留期/`--all` 批量清理）：

```text
对每个过期解析目录 target（doc_id = target.name）：
  1. delete_document_vectors(doc_id)
       IngestError → failures+=1、failed_doc_ids 记录、continue（目录与原件保留，退出码 1）
  2. shutil.rmtree(target)
原件删除阶段按 failed_doc_ids 前缀保留失败文档的原件；dry-run 只打印不删除。
（同样不触碰 project_document）
```

### 2.2 孤儿行产生机制与影响

1. `project_document` 无外键（`src/db/models.py`，唯一约束为 `(project_id, doc_id)`），数据库层不会随文件删除自动级联；
2. 两条删除链路只处理向量与文件系统，归属行因此残留；
3. 残留影响（已核对代码）：
   - `repository.list_document_projects(doc_id)` 仍返回这些行；T-104 的 `project_facts._load_memberships` 经 `run_isolated` 读取后，项目级检索/事实台账会包含指向缺失文档的归属（T-100 检索侧另行容忍缺失文档，本卡不替代该容错）；
   - 项目详情 `GET /api/projects/{id}` 的 `documents` 列表出现 manifest 已不存在的条目；
   - 不产生运行时异常，属数据一致性缺陷，且随删除次数累积。

### 2.3 既有事实口径（设计约束，已逐行核对）

- 仓储异步函数统一 `try/except` + `logger.warning` 不抛出，布尔类操作口径为 `True/False/None`（`None` = 库不可用），查询类失败返回空列表；
- `delete_document_vectors` 幂等：集合缺失或无匹配片段返回 0，重复删除不报错（`src/vectorstore/ingest.py` docstring 与 `tests/test_vectorstore.py` 四个删除用例）；
- 同步上下文（线程池端点、脚本、worker）访问数据库必须经 `src/db/session.py::run_isolated`，不得在 FastAPI 主循环外复用主循环 engine；
- `run_isolated` 在 `settings.database_url == ""` 时关闭协程并返回 `None`，**不区分「未配置库」与「库故障」**；`database_url` 默认 `""`（`src/config.py:75`），无库降级是受支持的正式形态；
- `conftest.py` 的 `local_backend` 强制 `database_url=""`，`tests/test_cleanup.py` 不在本卡写集内，其 3 个既有用例必须零改动通过。

## 3. 范围

### 3.1 做

1. `src/db/repository.py`：新增按 `doc_id` 删除全部归属行的异步仓储函数 + 供同步调用方使用的同步包装（含无库守卫，见 §4）；
2. `api/routes.py`：`delete_document` 在既有链路中接入归属清理与新 503 失败分支（HTTP 公共形状不变，仅状态矩阵新增一个失败分支，任务卡已授权）；
3. `scripts/cleanup.py`：复用同一同步清理函数，失败并入既有 `failed_doc_ids` 保留/重试机制；
4. 离线测试：仓储级（临时 SQLite 文件库）+ 路由级（conftest client + monkeypatch/临时 SQLite），严格先红后绿；
5. 本独立规格；`docs/api-contract.md` 删除范围与状态矩阵同步。

### 3.2 不做

- 不删 `project` 表行、不改 `project`/`project_document` 表结构，不做 Alembic 迁移；
- 不改 Chroma 集合结构、向量删除实现与文件扫描/manifest 逻辑；
- 不改请求/响应 Schema、URL、鉴权与既有 200/404/422 语义；
- 不动前端、配置项、依赖与锁文件；不碰 `tests/test_cleanup.py`、`tests/test_vectorstore.py`（仅回归）；
- 不跑真实数据库 DDL/连接、`--real`、网络、真实模型，不执行任何删向量集合操作；不 commit/push/PR/部署/删数据。

### 3.3 显式范围假设（用户可否决，集中在 §13 拍板）

- 假设 A：仓储函数返回「删除行数 `int`」而非布尔，`None` 仍表库不可用（Q1）；
- 假设 B：无库（`database_url==""`）守卫内聚在同步包装中、返回 0，路由与脚本不各自判断（Q2）；
- 假设 C：接入顺序为「向量 → 归属 → 磁盘」，即任务卡默认建议（Q3）；
- 假设 D：归属清理失败路由返回 503、文件保留，向量侧可能已删但凭幂等可重试（Q4）；
- 假设 E：cleanup 失败并入既有 `failed_doc_ids` 机制、非零退出，不新造第二套失败口径（Q5）。

## 4. 仓储层设计（`src/db/repository.py`）

### 4.1 新增异步函数

```python
async def delete_document_memberships(doc_id: str) -> int | None:
    """按 doc_id 删除全部项目-文档归属行，返回删除行数；库不可用返回 None。

    - DELETE ... WHERE doc_id = :doc_id，单事务提交，不触文件系统/向量库；
    - 无匹配行返回 0，天然幂等，重复调用不报错；
    - 失败口径与 profiles/项目仓储一致：try/except + warning，不抛出。
    """
```

要点：

- 与 `detach_document`（单条、布尔）不同，本函数面向「文档整体删除」，一次删除该 `doc_id` 在**所有项目**下的归属行，返回 `result.rowcount` 便于日志观测，风格对齐 `delete_document_vectors -> int`；
- 仅 import 既有 `delete` 语句（repository 已导入 `sqlalchemy.delete`），不新增依赖；
- 仓储保持纯存储：不 import、不调用任何文件系统或向量库函数（沿用 T-098 约束，测试用 monkeypatch 断言）。

返回口径表：

| 场景 | 返回 |
| --- | --- |
| 删除 n 行（n 可为 0） | `n: int`（0 是健康结果，不是失败） |
| 会话/语句异常、库不可用 | `None`（warning 日志，不抛出） |

### 4.2 同步包装（路由与脚本的唯一共用入口）

```python
def delete_document_memberships_sync(doc_id: str) -> int | None:
    """同步上下文归属清理：未配置库时返回 0；其余经 run_isolated 驱动。"""
    if not settings.database_url:
        return 0
    return run_isolated(delete_document_memberships(doc_id))
```

设计理由：

1. `delete_document` 与 cleanup 都是同步上下文，必须经 `run_isolated`（§2.3 事件循环边界）；
2. `run_isolated` 对空 `database_url` 一律返回 `None`，无法区分「未配置库」与「库故障」。无库环境不可能存在归属行，若按故障处理会让无库部署的文档删除全部 503，破坏 T-016 以来的核心行为与 `tests/test_cleanup.py`/`tests/test_api.py` 既有用例；故在包装内显式守卫，**未配置库 → 0（无行可清，健康）**，配置库后 `None` 才是真故障；
3. 路由与脚本都只调这一个函数，两条链路口径不分叉（验收 3）。

## 5. HTTP 路由接入设计（`api/routes.py::delete_document`）

### 5.1 接入后时序

```text
DELETE /api/documents/{doc_id}
  1. 存在性检查（不变）：均不存在 → 404；非法 doc_id → 422（正则不变，在路由外短路）
  2. delete_document_vectors(doc_id)
       IngestError → 503「向量索引清理失败，已保留文件，请稍后重试」（现状不变）
  3. delete_document_memberships_sync(doc_id)        # 新增
       None → 503「项目归属清理失败，已保留文件，请稍后重试」，不执行步骤 4
  4. shutil.rmtree(parsed) + 原件 unlink（现状不变）
  → 200 {"deleted": true}（响应形状不变）
```

路由顶部按既有命名风格导入 `delete_document_memberships_sync`，测试 monkeypatch 点为 `routes.delete_document_memberships_sync`（与 `routes.delete_document_vectors` 同风格）。

### 5.2 失败语义与可重试性论证

| 失败点 | HTTP | 向量 | 归属行 | 文件 | 重试是否收敛 |
| --- | --- | --- | --- | --- | --- |
| 向量清理失败 | 503（既有） | 保留 | 未执行 | 保留 | 是，步骤 2 幂等 |
| 归属清理失败（新分支） | 503 | 已删（0..n） | 保留 | **全部保留** | 是：重试时向量删除按 0 条幂等成功，归属 DELETE 按 `doc_id` 重放，随后才删文件 |
| 磁盘删除异常（现状即有） | 异常上抛 | 已删 | 已删/0 行 | 可能部分残留 | 是：向量幂等、归属重放返回 0、磁盘重试 |

结论：三个清理动作均幂等，任一失败后重试同一请求都收敛到一致终态，不存在「先报成功再发现残留」的半删假成功；归属清理严格位于磁盘删除之前，失败时文件现场完整。

### 5.3 无库降级

`database_url==""` 时同步包装返回 0，路由行为与现状逐字节一致（无新增 503、无新增日志噪音之外的可观察变化；仅可能有一行 debug/info 级记录，具体实现保持简洁）。

## 6. `scripts/cleanup.py` 接入设计

在解析目录循环内、向量清理成功之后、`shutil.rmtree(target)` 之前插入：

```python
from src.db.repository import delete_document_memberships_sync  # main() 内局部导入，沿用现风格
...
if delete_document_memberships_sync(doc_id) is None:
    failures += 1
    failed_doc_ids.add(doc_id)
    print(f"项目归属清理失败，保留文档 {doc_id} 以待重试")
    continue
shutil.rmtree(target)
```

- 与向量失败完全共用 `failures` / `failed_doc_ids` / 退出码 1 / 原件保留逻辑，不新造失败口径；
- 无库环境返回 0，现有 3 个 `test_cleanup.py` 用例（含 `--all`、dry-run、向量失败）零改动通过；
- dry-run 在现有 `if args.dry_run: continue` 处短路，不会调用归属清理；
- 标书产物目录循环不涉及 `doc_id` 归属，不动。

## 7. 正常、异常与边界路径

| # | 场景 | 预期行为 |
| --- | --- | --- |
| 1 | 文档挂在 1 个项目下，删除文档 | 归属行删除，200；项目行与其他文档归属不变 |
| 2 | 同一 `doc_id` 挂在多个项目下（见 §8 前提纠正），删除文档 | 该 `doc_id` 的全部归属行删除；各项目行与项目内其他文档归属零影响 |
| 3 | 文档无任何归属行 | 仓储返回 0，200，行为与现状一致 |
| 4 | 重复删除同一文档 | 首次 200 后再次请求在存在性检查处 404（现状短路）；仓储函数本身重复调用返回 0 不报错 |
| 5 | 配置了库但库不可用（路由） | 503，文件保留、向量可能已删（幂等），可重试；不返回 200 |
| 6 | 配置了库但库不可用（cleanup） | 计入 failures、保留该文档目录与原件、退出码 1，重跑收敛 |
| 7 | 未配置库（`database_url==""`） | 同步包装返回 0，两条链路行为与现状完全一致 |
| 8 | 仅原件存在、解析目录已不存在 | 存在性检查通过，归属清理照常执行（文档整体删除语义不依赖目录形态） |
| 9 | 非法 `doc_id` | 422 正则短路，不进入任何清理逻辑（现状不变） |
| 10 | cleanup 保留期未命中任何目录 | 无调用，输出与退出码同现状 |
| 11 | 其他 `doc_id`、其他项目的归属行 | 逐行断言零影响（验收 1 的隔离断言） |

## 8. 安全与数据一致性

- **前提纠正（重要）**：任务提示词称「多项目同 doc 不可能」，与现状不符。`ProjectDocument` 的唯一约束是 `(project_id, doc_id)`，同一 `doc_id` 可同时挂在多个项目下，既有测试 `test_list_document_projects_filters_by_doc_id` 已实际构造该形态（DOC_ID 同时挂项目甲、乙）。因此测试断言不按「不可能」设计，而按：**目标 `doc_id` 的全部归属行（可跨项目）消失；其他 `doc_id` 归属行与全部 `project` 行零影响**。
- 不引入外键/迁移即不改变 T-098 的无外键一致性模型；引用完整性继续由应用层删除顺序保证，本卡是把缺失的删除钩子补齐；
- `doc_id` 白名单正则与文件路径逻辑不变，不新增路径穿越面；仓储不接受文件路径参数；
- 不记录任何密钥/令牌；无新增配置项；
- 既有缺陷观察（**本卡不修**）：`api/routes.py:494-495` 存在两行重复的 `@router.delete("/documents/{doc_id}")` 装饰器，经 `git log -L` 确认为 T-098（7917270）带入。它会使同一路由注册两次，功能请求仍由首个匹配处理、现状测试全绿，但 OpenAPI/路由表存在重复条目。是否在本卡顺手删一行，列入 §13 Q6 由用户决定；默认不动，避免越出卡片语义。

## 9. 测试计划（严格 TDD，全离线，无真实 PG/Chroma/LLM/网络）

### 9.1 红灯（先写并确认失败原因正确）

`tests/test_project_repository.py`（复用现有 SQLite 文件库 `db` fixture 风格）：

1. `test_delete_document_memberships_removes_all_target_rows_only`：两项目均挂 DOC_ID、项目甲另挂 other_doc；调用后断言返回 2、`list_document_projects(DOC_ID) == []`、other_doc 行仍在、两项目行仍在；
2. `test_delete_memberships_without_rows_returns_zero_and_idempotent`：空库调用返回 0，再调一次仍返回 0；
3. `test_delete_memberships_database_unavailable_returns_none`：沿用 `BrokenSession` 范式断言返回 `None`，并入既有失败口径契约；
4. 同步包装三例（**必须是同步 `def` 测试**，否则 `run_isolated` 检测到运行中事件循环会走后台线程分支返回 `None`）：
   - 无库守卫：monkeypatch `settings.database_url=""` 时返回 0，且不触发任何会话工厂；
   - 隔离引擎实删：monkeypatch `settings.database_url` 指向临时 SQLite 文件，独立 engine 建行插行后调同步包装，另开 engine 断言行已删；
   - 故障收敛：`database_url` 指向一个目录路径（SQLite 无法打开），返回 `None`，全程本地无网络。

`tests/test_api.py`（conftest `client`/`local_backend`）：

5. **孤儿复现端到端红灯**：monkeypatch `settings.database_url` 指向带 schema 与归属行的临时 SQLite 文件，不 monkeypatch 新函数，`client.delete` 现状返回 200 但归属行仍在 → 断言「行已消失」失败（这是业务语义红灯，区别于缺函数的 import 红灯）；实现后转绿；
6. 顺序与成功路径：monkeypatch `routes.delete_document_vectors` 与 `routes.delete_document_memberships_sync` 为记录调用序列的 fake，断言顺序为向量 → 归属 → 磁盘删除、200、文件消失；
7. 新 503 分支：fake 同步包装返回 `None` → 503，解析目录与原件保留，向量 fake 已被调用；
8. 无库默认路径：既有 `test_delete_document` 在不 monkeypatch 新函数时经真实包装的无库守卫返回 0，保持 200（零改动回归即覆盖）。

### 9.2 绿灯与回归

- 最小实现使 1–7 转绿；既有用例零改动；
- 定向回归：`pytest tests/test_project_repository.py tests/test_api.py tests/test_vectorstore.py -q`；
- 全量：`ruff check api src tests scripts eval`、`pytest -q`（当前基线 766 passed，只增不减）、`git diff --check`；
- 两个 eval runner 按 §4.4 裁剪（未触抽取/编写链），完成记录中注明，不得谎称已跑。

### 9.3 cleanup 的验证安排

**更正（2026-12-09，方案 A 扩边后）**：原假设「无库环境下既有 3 用例零改动通过」被实测证伪——`test_cleanup.py` 不使用 `local_backend` 夹具，不会清空 `database_url`，在配置了真实 `.env` 的开发机上会经 `run_isolated` 连真实库（未迁移时 `relation "project_document" does not exist`），与既有退出码 0 断言冲突。经用户拍板方案 A，写集扩入 `tests/test_cleanup.py`：
- 在共享 helper `_redirect` 内统一 `monkeypatch settings.database_url` 为空串（与向量 seam 同范式、一处覆盖全部既有用例），强制无库降级，同步包装守卫返回 0；
- 新增 2 个用例：①归属清理失败（monkeypatch 仓储同步包装返 `None`）→ 退出码 1、解析目录与原件保留、标书产物照常删除；②spy 断言 cleanup 经同一 `delete_document_memberships_sync` 在向量之后、`rmtree` 之前调用且 `--all` 成功；
- 脚本侧共用入口的正确性同时由 9.1 第 4 组同步包装测试兜底；`--dry-run` 在归属调用之前 `continue` 短路，不触发归属清理。

## 10. 文档更新（`docs/api-contract.md`）

- §7.6 `DELETE /api/documents/{doc_id}`：时序句改为「存在性检查 → 向量清理 → 项目归属清理 → 删除解析目录与原件」；状态矩阵 503 行拆分为向量失败与归属失败两种语义（均文件保留、可重试）；规则区补「归属清理按 `doc_id` 精确删除全部 `project_document` 行，不删 `project` 行；未配置数据库时该步跳过」；
- §7.11 删除范围声明第 3 条（当前写「归属行保留，属于已知边界」）更新为：文档删除链路已级联清理归属行，无外键模型不变；
- §7.12 错误码汇总如已列 503 则补充归属清理失败语义，否则不新增无关条目；
- 只描述已实现并经测试的行为，不夸大。

## 11. 兼容性与回滚

- 纯加法：新函数、新调用点、新失败分支；无表结构/迁移/配置/依赖/公共 Schema 变化；无历史 JSON 数据兼容问题；
- 无库部署行为不变；有库部署仅在删除文档时多一次同库 `DELETE`，事务短小、按索引 `doc_id` 命中；
- 回滚：`git revert` 功能提交即可，无数据格式变更；回滚后恢复 T-098 现状——孤儿行重新保留但不影响运行，已被清理的行不需恢复（文档本身已删，归属行本就无存在意义）。

## 12. 验收标准映射（对任务卡 6 条）

| 卡片验收 | 本规格落点 |
| --- | --- |
| 1 目标行消失、其他零影响 | §9.1 用例 1/2 + §7 场景 1/2/11，临时 SQLite 逐行断言 |
| 2 库故障 5xx、文件保留可重试、仓储口径有测试 | §4.2、§5.2、§9.1 用例 3/4/7 |
| 3 cleanup 同逻辑且有验证 | §6、§9.3 |
| 4 既有删除与 T-098 测试零回归 | §9.2 定向 + 全量 pytest |
| 5 ruff/pytest/diff-check、eval 裁剪注明 | §9.2 |
| 6 api-contract 同步、无未说明跳过 | §10 |

## 13. 待拍板决策清单与拍板记录

拍板前停在规格阶段，不切分支、不写实现代码。

- **Q1 仓储返回口径**：推荐 `int | None`（删除行数，0 表无行，None 表故障）；备选 `bool | None`（执行成功即 True，丢失行数观测）。
- **Q2 无库守卫位置**：推荐内聚在 `delete_document_memberships_sync` 内、未配置库返回 0；备选由路由/脚本各自判断 `settings.database_url`（两处分支，易分叉）。
- **Q3 接入顺序**：推荐任务卡默认「向量 → 归属 → 磁盘」（改动最小，幂等论证见 §5.2）；备选「归属 → 向量 → 磁盘」（失败时向量完全不动，但重排了 T-016 既有顺序）。
- **Q4 归属失败语义**：推荐 503 + 文件保留 + 可重试（与向量失败同档）；备选 500（不推荐：与既有 503 口径不一致，且 500 易被当作不可重试 bug）。
- **Q5 cleanup 失败处理**：推荐并入 `failed_doc_ids`、退出码 1；备选仅 warning 继续删文件（不推荐：产生孤儿行且无重试入口，违背本卡目标）。
- **Q6 重复装饰器（§8）**：推荐本卡不动、另记小修；若批准可在同一提交删除 `api/routes.py:494` 重复行并由既有删除用例兜底回归。

### 拍板记录

2026-12-09 用户回复「按推荐执行」，Q1–Q6 全部采纳推荐方案：

- Q1 仓储返回 `int | None`：删除行数（0 为健康幂等结果），`None` 为库故障；
- Q2 无库守卫内聚在 `delete_document_memberships_sync`：未配置 `database_url` 返回 0，路由与脚本不各自判断；
- Q3 接入顺序按任务卡默认：向量清理 → 归属清理 → 磁盘删除；
- Q4 归属清理失败返回 503、文件全部保留、凭幂等可重试，与向量失败同档；
- Q5 cleanup 失败并入既有 `failed_doc_ids`/退出码 1/原件保留机制，不新造口径；
- Q6 重复 `@router.delete` 装饰器（api/routes.py:494-495）本卡不动，保留现状由后续小修处理，写集与 diff 不扩大。

**追加拍板（2026-12-09，实现期阻塞裁决）**：用户选择方案 A，授权写集扩入 `tests/test_cleanup.py`（原 9 路径 → 10 路径），仅允许补测试隔离 seam 与本卡新增失败路径用例，不得改脚本生产逻辑、不得借机构造真实库连接；生产代码与 Q1–Q6 语义保持不变。
