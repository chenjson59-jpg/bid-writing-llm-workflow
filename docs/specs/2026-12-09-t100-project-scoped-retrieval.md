# 规格：检索层项目级过滤——ChromaRetriever 多 doc_id 检索能力与 inspect CLI 只读入口（T-100）

## 1. 背景与目标

roadmap W-2 多文档项目要求「一次检索覆盖项目下全部归属文档」。现状
`ChromaRetriever`（`src/vectorstore/retrieval.py`）只支持单 `doc_id` 的等值
where 过滤，三个实例化点为 `src/bid_writer/sections.py`、
`src/bid_writer/supplement.py`（均传 `doc_id=<单文档>`）与 `src/cli/inspect.py`
（不传过滤，全集合检索）。

T-098 已交付 `project` / `project_document` 两表与仓储
（`repository.get_project`、`repository.list_project_documents`，PR #48 合并）；
T-095 多文档关系 gold 提案的 `independent_facts.retrieval_expectation`
（「仅清单文档可命中；项目级检索归到其他 doc_id 即失败」）作为归属断言的设计
输入，本卡不读取其 gitignored 数据。

目标：

1. 检索层支持项目级多 `doc_id` 白名单过滤（Chroma `$in`），空归属显式短路为
   空结果，任何路径都不退化为全库检索；
2. 给能力配一个真实只读消费入口：`inspect` 子命令新增 `--project-id`，解析
   项目归属后执行项目级检索并输出诊断；
3. 单 `doc_id` 旧构造与三个既有调用方零改动、行为零变化。

本卡不接 bid_writer 写作管线、不新增 HTTP 端点、不改 Chroma 集合结构与 ingest
链路、不改数据库结构与配置。

## 2. 范围

### 2.1 做

1. `src/vectorstore/retrieval.py`：`ChromaRetriever` 新增项目级入参与
   `$in` where 构建，保持向后兼容；
2. `src/cli/inspect.py`：新增 `--project-id` 选项与项目归属解析、项目级检索
   诊断输出、明确的错误提示与非零退出码；
3. `tests/test_vectorstore.py`：增强既有 `FakeCollection` 支持 `$in` 并记录
   实际 where，补项目级检索用例；
4. `tests/test_cli.py`：补 `--project-id` 成功、项目不存在、无归属、参数组合
   非法与归属解析用例，全部 monkeypatch/Fake 离线；
5. 本规格与两本本地台账（gitignored）。

### 2.2 不做

- 不改 `ingest.py` / `chunking.py` / 集合名 / metadata 结构；
- 不改 `sections.py` / `supplement.py` 的既有调用行为；
- 不新增或修改 HTTP API、数据库表、配置项、依赖声明与锁文件；
- 不接入写作流程，不消费 gitignored gold，不跑真实 Embedding / 网络 / 付费调用；
- 不 commit / push / 开 PR / 合并 / 部署 / 删数据（另行授权）。

## 3. 详细设计

### 3.1 ChromaRetriever 入参与 where 构建

新增 keyword-only 参数（与 `doc_id` 同层，默认 `None`）：

```python
def __init__(
    self,
    collection_name: str,
    *,
    doc_id: str | None = None,
    doc_ids: collections.abc.Sequence[str] | None = None,
    client=None,
) -> None
```

语义与 where 形态：

| 构造方式 | `doc_id` 过滤 | 下发 Chroma 的 where | 说明 |
| --- | --- | --- | --- |
| 两参数均缺省（旧） | 否 | `None` | 全集合检索，行为不变 |
| `doc_id="x"`（旧） | 单文档 | `{"doc_id": "x"}` | 行为不变 |
| `doc_ids=["a", "b"]` | 项目级 | `{"doc_id": {"$in": ["a", "b"]}}` | 新能力 |
| `doc_ids=[]` | 显式空作用域 | 不下发查询，`search` 直接返回 `[]` | 见 3.2 |

约束：

1. **互斥**：`doc_id is not None and doc_ids is not None` 时构造立即抛
   `ValueError`，不允许两种过滤语义静默叠加；
