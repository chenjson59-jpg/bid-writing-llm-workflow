# 规格：project 实体数据模型与项目-文档归属接口（T-098）

## 1. 背景与目标

roadmap W-2（多文档项目聚合）规划号 t057+ 捆绑四项工作：①project 实体数据模型
与接口、②检索层项目级过滤、③补遗条款版本优先级合并、④事实表多来源合并。单卡
无法承载，拆为序列卡，本卡为第①项，是后续三项的持久化地基。

现状（已核代码）：

- 运行时无 project 容器：全仓无同名 ORM 实体；extraction schema 中的 project 仅为
  抽取 JSON 容器，bid_writer 的 `similar_projects` 为投标人业绩字段，均与本实体无关；
- 文档元数据按 ADR-008 仍靠 `upload/parsed/` 文件系统扫描（`api/library.py`），
  检索仅支持单 `doc_id` 过滤（`src/vectorstore/retrieval.py`），主文件/补遗/清单/
  图纸等多文档归属没有运行时落点；
- T-096 已交付 Alembic baseline（`0001_baseline`，PR #46），当前库内含
  `task_history`、`bidder_profile` 两表，首次具备叠加 0002 迁移的硬前置；
- T-095 交付的多文档 bundle gold 提案（本地 oracle）建议把 `bundle_role` /
  `version_index` 提升为运行时元数据，本卡采纳其五角色加 `other` 兜底的枚举口径，
  但不消费 gold 数据。

目标：交付「项目」持久化容器与项目-文档归属关系（两表 + 0002 迁移）、仓储函数与
7 个同步 CRUD HTTP 端点。纯加法变更：只增新表新端点，不改旧表旧接口，不触碰检索、
编写、抽取链路与前端。

## 2. 范围

### 2.1 做

1. `src/db/models.py` 新增 `Project`、`ProjectDocument` 两个 ORM 模型；
2. 新增 `migrations/versions/0002_projects.py`：`down_revision='0001_baseline'`，
   纯加法建表/建索引，downgrade 仅逆序 drop 两新表；
3. `src/db/repository.py` 新增 9 个异步仓储函数，失败口径对齐既有 profiles 函数；
4. `api/schemas.py` 新增项目与归属关系的 Pydantic 模型；
5. `api/routes.py` 新增 7 个 `/api/projects` 端点；
6. 新增三个离线测试文件，先红后绿；
7. 更新 `docs/api-contract.md` 与 `README.md`，按 AGENTS.md 第 13 节更新本地台账。

### 2.2 不做

- 不改 `src/vectorstore/`（Chroma metadata、where 过滤、集合结构均不动）；
- 不改 `src/bid_writer/`、`src/extraction/`、`src/pipeline.py` 与任务分发
  （新端点为同步 CRUD，不进 Celery/local 任务后端）；
- 不改 `frontend/` 与 Electron，项目管理界面另立卡；
- 不引入新依赖、不新增配置项（`DATABASE_URL` 已存在），不改 `.env.example`、
  `src/config.py`；
- 不做真实 PostgreSQL DDL（本机无实例，仅静态声明与 SQLite 实测，沿用 T-096 口径）；
- 不消费 T-095 gold，不做补遗合并/事实表合并/检索项目级过滤（后续卡）；
- 不 commit / push / 开 PR / 合并 / 部署 / 删数据（除非用户当轮另行授权）。

## 3. 数据模型设计

### 3.1 `project` 表

| 列 | 类型 | 约束 | 索引 |
| --- | --- | --- | --- |
| `id` | `Integer` | 主键，`autoincrement=True`，NOT NULL | 主键 |
| `name` | `String(255)` | NOT NULL | `ix_project_name`（普通非唯一） |
| `description` | `Text` | 可空 | 无 |
| `created_at` | `DateTime(timezone=True)` | NOT NULL | 无 |
| `updated_at` | `DateTime(timezone=True)` | 可空 | 无 |

### 3.2 `project_document` 表

