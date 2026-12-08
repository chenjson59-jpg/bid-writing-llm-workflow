# 规格：建立 Alembic 迁移基线（T-096）

## 1. 背景与目标

二期 W-2（多文档项目聚合）需要新增 project 等表结构，这是本项目首次真正变更数据库
表结构。ADR-008（`docs/tech-decisions.md`）与 T-023（PR #34，提交 d469d0e）已定
决策：首次修改表结构前必须先建立 Alembic baseline 与首个迁移，此前表结构冻结。

现状（已实测）：仓库无 `alembic.ini`、无 `migrations/` 目录，`pyproject.toml` 与
`uv.lock` 无 alembic 依赖；建表仅靠 `Base.metadata.create_all`
（`src/db/session.py::init_db`，由 `api/main.py` lifespan 与
`scripts/install_demo_data.py` 调用；`tests/test_db.py`、
`tests/test_profile_sanitize.py` 在临时 SQLite 上直接 `create_all`）。

目标：引入 Alembic 基础设施，生成与现行 ORM 元数据逐表逐字段一致的 baseline 首个
迁移；不写任何 W-2 业务表，不改任何运行时建表行为，不触碰既有数据库文件。

## 2. 现状 schema 盘点（baseline 比对基准）

全仓仅 `src/db/models.py` 定义一个 `DeclarativeBase` 与两张表，无其他 declarative
模型（已全仓搜索 `__tablename__` 实测）。

### 2.1 `task_history`

| 列 | 类型 | 约束 / 默认 | 索引 |
| --- | --- | --- | --- |
| `job_id` | `String(32)` | 主键，NOT NULL | 主键 |
| `kind` | `String(16)` | NOT NULL | `ix_task_history_kind` |
| `doc_id` | `String(16)` | 可空 | `ix_task_history_doc_id` |
| `source_name` | `String(255)` | 可空 | 无 |
| `status` | `String(16)` | NOT NULL | `ix_task_history_status` |
| `options` | `JSON` | NOT NULL；仅 Python 侧 `default=dict`，**无 server_default** | 无 |
| `summary` | `JSON` | 可空 | 无 |
| `error` | `Text` | 可空 | 无 |
| `created_at` | `DateTime(timezone=True)` | NOT NULL | 无 |
| `finished_at` | `DateTime(timezone=True)` | 可空 | 无 |

### 2.2 `bidder_profile`

| 列 | 类型 | 约束 / 默认 | 索引 |
| --- | --- | --- | --- |
| `id` | `Integer` | 主键，`autoincrement=True`，NOT NULL | 主键 |
| `company_name` | `String(255)` | NOT NULL | `ix_bidder_profile_company_name` |
| `data` | `JSON` | NOT NULL；仅 Python 侧 `default=dict`，**无 server_default** | 无 |
| `created_at` | `DateTime(timezone=True)` | NOT NULL | 无 |

### 2.3 全局口径

- 无外键、无 `UniqueConstraint`、无 `CheckConstraint`、无 server_default、无显式
  schema 与表注释；
- 4 个索引均为普通非唯一索引，命名沿用 SQLAlchemy 默认约定 `ix_<table>_<column>`；
- `JSON` 使用 SQLAlchemy generic 类型，未限定方言专有类型（PG 下为 `JSON` 而非
  `JSONB`）；baseline 必须保持该口径，不得借迁移改名或换型。

## 3. 范围

### 3.1 做

1. 主依赖新增 `alembic`（传递引入 Mako），同步 `pyproject.toml` 与 `uv.lock`；
2. 新增 `alembic.ini` 与 `migrations/`（异步 `env.py`、`script.py.mako`、
   `versions/`），指向 `src/db/models.py` 的 `Base.metadata` 与
   `settings.database_url`；
3. 对当前两张表生成 baseline 单个修订，结构与第 2 节盘点完全一致，零新增表/字段；
4. 新增离线测试 `tests/test_alembic_baseline.py`（临时 SQLite，结构等价 /
   autogenerate 零差异 / 回滚幂等 / URL 解析）；