2. **防御拷贝**：构造期 `list(doc_ids)` 固化作用域，外部后续 mutate 不影响
   已构造检索器；
3. **只读观察口**：新增 property `scoped_doc_ids`，项目级检索器返回列表副本
   （空列表即显式空作用域），非项目级返回 `None`；
4. where 构建收敛到私有方法 `_build_where()`，`search()` 仅负责短路、加锁、
   异常降级与结果转换，便于单测定点断言。

### 3.2 空作用域与降级矩阵

`degraded` 语义保持为「检索能力故障」（集合缺失、查询异常），不把业务上的
空归属污染成故障：

| 场景 | 行为 | `degraded` |
| --- | --- | --- |
| 集合获取失败（旧路径，含项目级） | `collection=None`，`search` 返回 `[]` | `True`（既有） |
| `collection.query` 抛异常（旧路径，含项目级） | 捕获后返回 `[]` | `True`（既有） |
| `doc_ids=[]` 空作用域 | 不触碰集合、不调用 `query`，直接 `[]`；`scoped_doc_ids == []` 可观察 | `False` |
| `doc_ids` 非空且正常 | 下发 `$in` where，返回命中片段 | 按实际 |

安全不变量：**项目级检索器在任何情况下都不得向 Chroma 下发 `where=None` 的
全库查询**。空归属的唯一合法行为是短路空结果；`$in` 白名单之外的文档片段
零泄漏。

### 3.3 inspect CLI 项目级入口

`register` 新增：

```python
p.add_argument("--project-id", type=int, help="项目级检索：按项目归属文档过滤（须与 --query 同用）")
```

`run(args)` 在 `args.project_id is not None` 时走新项目级分支，其余旧路径逐行
保留。归属解析抽为模块级可 monkeypatch 函数：

```python
def resolve_project_scope(project_id: int) -> tuple[dict[str, Any] | None, list[str]]:
    """返回 (项目 dict 或 None, 归属 doc_id 纯列表)。"""
```

- 内部经 `src.db.session.run_isolated` 同步驱动异步仓储
  `repository.get_project` 与 `repository.list_project_documents`；
- `get_project` 返回 `None`（项目不存在或库不可用，仓储两者同口径）→
  `(None, [])`；
- 项目存在但无归属 → `(project, [])`；
- 正常 → `(project, [d["doc_id"] for d in docs])`。

依赖方向：`src/cli/inspect.py` → `src/db` 与 `src/vectorstore`；
`src/vectorstore` **不 import** `src.db`，归属解析由调用方完成，检索层保持
可离线 Fake 测试。

退出码与输出（仅 stdout/stderr，无文件副作用）：

| 情形 | 退出码 | 输出 |
| --- | --- | --- |
| `--project-id` 未搭配 `--query` | `2` | stderr 明确参数用法错误 |
| 项目不存在 / 数据库不可用 | `1` | stderr 含项目 id 与「不存在或数据库不可用」 |
| 项目存在但无归属文档 | `1` | stderr 含项目 id、名称与「无归属文档」 |
| 检索成功 | `0` | 沿用 `_print` 文本/JSON 输出 |
| 检索成功但检索器 `degraded` | `0` | 追加 stderr 降级警告，标记结果可能为空 |

退出码 `1` 对齐 `BiddingError` 默认码，`2` 对齐 argparse 用法错误惯例；不新增
异常类、不改 `src/errors.py`。

### 3.4 输入输出与副作用

- 检索器输入：集合名、过滤入参、可选注入 client；输出：`list[dict]` 片段
  （id/text/metadata/distance，结构沿用 `_to_chunks`，不变）；
- CLI 输入：命令行参数；输出：stddown/stderr 文本与进程退出码；
- 副作用：无。不写 Chroma、不写数据库、不写文件、不触网。

## 4. 测试策略（先红后绿）

先写测试并确认因「入参/选项不存在」失败，再做最小实现。

### 4.1 `tests/test_vectorstore.py`

增强既有 `FakeCollection.query`：识别 `where["doc_id"]` 为 `{"$in": [...]}`
时按白名单过滤，等值字符串路径保持不变；新增 `query_calls` 记录每次实际
where，供断言不下发全库查询。新增用例：