| 列 | 类型 | 约束 | 索引 |
| --- | --- | --- | --- |
| `id` | `Integer` | 主键，`autoincrement=True`，NOT NULL | 主键 |
| `project_id` | `Integer` | NOT NULL | `ix_project_document_project_id` |
| `doc_id` | `String(16)` | NOT NULL | `ix_project_document_doc_id` |
| `bundle_role` | `String(20)` | NOT NULL | 无 |
| `version_index` | `Integer` | NOT NULL，Python 侧 `default=0`（无 server_default，与 baseline 口径一致） | 无 |
| `created_at` | `DateTime(timezone=True)` | NOT NULL | 无 |

约束：`UniqueConstraint('project_id', 'doc_id', name='uq_project_document_project_doc')`。

### 3.3 全局口径

- 沿用 0001 baseline 无外键风格：`doc_id` 在数据库无父表（ADR-008 文档元数据仍在
  文件系统），不造 DB 外键；项目与归属行的引用完整性由仓储层同事务保证；
- `bundle_role` 为应用层字符串枚举五值 `main_tender` / `addendum` / `boq` /
  `drawings` / `other`（`other` 为兜底），不使用数据库 ENUM，保 SQLite/PG 可移植；
- 索引命名沿用 SQLAlchemy 默认约定 `ix_<table>_<column>`；无 server_default、
  无 CheckConstraint、无显式 schema；
- 表名使用单数蛇名 `project` / `project_document`，与 `task_history` /
  `bidder_profile` 风格一致。

## 4. 0002 迁移设计

- `revision='0002_projects'`、`down_revision='0001_baseline'`，无分支；
- `upgrade()`：按 project → project_document 顺序 `op.create_table`，索引与唯一
  约束通过 `op.batch_alter_table` 创建（SQLite 走 batch 模式，同 0001 写法）；
- `downgrade()`：逆序先 drop `project_document` 再 drop `project`，包括全部索引/
  唯一约束；不得触碰 `task_history` / `bidder_profile`；
- 纯加法升级：不回填、不改写任何旧表数据；
- 回滚含 drop table 语义，runbook 注明禁止对未备份的含数据库执行，目标仅临时库。

## 5. 仓储层设计（`src/db/repository.py`）

新增 9 个异步函数，全部 `try/except` 记日志不抛出，失败口径与 profiles 对齐：

| 函数 | 成功返回 | 不存在 | 库不可用/异常 |
| --- | --- | --- | --- |
| `create_project(name, description=None)` | 新 id `int` | — | `None` |
| `get_project(project_id)` | 项目 dict | `None` | `None`（按不存在处理，同 `get_task` 口径） |
| `list_projects(limit=100)` | dict 列表，id 倒序 | — | `[]` |
| `update_project(project_id, name, description=None)` | `True` | `False` | `None` |
| `delete_project(project_id)` | `True` | `False` | `None` |
| `attach_document(project_id, doc_id, bundle_role, version_index=0)` | `True` | `False`（项目不存在） | `None` |
| `detach_document(project_id, doc_id)` | `True` | `False` | `None` |
| `list_project_documents(project_id)` | dict 列表 | — | `[]` |

要点：

- `delete_project` 在**同一事务**内先删该项目全部 `project_document` 行再删
  `project` 行；仓储层保持纯存储，不 import、不调用任何文件系统或向量库函数；
- `attach_document` 按 `(project_id, doc_id)` upsert：归属行已存在则更新
  `bundle_role` / `version_index`，不插重复行；项目不存在直接返回 `False`；
- dict 序列化沿用 `_profile_to_dict` 风格，时间字段 `isoformat()`，空值返回 `None`；
- `update_project` 成功时刷新 `updated_at`；`created_at` 仅在创建时写入。

## 6. HTTP API 设计（`api/routes.py`，前缀 `/api`）

| 方法 | 路径 | 说明 | 成功码 |
| --- | --- | --- | --- |
| GET | `/projects` | 项目列表（id 倒序，库不可用返回空数组） | 200 |
| POST | `/projects` | 创建项目 | 201 |
| GET | `/projects/{project_id}` | 项目详情（含 `documents` 列表） | 200 |
| PUT | `/projects/{project_id}` | 更新项目名称/描述 | 200 |
| DELETE | `/projects/{project_id}` | 删除项目及其归属行（仅 DB 两表行） | 200 |
| POST | `/projects/{project_id}/documents` | 挂载文档到项目 | 201 |
| DELETE | `/projects/{project_id}/documents/{doc_id}` | 卸载文档 | 200 |