5. README 补迁移命令与兼容期说明；按 AGENTS.md 第 13 节更新本地两本台账。

### 3.2 不做

- 不建 project 表或任何 W-2 业务实体，不改现有字段语义，不做版本合并/检索过滤；
- 不改 `init_db`、lifespan、`scripts/install_demo_data.py` 的建表行为；
- 不触碰、不删除、不迁移任何现有数据库文件与本地数据，所有验证只在临时库；
- 不改 `eval/` 入库代码与 golden，不跑 `--real`，不引入 alembic 之外的依赖；
- 不改 `.gitignore`、`src/config.py`、`.env.example`，不新增配置项；
- 不 commit / push / 开 PR / 合并 / 部署 / 删数据（除非用户当轮另行授权）。

## 4. Alembic 基础设施设计

### 4.1 目录与配置

- `alembic.ini`（仓库根，入库）：`script_location = migrations`、
  `prepend_sys_path = .`；`sqlalchemy.url` **留空**，禁止写入任何真实连接串；
- `alembic.ini` 必须为纯 ASCII 并设置 `path_separator = os`：Alembic 1.20 在 Windows 上以 locale 编码（本机 GBK）读取 ini，含中文注释会 `UnicodeDecodeError`（已实测），中文说明统一放在 env.py 文档字符串与文档；`path_separator = os` 用于消除 `prepend_sys_path` 的弃用告警；
- `migrations/env.py`：异步迁移环境；
- `migrations/script.py.mako`：标准修订模板；
- `migrations/versions/0001_baseline.py`：唯一修订（baseline）。

### 4.2 URL 解析（零新增配置项）

`env.py` 读取顺序：

1. `AlembicConfig.set_main_option("sqlalchemy.url", ...)` 注入值（测试用临时库）；
2. 兜底 `settings.database_url`（复用现有 `DATABASE_URL`，空串=未启用持久化）；
3. 两者皆空时抛 `RuntimeError` 给出明确提示，不静默、不凭空建库。

不新增、不修改任何 `Settings` 字段与 `.env.example`。

### 4.3 异步引擎与元数据

- 在线分支：`create_async_engine(url, poolclass=NullPool)`，
  `connection.run_sync(do_run_migrations)`，避免异步引擎事件循环绑定问题；
- 离线分支（`--sql`）：直接以 URL 字符串生成 SQL，不建连接；
- `target_metadata = Base.metadata`（`from src.db.models import Base`），
  依靠 `prepend_sys_path = .` 保证仓库根可导入 `src` 包。

### 4.4 方言开关

`render_as_batch` 仅在 sqlite 方言下为 `True`（为未来 SQLite 上的 ALTER 留路；
baseline 全是 `create_table`，不受其影响）；PostgreSQL 保持 `False`，走普通 DDL。

## 5. baseline 迁移策略

- 修订链：单个修订，`revision = "0001_baseline"`、`down_revision = None`；
- 生成方式：对空临时 SQLite 执行 `alembic revision --autogenerate` 产出初稿，再
  人工逐表逐字段对照第 2 节盘点复核；`upgrade()` 只允许包含两张表的
  `create_table` 与 4 个 `create_index`，`downgrade()` 为反向 `drop_index`/
  `drop_table`；
- 禁止夹带任何新表、新字段、索引改名或类型更换；若 autogenerate 结果与 ORM 盘点
  不一致，按第 12 节停止条件升级，**不允许修改 ORM 去迁就迁移**；
- `src/db/models.py` 在本任务中只读，不产生任何改动。

## 6. `create_all` 与迁移的兼容期策略

### 6.1 本任务不改应用启动路径

`init_db()`、`api/main.py` lifespan、`scripts/install_demo_data.py` 保持
`create_all` 原样：应用启动不执行任何 alembic 命令，数据库不可用仍仅告警不阻断。
原因：`database_url` 为空时持久化本就是可选增强，启动自动 upgrade 会改变既有降级
语义并引入新的启动失败面。迁移在兼容期内是显式、由运维手动执行的路径。

### 6.2 并存正确性