1. 单元素 `doc_ids`：断言实际 where 为 `{"doc_id": {"$in": [...]}}` 且结果
   只含该 doc_id 片段；
2. 多元素 `doc_ids`：白名单内多文档全部可命中，白名单外文档零泄漏；
3. `doc_ids=[]`：`search` 返回 `[]`、`scoped_doc_ids == []`、
   `degraded is False`、Fake 集合 `query` 零调用；
4. `doc_id` 与 `doc_ids` 同传：构造抛 `ValueError`；
5. 项目级 + 集合缺失：`degraded is True` 且 `search == []`（旧降级在新入参下
   同样成立）；
6. 项目级 + 查询异常：`degraded is True` 且返回 `[]`。

### 4.2 `tests/test_cli.py`

1. parser 解析 `--project-id` 入参；
2. 成功路径：monkeypatch `resolve_project_scope` 返回多 doc_id 归属，
   monkeypatch `ChromaRetriever` 为记录构造参数的 Fake，断言退出码 `0`、
   Fake 收到 `doc_ids=` 且输出命中片段；
3. 项目不存在：`resolve_project_scope` 返回 `(None, [])`，退出码 `1`、
   stderr 提示明确；
4. 无归属：返回 `(project, [])`，退出码 `1`、stderr 含「无归属文档」；
5. `--project-id` 无 `--query`：退出码 `2`；
6. `resolve_project_scope` 组装逻辑：monkeypatch `run_isolated` 为协程驱动器
   与异步仓储 Fake，断言 None 短路与 doc_id 列表提取；
7. 旧 inspect 列表/检索两既有用例保持不变（回归保护）。

全部测试不连真实 Chroma / Embedding / 数据库 / 网络。

## 5. 安全与数据一致性

- **跨项目隔离**：项目级过滤是 `$in` 白名单，非归属 doc_id 片段物理上无法
  命中；测试以集合内预置「项目外」文档断言零泄漏，对齐 T-095
  `retrieval_expectation`；
- **禁止全库退化**：空作用域短路、互斥构造校验，杜绝 where 丢失导致跨项目
  泄漏的静默路径；
- CLI 为只读诊断：无写操作；`project_id` 经 argparse int 校验，doc_id 仅来自
  数据库归属行，不接受自由文本路径，无路径穿越/注入面；
- 不改任何持久化结构与既有接口，无数据迁移与兼容窗口。

## 6. 兼容性

- `doc_id` 旧关键字参数与缺省构造签名不变；`sections.py`、`supplement.py`、
  `inspect.py` 旧分支零改动，既有测试零回归；
- 无 DB 表结构、JSON 产物、HTTP Schema、配置项、依赖变化；
- 回滚方式：`git revert` 本卡提交，纯能力新增，回滚无数据影响。

## 7. 验收标准映射

| 任务卡验收标准 | 落点 |
| --- | --- |
| 1. 项目级只返回归属内片段、非项目文档零泄漏 | 4.1 用例 1/2，断言实际 where 与结果集 |
| 2. 空归属/集合缺失/查询异常三降级路径显式处理、不全库退化 | 4.1 用例 3/5/6 + 3.2 矩阵 |
| 3. 单 doc_id 旧构造与三调用方零改动、零回归 | 既有测试全量通过 + 4.2 用例 7 |
| 4. inspect 项目级输出与两类非零退出 | 4.2 用例 2/3/4/5 |
| 5. 全离线、ruff 零问题、pytest 只增不减、双 eval runner 通过 | 第 8 节验证命令 |

## 8. 验证命令

```powershell
uv run --frozen ruff check api src tests scripts eval
uv run --frozen pytest -q
uv run --frozen python -m eval.harness.runner
uv run --frozen python -m eval.harness.writing_runner
git diff --check
# 迭代定向：
uv run --frozen pytest tests/test_vectorstore.py tests/test_cli.py -q
```

禁止 `--real` / `--real-retrieval` 与任何网络、真实模型、付费调用。