### 6.1 请求/响应 Schema（`api/schemas.py`）

- `ProjectCreate` / `ProjectUpdate`：`name` strip 后 1–255 非空（全空白 422）；
  `description` 可空、≤2000，strip 后空串归一为 `None`；
- `ProjectItem`：`id` / `name` / `description` / `created_at` / `updated_at`；
- `ProjectDetail(ProjectItem)`：追加 `documents: list[ProjectDocumentItem]`；
- `ProjectDocumentAttach`：`doc_id` 正则 `^[0-9a-f]{16}$`；`bundle_role` 五值
  枚举（Pydantic `Literal`，非法值 422）；`version_index: int = Field(0, ge=0)`；
- `ProjectDocumentItem`：`doc_id` / `bundle_role` / `version_index` / `created_at`。

### 6.2 状态码矩阵

| 状态码 | 触发条件 |
| --- | --- |
| 200/201 | 成功 |
| 404 | 项目不存在；挂载时 `PARSED_DIR/<doc_id>/manifest.json` 不存在（文档未解析）；卸载的归属关系不存在 |
| 422 | `name` 全空白/超长、`doc_id` 不符合 16 位小写 hex、`bundle_role` 非枚举、`version_index` 为负 |
| 503 | 写操作仓储返回 `None`（数据库不可用） |

### 6.3 关键规则

- 挂载端点在**路由层**完成两项校验后才调仓储：Pydantic 正则校验 + 文件系统
  manifest 存在性校验（`(PARSED_DIR / doc_id / "manifest.json").is_file()`）；
  仓储层保持纯存储不碰文件系统；
- `DELETE /projects/{id}` 删除范围**仅限** `project` 与 `project_document` 两表的
  DB 行，绝不删 `upload/` 文件、解析产物或 Chroma 向量；docstring 与 api-contract
  显式声明该边界（对齐 AGENTS.md §6）；
- 列表端点与既有 `/tasks`、`/profiles` 一致，库不可用时返回空数组，不返 503；
- 路径参数 `project_id: int`、`doc_id` 用 `Path(pattern=...)` 约束，非法值由
  FastAPI 直接返 422，不进入函数体。

## 7. 安全与数据一致性

- 不新增鉴权面：沿用现有单一 `API_TOKEN` 低成本防滥用措施，不硬编码任何令牌/地址；
- 无路径拼接用户输入到文件系统写操作：manifest 校验只做 `is_file()` 只读判定，
  且 `doc_id` 经白名单正则约束，不存在路径穿越面；
- 删除操作是 DB 内行级删除，同事务级联，失败回滚不产生半删状态；
- 不产生孤儿向量：本卡根本不触碰向量库，文档与向量的生命周期仍由既有
  `DELETE /api/documents/{doc_id}` 链路负责。

## 8. 兼容性

- 纯加法：旧两表与既有端点零改动，`task_history` / `bidder_profile` 既有测试
  零改动通过；
- `init_db` 的 `Base.metadata.create_all` 路径自动建出新两表，无需修改；
- 无新增配置项/依赖，`src/config.py` 与 `.env.example` 零 diff；
- 旧 JSON 字段不受影响，无历史数据反序列化问题；
- 0001→0002 在含旧表数据的库上纯加法升级，旧数据逐字段不变。

## 9. 测试设计（TDD，全离线，不依赖真实 PG/LLM/Embedding/MinerU/网络/Chroma）

严格先红后绿：先写三测试文件并确认失败原因正确（缺模型/缺迁移/缺端点导致的
import 错误或 404），再最小实现转绿，测试保护下重构。

### 9.1 `tests/test_project_repository.py`

复用 `test_db.py` 的 SQLite 文件库 fixture（`set_session_factory`）：

- 项目创建/详情/列表（id 倒序）/更新（`updated_at` 刷新）/删除级联（归属行同删）；
- 文档挂载/卸载/列表；重复挂载为 upsert 且表内无重复行；
- 不存在项目的更新/删除/挂载/卸载返回 `False`；
- 库不可用：factory 抛异常时写函数返 `None`、查询返 `[]`，口径与 profiles 一致；
- monkeypatch `shutil.rmtree` 与向量删除函数为 raising stub，断言 `delete_project`
  成功且不触发任何文件系统/向量库调用。