- 全新空库：`create_all` 与 `alembic upgrade head` 产物结构等价，由第 9 节测试在
  SQLite 上实测守护；
- `create_all` 默认 `checkfirst=True`，对已存在的表是空操作：fresh 库上
  「先启动后迁移」与「先迁移后启动」两种顺序都不报错；
- 测试内既有的 `create_all` fixture（`test_db.py`、`test_profile_sanitize.py`）
  原样保留，不弱化、不改写。

### 6.3 存量库接入 runbook（本任务只写文档，不执行）

已由 `create_all` 建表的存量库没有 `alembic_version` 表，直接 `upgrade head` 会因
表已存在而失败。未来 W-2 首个真实结构迁移上线前，对存量库执行一次
`alembic stamp head`：只写入 baseline 版本戳、不执行任何 DDL，之后即可正常叠加
后续迁移。该 stamp 的实际执行与核对属于未来任务；本任务不对任何真实或本地数据库
执行 stamp / upgrade / downgrade。

## 7. 引擎可移植性

### 7.1 SQLite（测试与本地临时库，实测口径）

全部自动化测试在 `tmp_path` 下的 SQLite **文件库**进行（不用内存库，避免 Alembic
多连接看不到同一库的问题）；驱动 `aiosqlite` 已在 dev 依赖组，无需新增。

### 7.2 PostgreSQL（生产目标，静态结论）

迁移仅使用 generic 类型与通用 DDL，方言可移植性逐项核对：

- `String(n)` → `VARCHAR(n)`；`Text` → `TEXT`；
- generic `JSON` → PG `JSON`（保持现状，不升级 `JSONB`，与 `create_all` 一致）；
- `DateTime(timezone=True)` → `TIMESTAMP WITH TIME ZONE`；
- `Integer` 自增主键 → PG 整数自增列；
- 无外键、无 server_default、无方言专有类型、无 SQLite 专有语法；batch 模式仅对
  sqlite 开启，PG 走普通 DDL。

**未验证声明**：本机无 PostgreSQL 实例，PG 上的实际 DDL 渲染与 autogenerate
零差异**未实测**，只有上述静态结论；README 与任务卡不得宣称 PG 已验证。未来具备
实例时，补一次临时 PG 库的 upgrade / autogenerate / downgrade 核对。

## 8. 升级与回滚方案

- 升级（仅临时库）：`alembic upgrade head`；重复执行幂等（已在 head 时为空操作）；
- 回滚（仅临时库）：`alembic downgrade base` 丢弃两张业务表；实测 `alembic_version` 版本表会保留但为空（Alembic 标准行为，不自动删除版本表），反射结果仅剩空的 `alembic_version`；重复 upgrade / downgrade 可往返，连续两轮无异常；
- 交付回滚：删除 `alembic.ini`、`migrations/`、`tests/test_alembic_baseline.py`，
  还原 `pyproject.toml` / `uv.lock` / README 的本任务改动与规格文档；因本任务不对
  任何真实库执行 DDL，回滚无数据影响；
- `downgrade base` 含 drop table 语义，禁止对含数据的库执行，runbook 中明示。

## 9. 测试设计（TDD，`tests/test_alembic_baseline.py`，全离线）

按 AGENTS.md §4.1 先红后绿，测试不连网络、不触真实 LLM / Embedding / MinerU，
全部产物落 `tmp_path`：

1. **结构等价**：两个临时 SQLite 文件库，A 库 `command.upgrade(cfg, "head")`，
   B 库 `Base.metadata.create_all`；通过 `Inspector` 对比（排除 `alembic_version`）：
   表集合、每表列名/类型亲和性/可空/默认、主键列、索引（名称、列、唯一性）完全
   一致，diff 必须为空；
2. **autogenerate 零剩余差异**：对 upgrade head 后的库运行
   `alembic.autogenerate.compare_metadata(connection, Base.metadata)`，断言返回
   `[]`；
3. **回滚与幂等**：`command.downgrade(cfg, "base")` 后两张业务表全部消失，
   反射表集合仅剩空的 `alembic_version`（已实测，Alembic 保留版本表）；再次 upgrade
   head 成功且结构等价断言复跑通过；连续两轮 upgrade/downgrade 无异常；
4. **URL 解析**：无注入 URL 且 `database_url` 为空时迁移环境抛 `RuntimeError`；
   注入临时 URL 时正常连接并完成升级。

## 10. 依赖与配置变更

- 主依赖新增 `alembic`（传递引入 Mako）：放主依赖而非 dev 组，因为生产 PostgreSQL
  迁移命令需要运行时可用；不新增其他依赖；
- 实施时执行**一次**依赖同步/锁更新（用户已授权：仅此一次经环境变量
  `UV_DEFAULT_INDEX` 配置的清华镜像拉取，属网络调用但非 LLM、不付费）；锁更新后
  其余全部验证使用 `uv run --frozen`；`uv.lock` 必须与 `pyproject.toml` 同变更
  提交，否则 CI 的 `uv sync --frozen` 直接失败；锁文件必须保持标准 PyPI（`https://pypi.org/simple`）registry，不得把本机镜像（如清华源）写进 pyproject 的 `[tool.uv.index]` 或锁文件——本机 `UV_DEFAULT_INDEX` 仅用于一次性下载，落锁前移除以避免污染协作者与 CI（本任务实测 `uv add` 会把镜像持久化并全量改写锁 URL，已纠正为仅新增 alembic/mako/markupsafe 三个包、零镜像 URL 的最小锁 diff）；
- 不改 `src/config.py` 与 `.env.example`，不新增配置项（`DATABASE_URL` 已存在）。

## 11. 文档更新

- README 相关小节补充：Alembic 迁移命令、baseline 与 `create_all` 兼容期说明、
  存量库 `stamp head` runbook 指引、PostgreSQL 未实测声明；只描述已实现能力；
- `docs/deployment.md` 不在本任务授权写集内；若实施中判断必须修改，停止并升级
  用户，不自行扩大写集。

## 12. 对既有数据库文件零影响的保证

- 仓库无被跟踪的 `.db` / `.sqlite` 文件（`git ls-files` 已实测）；
- 不改 `init_db` 等任何运行时路径，应用启动行为零变化；
- `alembic.ini` 的 `sqlalchemy.url` 留空，脱离显式注入无法连接任何数据库；
- 所有迁移命令与测试只指向 `tmp_path` 临时 SQLite，结束即弃；不对
  `DATABASE_URL` 指向的任何库执行 stamp / upgrade / downgrade。

## 13. 验收标准

1. 空临时库 `alembic upgrade head` 的 schema 与 `Base.metadata.create_all` 的
   schema 结构 diff 为空（SQLite 实测，口径见第 9 节）；
2. baseline 之后 `compare_metadata` 检测不到任何待生成差异（返回 `[]`）；
3. `alembic downgrade base` 干净回滚，重复 upgrade/downgrade 幂等；
4. `uv run --frozen ruff check api src tests scripts eval` 与
   `uv run --frozen pytest -q` 全绿（当前基线 647 passed，不弱化、不跳过）；两个
   eval runner 离线 golden 不受影响并复跑通过；
5. `init_db` 启动路径行为在兼容期内不变（第 6 节策略，代码审查加测试双确认）；
6. `git diff --check` 通过；改动仅限授权写集；PG 实测等未验证项显式标注，不得
   宣称已验证。

## 14. 未验证项与风险

- **PostgreSQL 无实例**：PG DDL 渲染与 autogenerate 零差异未实测，仅有第 7.2 节
  静态可移植性结论；
- **镜像可用性**：依赖拉取依赖清华镜像可达；若不可达则实施阻塞并升级，不更换未
  授权索引、不绕行；
- **反射差异风险**：SQLAlchemy 2.1 下若 autogenerate 对 `JSON` /
  `DateTime(timezone=True)` 的渲染与 `create_all` 反射结果存在差异，以第 9 节
  测试为准绳定位；出现无法在不改 ORM 语义前提下消除的差异，即按停止条件停工升级。