### 9.2 `tests/test_projects_api.py`

复用 conftest 的 `client` / `local_backend`，monkeypatch `api.routes` 内仓储函数，
不连真实库：

- 7 端点成功路径；GET 详情返回 `documents` 列表；
- 404：项目不存在（GET/PUT/DELETE/挂载/卸载）、挂载无 manifest 的 `doc_id`；
- 422：`name` 全空白、`doc_id` 非法正则、`bundle_role` 非枚举、`version_index` 负数；
- 503：仓储写函数返回 `None`；
- manifest 命中用例：在 fixture 的 `tmp_path/upload/parsed/<doc_id>/manifest.json`
  建文件后挂载成功。

### 9.3 `tests/test_alembic_0002_projects.py`

仿 `test_alembic_baseline.py` 的 Config/Inspector 范式：

- 专属用例：先 `upgrade 0001_baseline`，向旧两表插入数据行，再 `upgrade head`，
  断言旧两表行数与内容逐字段不变、`alembic_version` 推进到 `0002_projects`、
  新两表存在；
- `downgrade 0001_baseline` 后新两表消失、旧两表与数据完好；连续两轮
  upgrade/downgrade 往返无异常；
- upgrade head 的反射快照（排除 `alembic_version`）与 `Base.metadata.create_all`
  完全一致；`compare_metadata` 返回 `[]`。

## 10. 文档更新

- `docs/api-contract.md`：新增 §7.11「项目与项目文档」小节（含删除范围声明与
  503/404/422 矩阵），原 §7.11 错误码汇总顺延为 §7.12；
- `README.md`：HTTP API 表在 profiles 行后增 7 行，只描述已实现能力；
- 本规格独立入库 `docs/specs/2026-12-08-t098-project-entity.md`。

## 11. 验收标准

1. 迁移链：0002 `down_revision` 指向 0001；含旧表数据的临时 SQLite 库 upgrade head
   成功，旧数据逐字段不变、版本推进到 0002；downgrade 后新表消失旧表无损；两轮
   往返无异常；
2. 结构等价：迁移库与 `create_all` 反射快照（表/列/类型长度/可空/主键/索引/唯一
   约束）完全一致，`compare_metadata` 返回 `[]`；
3. 仓储离线测试全绿，失败口径与 profiles 一致，删除不触文件系统/向量库；
4. API 测试全绿：7 端点成功路径与 404/422/503 矩阵、manifest 校验、详情 documents；
5. 兼容性：既有测试零改动通过；`create_all` 能直接建出含两新表的完整 schema；
   config.py 与 .env.example 零 diff；
6. 文档按第 10 节更新且只描述已实现能力；
7. 门禁：`uv run --frozen ruff check api src tests scripts eval` 零问题；
   `uv run --frozen pytest -q` 全绿（651 基线上只增不减）；`git diff --check` 退出 0；
   两个 eval runner 不适用（未触抽取/编写链路，按 §4.4 裁剪并在完成记录注明）；
8. tracked 写集仅限任务卡列明文件，两本台账 gitignored 不入库。

## 12. 未验证项、风险与回滚

- **PostgreSQL 无实例**：PG DDL 渲染与 ENUM 可移植性仅静态结论，未做 PG 实测；
  设计上避免数据库 ENUM/外键/server_default，降低方言差异风险；
- **无 DB 外键的引用完整性**：依赖仓储同事务与应用层校验，后续卡若引入跨表查询
  需保持该约束；误传不存在的 `doc_id` 由 manifest 校验拦截，但已挂载文档事后被
  `DELETE /documents` 删除时，归属行会保留（无外键级联），这是已知边界，由后续
  检索/聚合卡评估是否补清理钩子，本卡不静默删除；
- 回滚：代码层 `git revert` 本次提交；迁移层在临时库执行
  `alembic downgrade 0001_baseline`（仅 drop 两新表、旧表无损；禁止对未备份的含数
  据库执行）；纯加法变更不影响既有数据。
