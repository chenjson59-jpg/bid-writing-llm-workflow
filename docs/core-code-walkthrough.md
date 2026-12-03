# 核心代码精读：从 PDF 到可审计标书

> 2026-11-14 按当前实现编写。建议阅读时间：40～60 分钟。
>
> 本文与 [code-guide.md](code-guide.md) 的分工：代码指南回答“项目有哪些模块、按什么顺序读”；本文直接沿**关键函数、核心代码片段和数据变化**解释“代码为什么这样写”。算法推导和完整边界见 [algorithms.md](algorithms.md)。
>
> 阅读约定：代码片段为突出主干做了少量省略，省略处用 `# ...` 或 `// ...` 表示；完整行为以对应源码为准。

> 只有 15 分钟时：先读第 1 节建立数据对象，再读 5.1、5.4、6.1、7.1 四段核心代码，最后读第 10 节复述主链；其余章节按需下钻。

## 1. 先抓住一条主线、四个对象

### 1.1 主调用链

```text
HTTP：routes → dispatch → tasks → pipeline
CLI：  src/cli ───────────────────→ pipeline

pipeline 内部：
PDF
  → ParsedDocument        解析结果：章节、页码、Markdown、图片
  → TenderDocument        抽取结果：评分因素、资格条件、格式要求
  → Chroma chunks         检索片段：正文、doc_id、页码、内容指纹
  → SectionPlan[]         章节计划：标题、策略、评分因素、检索问题
  → SectionDraft[]        章节草稿：正文、评审、证据、规则结果
  → BidReport             汇总报告：覆盖、占位符、规则、用量、路径
```

### 1.2 四个最重要的数据对象

| 对象 | 定义位置 | 阅读重点 |
|---|---|---|
| `ParsedDocument` | `src/parsing/models.py` | 解析器无关的统一产物，下游不直接依赖 MinerU/PyMuPDF 原始格式 |
| `TenderDocument` | `src/extraction/schema.py` | 编写链路的招标事实输入，`extraction_meta` 保存缓存、告警和未核实字段 |
| `SectionPlan` / `SectionDraft` | `src/bid_writer/schema.py` | 计划与结果分开；草稿同时保存正文、检索证据、模型评审和规则检查 |
| `BidReport` | `src/bid_writer/schema.py` | 不只统计字数，还保存三层覆盖、规则错误、检索降级、事实检查和生成参数 |

**第一个关键理解：**项目不是“一个 Prompt 输入 PDF、输出 Word”，而是多次数据转换。排查问题时，先确定坏数据出现在哪个对象，再进入对应模块。

## 2. 文档接入：HTTP 任务怎样调用解析流水线

### 2.1 `run_parse_task`：HTTP 的三阶段适配器

源码：`src/tasks.py`

```python
def run_parse_task(source_path, options, report):
    # options 决定本次 HTTP“解析任务”还要不要继续抽取、入库。
    parser = options.get("parser", "auto")
    force = options.get("force", False)

    # 阶段 1：PDF → ParsedDocument；同时写 content.md / manifest.json。
    doc = run_parse(source_path, parser=parser, force=force)

    # 轮询接口只返回摘要，不把整篇 Markdown 塞进任务状态。
    result = {
        "doc_id": doc.doc_id,          # 后续抽取、检索、编写都用它关联同一份文档
        "doc_type": doc.doc_type,
        "parser": doc.parser,           # 记录实际使用 cloud 还是 local，而非只看请求参数
        "pages": doc.pages,
        "sections": len(doc.sections),
        "source_name": doc.source_name,
    }

    extraction = None
    if options.get("extract"):
        # 阶段 2：ParsedDocument → TenderDocument，并写入 extraction.json。
        extraction = run_extraction(doc, force=force)

    ingest = None
    if options.get("ingest"):
        # 阶段 3：项目名称是附加元数据；没做抽取时仍可用空项目名入库。
        project_name = extraction.project_name if extraction else ""
        ingest = ingest_document(doc, project_name=project_name).to_dict()

    # 没执行某阶段时显式返回 None，调用方不会把“未执行”误当成“执行成功”。
    result["extraction"] = _extraction_summary(extraction) if extraction else None
    result["ingest"] = ingest
    return result
```

> **输入/输出速记：**输入是源文件路径和阶段选项，输出是任务摘要；真正的正文、抽取结果和向量片段分别落盘或入库。阅读时不要只看返回值而漏掉副作用。

这段代码有三个要点：

1. **解析、抽取、入库是三个独立阶段。** HTTP 的 `parse` 任务根据选项组合它们，所以函数名叫 `run_parse_task` 不代表只解析。
2. **入库可以不依赖抽取。** 没执行抽取时 `project_name=""`，仍然能把解析正文写入向量库。
3. **返回的是任务摘要，不是整篇正文。** 正文已经落盘，任务视图只携带 `doc_id`、页数、章节数、抽取计数和入库统计，避免轮询响应过大。

CLI 则直接调用 `run_parse`、`run_extract` 或 `run_ingest`，不经过这个适配器。

### 2.2 `run_parse`：统一两条解析路径

源码：`src/pipeline.py`

```python
def run_parse(pdf_path, *, parser="auto", force=False, strict_parser=False, api_key=None):
    # 以“文件内容”而不是文件名计算稳定标识，避免同名文件互相覆盖。
    content_bytes = pdf_path.read_bytes()
    full_hash = hashlib.sha256(content_bytes).hexdigest()
    doc_id = full_hash[:16]
    artifacts_dir = PARSED_DIR / doc_id

    # 同一个内容已经解析过就直接复用；force=True 才强制重做。
    if not force and (artifacts_dir / "manifest.json").exists():
        return load_parsed_document(doc_id)

    # 源文件也纳入统一的 doc_id 命名体系，并清理非法文件名字符。
    dest = FILES_DIR / f"{doc_id}_{_safe_filename(pdf_path.name)}"
    shutil.copy2(pdf_path, dest)

    doc = pymupdf.open(pdf_path)
    try:
        # PDF 书签提供章节层级和起始页，是后续章节切分的骨架。
        entries = read_toc(doc.get_toc(simple=True), doc.page_count)

        # 根据 parser / strict_parser / API Key 选择云端、本地或降级路径。
        stage, actual_parser = _do_parse(
            doc, entries, doc.page_count,
            parser=parser, strict_parser=strict_parser,
            api_key=api_key or settings.mineru_api_key,
            artifacts_dir=artifacts_dir, source_pdf=dest,
            # ...
        )
    finally:
        # 无论解析成功还是抛错，都释放 PDF 句柄。
        doc.close()

    # 云端和本地的中间结构在这里归一成同一种 ParsedDocument。
    return assemble(
        stage, doc_id=doc_id, parser=actual_parser,
        source_name=pdf_path.name, source_path=f"files/{dest.name}",
        source_sha256=full_hash, source_bytes=len(content_bytes),
        artifacts_dir=artifacts_dir,
        # ...
    )
```

> **阅读抓手：**`run_parse` 同时负责“标识与缓存”“选择解析器”“统一产物”三件事；真正的版面解析细节不在这个函数里，而在 `_do_parse`、`mineru_client.py` 和 `local_parser.py`。

执行顺序可以概括为：

```text
内容哈希 → 产物复用 → 源文件归一化保存 → 读取书签
→ 云端/本地解析 → 统一 assemble → content.md + manifest.json
```

**为什么 `doc_id` 用内容哈希而不是文件名？** 同名文件可能内容不同，不同名文件也可能完全相同。内容哈希让产物目录、向量元数据和编写输入使用同一个稳定标识。

**为什么还需要 `assemble`？** MinerU 返回 `content_list.json`、Markdown 和图片，本地解析返回页面文本；`assemble` 把两种中间结果都转换成 `ParsedDocument`，下游只看到统一章节和页码。

### 2.3 `_do_parse`：降级只发生在指定模式

源码：`src/pipeline.py`

```python
try:
    # auto 和 cloud 都会先尝试 MinerU；成功时记录实际解析器为 cloud。
    return _parse_cloud(...), "cloud"
except Exception as exc:
    # 用户明确要云端，或开启严格模式：不能把本地结果冒充云端成功。
    if parser == "cloud" or strict_parser:
        raise ParseError(f"MinerU 云端解析失败：{exc}") from exc

    # 只有允许降级的 auto 路径才回退本地，并保留失败原因供排查。
    return parse_local(...), "local"
```

| 请求条件 | 实际行为 | 能否静默当作云端成功 |
|---|---|---|
| `parser=local` | 直接本地解析 | 不涉及云端 |
| `auto` 且未配置 Key | 本地解析并记录 warning | 不能，实际 `parser=local` |
| `auto` 且云端失败 | 本地兜底并记录 warning | 不能，产物保留实际解析器 |
| `cloud` 且云端失败 | 抛出 `ParseError` | 不能 |
| `strict_parser=True` 且云端失败 | 抛出 `ParseError` | 不能 |

这里不能把“系统有容错”理解成“所有异常都吞掉”。显式 `cloud` 或 `strict_parser` 要求云端结果时必须失败；只有允许降级的路径才回退本地，并留下告警。

## 3. 结构化抽取：缓存、局部失败与原文核对

### 3.1 `run_extraction` 主流程

源码：`src/extraction/extractor.py`

```python
def run_extraction(doc, *, caller=None, output_dir=None, force=False):
    output_dir = output_dir or Path(doc.artifacts_dir)

    # 第一级缓存：整份抽取结果仍匹配当前文档时，连模型 caller 都不必创建。
    if not force:
        cached = _load_cached_extraction(output_dir, doc)
        if cached is not None:
            return cached

    # 生产环境默认真实模型；测试可注入固定响应的 Fake caller。
    caller = caller or DeepSeekModelCaller()

    # 按章节/重点路由切分抽取单元，避免一次把整本招标文件塞给模型。
    units = build_units(doc.sections, doc.toc, doc.markdown)

    # 第二级缓存：每个单元单独保存，中断后可以续跑。
    parts_dir = output_dir / "extraction_parts"
    _prepare_cache(parts_dir, doc, force=force)

    stats = ExtractStats()
    partials, warnings = [], []
    for i, unit in enumerate(units):
        cache_path = parts_dir / f"{i:03d}.json"
        if cache_path.exists():
            try:
                # 一个单元可能返回多个部分，所以用 extend 而不是 append。
                partials.extend(json.loads(cache_path.read_text(encoding="utf-8")))
                continue                         # 命中单元缓存，跳过模型调用
            except (json.JSONDecodeError, TypeError):
                pass                            # 缓存损坏不等于业务失败，重新抽取

        try:
            result = _extract_unit(unit, caller, stats)

            # 模型结果先经过确定性清理和原文格式兜底，再进入最终合并。
            result = _drop_misplaced_bid_format(result, unit.path, unit.title)
            result = _ensure_bid_format_items(result, unit.path, unit.title, unit.text)
            partials.extend(result)
            cache_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except ExtractError as exc:
            # 允许“部分章节失败”；warning 会进入最终 extraction_meta。
            warnings.append(f"单元「{unit.title}」抽取失败：{exc}")

    # 所有单元都失败时没有可信产物，必须显式失败，不能写空 JSON 冒充成功。
    if not partials:
        raise ExtractError("所有抽取单元均失败")

    # reduce：合并各单元 → 展平为 TenderDocument 字段 → 回原文核对。
    flat = _flatten(merge_partials(partials))
    ungrounded = ground_check(flat, _full_text(doc))
    document = TenderDocument(
        doc_id=doc.doc_id,
        doc_type=doc.doc_type,
        **flat,
        extraction_meta={
            "content_sha256": _content_sha256(doc),
            "ungrounded_fields": ungrounded,    # 核不上的字段显式暴露
            "warnings": warnings,               # 局部失败不能在成功结果里消失
            # model、调用数、耗时等省略
        },
    )
    (output_dir / "extraction.json").write_text(
        json.dumps(document.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return document
```

> **类比理解：**最终缓存像“整本书已经整理完”，单元缓存像“每章都有草稿”。整本缓存失效时，仍可能复用各章草稿，不必从第一页重新来。

### 3.2 逐层理解这段实现

#### 第一层：两级缓存

- 最终缓存：已有且匹配当前内容的 `extraction.json` 直接返回；
- 单元缓存：每个抽取单元写入 `extraction_parts/NNN.json`，中断后不必整篇重跑；
- 缓存准备和内容哈希用于避免旧文档结果被错误复用；损坏的单元 JSON 会重新抽取。

#### 第二层：局部失败与整体失败不同

单个单元失败会记录 warning，其他单元仍继续；如果最终连一个有效部分都没有，才抛出 `ExtractError`。这避免了“一个非重点章节失败，整份招标前功尽弃”，同时防止“全部失败却写出空结果”。

#### 第三层：合并后还要做确定性检查

- `_drop_misplaced_bid_format`：清理放错章节的格式条目；
- `_ensure_bid_format_items`：从原文补足格式条目；
- `ground_check`：关键字段必须能在原文找到依据，否则进入 `extraction_meta.ungrounded_fields`。

**第三个关键理解：**抽取质量不是只靠 Prompt。缓存、归一化、格式兜底、原文核对和人工校正共同构成质量链路。

## 4. 向量入库与检索：幂等和降级都在这里

### 4.1 `ingest_document`：为什么重跑不会无限累积

源码：`src/vectorstore/ingest.py`

```python
# 本次重新分块后的结果，是“期望最终状态”。
chunks = chunk_document(doc, project_name=project_name)

# 只读取当前 doc_id 的旧片段，避免影响其他招标文档。
existing = collection.get(where={"doc_id": doc.doc_id}, include=["metadatas"])
existing_ids = list(existing.get("ids") or [])
existing_hashes = {
    cid: (meta or {}).get("content_sha256")
    for cid, meta in zip(existing_ids, existing.get("metadatas") or [])
}

existing_set = set(existing_ids)
new_ids = {chunk.id for chunk in chunks}

# ID 不存在或内容哈希不同，都需要 upsert；哈希相同则可省去嵌入调用。
changed = [
    chunk for chunk in chunks
    if existing_hashes.get(chunk.id) != chunk.metadata["content_sha256"]
]

# new_ids 与 existing_set 用来区分新增、更新、失效三种情况。
added = len(new_ids - existing_set)
updated = len(changed) - added
unchanged = len(chunks) - len(changed)

# 先写入新块和变化块；只有这些块会触发嵌入。
for i in range(0, len(changed), UPSERT_BATCH):
    batch = changed[i : i + UPSERT_BATCH]
    collection.upsert(
        ids=[chunk.id for chunk in batch],
        documents=[chunk.text for chunk in batch],
        metadatas=[chunk.metadata for chunk in batch],
    )

# 再删除本次分块结果里已不存在的旧 ID，避免旧条款继续被检索到。
stale = [cid for cid in existing_ids if cid not in new_ids]
if stale:
    collection.delete(ids=stale)
```

> **一个具体例子：**旧集合有 `A(hash=1)、B(hash=1)、C`；新结果是 `A(hash=1)、B(hash=2)、D`。那么 A 为 `unchanged`，B 为 `updated`，D 为 `added`，C 为 `deleted`。Upsert 只处理 B、D，最后删除 C。

把集合状态拆开看：

| 状态 | 判定 | 操作 |
|---|---|---|
| 新块 | `chunk.id` 不在旧集合 | upsert，计入 `added` |
| 已存在但内容变化 | ID 相同，哈希不同 | upsert，计入 `updated` |
| 已存在且未变化 | ID 和哈希都相同 | 跳过，不重复嵌入 |
| 旧块已失效 | 旧 ID 不在新 ID 集合 | delete，计入 `deleted` |

**为什么先 upsert 再 delete？** 先确保新内容可用，再清理失效内容，避免先清空整个文档造成无必要的检索空窗。

**为什么不能只按 ID 判断？** ID 稳定不代表内容没变。`content_sha256` 才能识别同位置文本已经变化的情况。

### 4.2 `ChromaRetriever`：共享、过滤和显式降级

源码：`src/vectorstore/retrieval.py`

```python
class ChromaRetriever:
    def __init__(self, collection_name, *, doc_id=None, client=None):
        self._doc_id = doc_id
        self._lock = threading.Lock()
        self.degraded = False                  # 只有异常路径才置 True
        try:
            c = client or get_client()          # 复用进程内客户端，测试可注入 Fake
            self.collection = c.get_collection(
                collection_name,
                embedding_function=VolcengineEmbeddingFunction(),
            )
        except Exception:
            self.collection = None              # 允许后续以“无检索”方式继续
            self.degraded = True                # 但必须留下“检索不可用”信号

    def search(self, query, limit=None):
        if self.collection is None:
            return []                           # 初始化已失败，不再重复请求

        # 编写链路传 doc_id，确保只检索当前招标文件。
        where = {"doc_id": self._doc_id} if self._doc_id else None
        try:
            with self._lock:
                # 同一 retriever 的 Chroma 查询串行执行，避免嵌入式客户端并发问题。
                result = self.collection.query(
                    query_texts=[query], n_results=limit or settings.bid_writer_top_k,
                    where=where,
                )
        except Exception:
            self.degraded = True                # 查询/Embedding 失败同样要暴露
            return []
        return _to_chunks(result)                # Chroma 原始矩阵 → 统一片段字典列表
```

| 检索结果 | `degraded` | 含义 |
|---|---:|---|
| `[]` | `False` | 查询正常执行，但没有命中 |
| `[]` | `True` | 集合、Embedding 或查询发生异常，按无检索降级 |
| 非空片段 | 通常为 `False` | 有检索结果，但仍需校验引用和 `doc_id` |

这段代码同时解决三个问题：

1. **跨文档污染：**查询带 `where={"doc_id": ...}`；
2. **嵌入式客户端并发：**一轮编写共享 retriever，查询用互斥锁串行化；
3. **降级不可见：**失败返回空列表，但 `degraded=True` 最终写入报告。

注意：**空列表本身不能区分“正常无结果”和“检索失败”，所以必须同时看 `degraded`。**

## 5. 标书编写：总装、章节扇出和单章循环

### 5.1 `run_bid_writer`：先看总装，不要先钻进 Prompt

源码：`src/pipeline.py`

```python
# 1. 请求字典 → 有默认值和归一化行为的业务对象。
profile_obj = BidderProfile.from_dict(profile)
write_options = WriteOptions.from_dict(options)

# 2. 编写依赖的招标事实和资料要求在这里准备，而不是临时塞进 Prompt。
tender = load_extraction(doc_id)
ledger = build_fact_ledger(tender)
tender_dict = tender.to_dict()
schema = infer_profile_schema(tender_dict, PROFILE_FIELD_LABELS)

# 3. caller 外包一层计量器：角色调用仍走同一协议，但能汇总 token/费用。
meter = default_meter()
caller = meter.wrap(caller or default_caller())

# 4. 先形成 SectionPlan[]，此时还没有章节正文。
plans = plan_sections(
    tender, profile_obj,
    target_words=write_options.target_words,
    max_sections=write_options.max_sections,
    caller=caller, schema=schema,
)

# 5. retriever 绑定当前 doc_id，后续所有章节共享。
retriever = ChromaRetriever(collection_name(tender.doc_type), doc_id=doc_id)

# 6. SectionPlan[] → SectionDraft[]；每章同时保存正文、证据、评审和规则结果。
drafts = run_write_pipeline(
    plans, tender, profile_obj, write_options,
    retriever.search, caller,
    max_concurrency=settings.bid_writer_max_concurrency,
    schema=schema, report=progress, ledger=ledger,
)

# 7. 所有章节完成后才汇总；检索降级标志显式传入报告。
now = datetime.now()
markdown = assemble_markdown(...)
report = build_report(
    doc_id, tender.project_name, profile_obj.company_name,
    drafts, tender, profile_obj, now,
    schema=schema, retrieval_degraded=retriever.degraded, ledger=ledger,
)

# 8. outline.json、facts.json、sections/*.md、bid.md 落盘
#    可选导出 bid.docx；最后补全用量/路径并写 report.json
```

> **分层记忆：**`run_bid_writer` 是“总装车间”，`run_write_pipeline` 是“章节调度器”，`run_section_workflow` 是“单章生产线”，`prompts.py` 只是生产线使用的“岗位说明书”。

这段总装定义了依赖方向：

- `TenderDocument` 同时用于规划、事实表、检索集合选择和最终报告；
- `profile_obj` 提供投标人资料，缺失字段不能由模型自行补；
- `plans` 是章节执行依据；
- `drafts` 保存每章全部结果，不只是 Markdown；
- `retriever.degraded` 必须进入报告，不能在编写结束后丢失。

### 5.2 `plan_sections`：模型负责提议，代码负责归一化

源码：`src/bid_writer/workflow.py`

```python
def plan_sections(tender, profile, *, target_words, max_sections, caller, schema=None):
    # 先让 LLM 提议大纲；异常或没有合法条目时返回空列表。
    plans = _planner_llm(tender, profile, target_words, max_sections, caller, schema=schema)

    # 模型不可用并不等于无法规划：使用评分因素/格式条目构造确定性兜底大纲。
    if not plans:
        plans = _fallback_outline(tender, target_words)

    # 无论计划来自模型还是兜底，都必须经过同一套确定性归一化。
    plans = _normalize_outline(plans, tender, max_sections)
    if not plans:
        # 两种来源都无法形成计划，才属于真正的业务失败。
        raise BidWriteError("大纲规划失败：...")
    return plans
```

> **为什么不能直接执行模型返回的 JSON？**模型可能漏格式章节、重复标题、错误分配评分因素，或给出不稳定顺序。`_normalize_outline` 才是从“候选建议”变成“可执行计划”的边界。

真正保证计划可用的是 `_normalize_outline`，它继续执行：

```text
标题去重
→ 缺失格式条目补 placeholder 章节
→ 按标题、类别和章节策略映射评分因素（报价不自动生成）
→ 必要时为有分值但未归属的因素新建章节
→ 排序、max_sections 截断、重新编号
```

因此 Planner 返回的 JSON 不是直接执行命令，而是**待校验、待补全的计划候选**。

### 5.3 `run_write_pipeline`：检索与并发分别处理

源码：`src/bid_writer/graph.py`

```python
# 在创建线程池之前逐章检索：placeholder 直接给空证据，其余章节共享 retriever。
# 这段字典推导由提交任务的线程串行执行，不是每个 worker 各自检索。
retrieved = {
    plan.id: (
        []
        if plan.strategy == STRATEGY_PLACEHOLDER
        else retrieve(plan.retrieval_query or plan.title, options.top_k)
    )
    for plan in plans
}

with ThreadPoolExecutor(max_workers=max(1, max_concurrency)) as pool:
    # future → plan 的映射用于知道每个完成任务对应哪一章。
    futures = {
        pool.submit(
            run_section_workflow,
            plan, tender, profile, retrieved[plan.id],
            min_score=options.min_score,
            max_revisions=options.max_revisions,
            caller=caller, schema=schema, ledger=ledger,
        ): plan
        for plan in plans
    }

    # as_completed 按“实际完成先后”消费，而不是按章节顺序阻塞等待第一章。
    for future in as_completed(futures):
        draft = future.result()                 # 任一章节异常会在这里向上抛出
        drafts.append(draft)
        # 进度只在这个消费线程聚合，避免多个 worker 同时写进度。

# 完成顺序不等于展示顺序；最终必须恢复 SectionPlan.order。
drafts.sort(key=lambda d: d.plan.order)
```

> **为什么要最后排序？**短章节可能先完成，长章节可能后完成。如果不按 `order` 排序，每次运行的 Markdown 章节顺序都可能不同。

两个设计点：

- placeholder 章节不检索，后续 `run_section_workflow` 也不调用模型；
- future 在 worker 线程执行，但进度只在 `as_completed` 的消费线程上报，减少并发写进度造成的交错；最后按计划顺序排序，避免完成顺序改变标书章节顺序。

### 5.4 `run_section_workflow`：整个编写项目最值得精读的函数

源码：`src/bid_writer/workflow.py`

```python
# 分支 1：确定性占位章节不需要写作和语义评审，避免无意义的模型调用。
if plan.strategy == STRATEGY_PLACEHOLDER:
    markdown = placeholder_section(plan)
    return SectionDraft(
        plan=plan, markdown=markdown,
        review=ReviewResult(score=100), score_before=100, score_after=100,
        revisions=0, retrieved=retrieved,
        rule_check=check_section_rules(...),     # 占位符等规则仍会记录
    )

# 分支 2：普通章节先生成初稿，再做一次模型语义评审。
draft = _writer(plan, tender, profile, retrieved, caller, schema=schema)
review = _reviewer(plan, draft, caller)
score_before = review.score

# best_* 始终保存“当前较佳版本”，新修订稿不会直接覆盖它。
best_draft, best_review = draft, review
revisions = 0
while best_review.score < min_score and revisions < max_revisions:
    # Reviser 同时获得计划、招标事实、资料、证据和评审意见，而非只看草稿。
    revised = _reviser(
        plan, best_draft, best_review,
        tender, profile, retrieved, caller, schema=schema,
    )
    revised_review = _reviewer(plan, revised, caller)
    revisions += 1                              # 即使不采用，也消耗一次修订额度

    # 等于也接受，保证流程可以继续向更高分推进；下降则保留旧稿。
    if revised_review.score >= best_review.score:
        best_draft, best_review = revised, revised_review

# 循环结束后，对“最终选中的版本”做确定性检查，而不是检查被丢弃的版本。
rule_check = check_section_rules(
    best_draft, plan, retrieved,
    doc_id=getattr(tender, "doc_id", ""), ledger=ledger,
)
return SectionDraft(
    plan=plan, markdown=best_draft, review=best_review,
    score_before=score_before, score_after=best_review.score,
    revisions=revisions, retrieved=retrieved, rule_check=rule_check,
)
```

> **带入数字理解：**假设 `min_score=80`、`max_revisions=2`，初稿 70 分。第一次修订 75 分会被接受并继续；第二次若降到 65 分则被丢弃，最终仍交付 75 分草稿，`revisions=2`。若第一次就到 82 分，循环立即结束。

逐行看，这个函数做了四件事：

1. **策略短路：**placeholder 不调用 Writer/Reviewer；
2. **有限修订：**低分才修，次数有上限，避免无限循环和不可控费用；
3. **保留较佳草稿：**修订分数下降时不覆盖；
4. **语义与规则分离：**Reviewer 决定修订循环，最终规则结果独立挂到草稿。

**重要边界：**“分数不下降”只代表当前 Reviewer 的语义评价没有下降，不等于事实更准确或合规。规则错误也不会被转换成一个 Reviewer 分数。

## 6. 质量报告：三层覆盖、五类规则和事实表

### 6.1 三层覆盖为什么写成漏斗

源码：`src/bid_writer/coverage.py`

```python
# 计划层：只看评分因素是否被分配到章节，不看正文内容。
candidates = [d for d in drafts if name and name in d.plan.scoring_factors]
plan_covered = bool(candidates)

# 正文层：从候选章节中排除 placeholder，再检查正文是否出现归一化因素名。
body_drafts = [
    d for d in candidates
    if d.plan.strategy != STRATEGY_PLACEHOLDER
    and _body_mentions(d.markdown, name)
]
body_covered = plan_covered and bool(body_drafts)

# 证据层：只从正文已覆盖的章节继续筛选，因此不会越过前面的漏斗。
evidence_drafts = [d for d in body_drafts if _has_valid_evidence(d, doc_id)]
evidence_covered = body_covered and bool(evidence_drafts)
```

> **单因素例子：**“技术方案”已分配给 `section_2`，所以计划覆盖为真；`section_2` 正文也包含该因素名，所以正文覆盖为真；但它没有合法引用，因此证据覆盖为假，`gaps=["evidence"]`。这比只显示“未覆盖”更能告诉人工该补什么。

每个评分因素依次通过：

```text
计划覆盖：分配了吗？
  ↓ 只有通过者进入下一层
正文覆盖：非占位正文出现因素名了吗？
  ↓ 只有通过者进入下一层
证据覆盖：有同 doc_id 片段和合法范围内引用吗？
```

这解释了为什么必须满足 `evidence ⇒ body ⇒ plan`。正文层使用去空白后的词面匹配，不是完整语义判断；证据层是确定性证据信号，不证明每句话都忠实于原文。

### 6.2 `check_section_rules`：模型之外的第二条结果通道

源码：`src/bid_writer/rules.py`

```python
# markers 来自正文中的纯数字引用，如 [1]；retrieved 是本章实际传给 Writer 的证据。
if markers and not retrieved:
    errors.append({"code": CITE_EMPTY, ...})    # 没证据却引用，编号本身无意义
elif markers:
    # 合法编号从 1 开始，最大不能超过本章实际片段数。
    if any(n < 1 or n > len(retrieved) for n in numbers):
        errors.append({"code": CITE_OUT_OF_RANGE, ...})

    # 防止其他 doc_id 的片段混入当前章节证据。
    if _doc_mismatches(retrieved, doc_id):
        errors.append({"code": CITE_DOC_MISMATCH, ...})

# 具体金额、报价/让利百分比等客观禁令由正则检查，不交给模型自评。
if _quote_hits(markdown):
    errors.append({"code": QUOTE_FORBIDDEN, ...})

# 事实表来自 TenderDocument；用于发现预算、工期、项目名等口径冲突。
errors.extend(check_fact_consistency(markdown, ledger))
return RuleCheckResult(
    section_id=plan.id,
    passed=not errors,                           # 任一确定性错误都会使 passed=False
    citation_markers=markers,
    errors=errors,
    placeholders=extract_placeholders(markdown), # 待办也保留，供报告和工作台使用
)
```

> **阅读时注意：**`passed=False` 是报告中的质量信号，不是任务状态。后台任务仍可能 `succeeded`，表示“产物生成流程完成”，并不表示“所有规则通过”。

阅读重点是**输入来源**：`retrieved` 必须是本章实际传给 Writer 的片段，不能为了通过检查另外检索一批；`doc_id` 用来识别跨文档片段；`ledger` 来自招标抽取结果，而不是生成正文。

当前规则结果会进入报告和前端风险展示，但任务仍可能完成并留下草稿。**任务执行成功不等于规则全部通过。**

### 6.3 `FactLedger`：保存事实，也保存来源

源码：`src/bid_writer/facts.py`

```python
@dataclass
class Fact:
    fact_type: str       # 事实类别，如 budget、duration、project_name
    label: str           # 面向报告/人工阅读的中文名称
    value: str           # 归一化后的比较值，而不是随意生成的答案
    unit: str            # 归一化单位，如元、天
    raw_text: str        # 原文证据片段，供人工回查
    source: str          # 来源字段或章节位置
    confidence: float    # 来源可靠程度，例如结构化字段高于自由文本扫描
    reviewed: bool = False
```

> **为什么同时保存 `value` 和 `raw_text`？**`value` 用于确定性比较，`raw_text` 用于解释“这个结论从哪里来”。只保存归一值会丢失审计依据，只保存原文又难以稳定比较。

`build_fact_ledger(tender)` 从结构化字段和文本中收集预算、保证金、工期、有效期、项目名称与编号；金额和工期做受控归一，同类型冲突事实保留。正文扫描到不一致口径时生成 `FACT_MISMATCH`。

它不做两件事：

- 不根据缺失信息创造事实；
- 不把“1 个月=30 天”“工作日=自然日”等业务假设当成通用真值。

## 7. 章节后处理：为什么不能只改 `bid.md`

### 7.1 单一事实源

源码：`src/bid_writer/sections.py`

```text
sections/index.json   章节 ID、顺序、计划、评审分数、编辑和锁定状态
sections/*.md         每章正文
        │
        └→ load_drafts → assemble_markdown / build_report / markdown_to_docx
                         → bid.md / report.json / outline.json / bid.docx
```

`save_section` 的核心非常短：

```python
# 旧产物如果没有 sections/，ensure_sections 会先根据 bid.md 和 outline 补齐。
entries = ensure_sections(bid_dir)
entry = _find(entries, section_id)

# 修改正文时只写对应单章，并记录“人工编辑”状态。
if markdown is not None:
    _write_body(bid_dir, entry, markdown)
    entry["edited"] = True

# 锁定状态独立于正文；锁定章节之后不会被批量重写。
if locked is not None:
    entry["locked"] = bool(locked)

# index 与单章正文一起构成下一次重建的事实来源。
_write_index(bid_dir, entries)

# 不直接拼接返回值，而是统一重建 bid.md、outline、Word 和报告。
return rebuild_artifact(bid_dir, extra_warnings=notes)
```

> **为什么 `markdown=None` 仍然可以调用？**因为“只切换锁定状态”也是合法操作。`markdown` 和 `locked` 分别判断，避免用真假值误判空字符串或 `False`。

如果只修改 `bid.md`，下一次从章节重建时改动就会丢失，而且报告仍基于旧章节计算。因此所有编辑都要先改章节事实源，再派生汇总文件。

### 7.2 `rebuild_artifact`：重建新内容，也保留历史信号

源码：`src/bid_writer/sections.py`

```python
# 从磁盘事实源重新加载，而不是沿用内存里可能已经过期的 drafts。
tender = load_extraction(doc_id)
drafts = load_drafts(bid_dir)
profile = BidderProfile(company_name=company)
ledger = build_fact_ledger(tender)

# 根据当前单章重新计算正文、覆盖和规则结果。
markdown = assemble_markdown(...)
report = build_report(..., drafts, tender, profile, now, ledger=ledger)

# 下面保留的是“历史身份信息”，而不是本次重新计算的质量数据。
report.generated_at = report_data["generated_at"]       # 首次生成时间不变
report.updated_at = now.isoformat(timespec="seconds") # 本次编辑时间更新
report.supplement_of = report_data.get("supplement_of", "")
report.retrieval_degraded = bool(report_data.get("retrieval_degraded"))
report.write_options = dict(report_data.get("write_options") or {})

# 重写 outline、bid.md；尝试重建 Word；最后写 report.json。
```

> **哪些字段重算，哪些字段保留？**正文、覆盖、规则等由当前章节重算；首次生成时间、补写来源、原生成参数和历史检索降级信号保留。这个区分防止“重建一次报告，历史风险反而消失”。

这里最容易忽略的是 `retrieval_degraded` 的**粘性保留**：编辑/重写重建报告时没有重新创建完整检索上下文，不能因为新计算默认 `False` 就把原来的检索降级信号抹掉。

### 7.3 重写、补写和占位符不是同一条路径

| 操作 | 输入 | 输出与限制 |
|---|---|---|
| `rewrite_sections` | 当前产物、目标章节、原 `write_options` | 原地重写未锁定章节，锁定章节跳过 |
| `run_supplement` | 旧产物和报告中的计划覆盖缺口 | 追加补充章节，生成带 `supplement_of` 的新产物 |
| `fill_placeholders` | 用户提供的 marker/value | 确定性替换，跳过锁定章节，统一重建 |

不要把占位符填充理解成又一次 LLM 自由生成，也不要把补写和原地重写混为一谈。

## 8. 异步任务与前端轮询：状态怎样跨层传递

### 8.1 两种后端，一套核心执行函数

源码：`api/dispatch.py`

```text
submit_parse / submit_bid / submit_supplement / submit_section_rewrite
  → 生成 job_id 和 meta
  → upsert_task_sync 写历史（尽力而为）
  → _get_backend().submit(...)

CeleryBackend.submit → 对应 Celery task.apply_async
LocalBackend.submit  → 内存 _jobs + ThreadPoolExecutor.submit(_run)

两种后端最终都调用：
run_parse_task / run_bid_task / run_supplement_task / run_section_rewrite_task
```

所以排查业务逻辑时优先看 `src/tasks.py` 和 `pipeline.py`，排查排队、状态或持久性时才进入 `dispatch.py`。

local 后端有三个边界：

- 任务视图在内存中，进程重启即丢失；
- 取消是写入取消标记并阻止结果写回，不是强杀工作线程；
- 数据库任务历史是另一层存储，不能把内存任务视图和永久历史混为一谈。

### 8.2 `ProgressReporter`：记录完整快照，节流对外发送

源码：`src/tasks.py`

```python
def report(self, message):
    # 每条消息都先进入内存并写 trace；节流只影响对外 sink，不影响业务记录。
    self._messages.append(message)
    stage(message)

    now = time.monotonic()
    if now - self._last < _PROGRESS_THROTTLE:
        return                                  # 0.5 秒窗口内不重复推送
    self._last = now
    self._flush()                               # sink 异常在 _flush 内隔离

def snapshot(self):
    # 返回最近 50 条，任务结束时仍可写入最终结果。
    return self._messages[-_PROGRESS_KEEP:]
```

> **节流不等于丢弃所有中间信息。**短时间内多条消息仍先进入 `_messages` 和 trace，只是减少频繁写 Celery/内存任务视图的次数；最终快照又有 50 条上限，避免任务结果无限膨胀。

节流只限制 `sink` 的调用频率，消息仍先进入内存列表；最终快照最多保留最近 50 条。`stage(message)` 同时把进度文案送入 job trace，因此进度和阶段观测能够关联。

### 8.3 前端 poller：终态停轮询，但任务不消失

源码：`frontend/src/App.tsx`

```tsx
// inFlight 位于 effect 闭包内，在同一个 poller 生命周期中共享。
let inFlight = false
const tick = async () => {
  // 上一轮仍在等待网络响应时，本轮直接跳过，避免轮询重入。
  if (inFlight) return
  inFlight = true
  try {
    await pollOnce()
  } finally {
    // 成功或异常都必须释放锁，否则一次失败后轮询会永久停摆。
    inFlight = false
  }
}
const timer = window.setInterval(tick, 1500)
```

> **为什么不能只增大轮询间隔？**网络延迟没有固定上限，再大的间隔也可能重入。在途锁解决的是“上一轮未完成时不能开始下一轮”，间隔只决定正常情况下的请求频率。

`pollOnce` 对每个可轮询任务执行：

```tsx
// 获取服务器最新任务视图，同时保留上一份快照用于识别状态迁移。
const job = await getJob(jobId)
const prev = pollPrevRef.current.get(jobId) ?? null
const outcome = decidePollOutcome(prev, job)

// 无论是否刚到终态，都先更新全局快照，保证页面看到最新结果。
setJobs((prev) => upsertJobSnapshot(prev, jobId, job))

// 只有“非终态 → 终态”这一次迁移触发历史刷新和一次性回调。
if (outcome.terminalTransition) {
  // 刷新历史，并取出一次性 settled callback
}

// settled 表示“不再轮询”，不是从 jobs 数组删除；任务行仍可供用户查看。
if (outcome.stopPolling) {
  setJobs((prev) => markJobSettled(prev, jobId))
}
```

> **三个概念分开：**`job.status` 是服务器状态，`settled` 是前端是否停止轮询，`closed` 是用户是否关闭任务行。把三者混成一个布尔值，会导致终态任务消失或完成后仍持续请求。

这段实现区分三个状态概念：

1. **服务器任务状态**：接口返回 pending/running/succeeded/failed；
2. **是否继续轮询**：终态后 settled，不再请求；
3. **是否在前端保留**：终态快照仍留在全局任务栏，用户显式关闭才移除。

`inFlight` 防止上一轮慢请求未结束时再次进入；`jobsRef` 让长期存在的 poller 读取最新任务集合，避免闭包捕获旧 state。

## 9. 用测试反读核心代码

阅读实现后，建议对照以下测试，先看输入和断言，再看如何构造 Fake：

| 要理解的行为 | 测试文件 | 重点看什么 |
|---|---|---|
| 解析/抽取/入库编排 | `tests/test_pipeline.py`、`tests/test_progress_callbacks.py`、`tests/test_api.py` | 阶段选项、产物路径、进度与任务视图 |
| 抽取容错和缓存 | `tests/test_extraction.py` | 非法 JSON、截断、失败单元、缓存命中 |
| 幂等与降级 | `tests/test_vectorstore.py` | added/updated/deleted/unchanged、检索异常标记 |
| 写作和修订 | `tests/test_bid_writer.py` | Fake caller 响应顺序、降分修订不覆盖 |
| 三层覆盖 | `tests/test_coverage.py` | plan/body/evidence 的漏斗和 gaps |
| 规则与事实 | `tests/test_rules.py`、`tests/test_facts.py` | 规则码、引用边界、事实归一和冲突 |
| 章节一致性 | `tests/test_sections.py` | 编辑、锁定、重写、占位符和旧产物补齐 |
| 前端任务状态 | `frontend/tests/task_state.test.ts`、`app_multi_job_queue.test.tsx` | 终态迁移、多任务、回调和在途锁 |

一个实用的阅读方法是：**选一个规则，先写最小输入，预测输出，再运行对应测试。** 例如给 `check_section_rules` 传入空检索和正文 `[1]`，应得到 `CITE_EMPTY`，整个过程不需要模型或网络。

## 10. 读完后按这条链复述

如果能不看文档复述下面这条链，就已经掌握核心代码：

```text
上传文件
→ run_parse 生成 doc_id 和 ParsedDocument
→ run_extraction 缓存/合并 TenderDocument，并标记未核实字段
→ ingest_document 用内容指纹幂等写 Chroma
→ run_bid_writer 构建事实表、资料 schema 和章节计划
→ run_write_pipeline 准备检索证据并并发 run_section_workflow
→ run_section_workflow 完成写作、有限修订和规则检查
→ build_report 计算三层覆盖、占位符和风险
→ sections/index.json + 单章正文作为后处理事实源
→ rebuild_artifact 统一重建 Markdown、Word、大纲和报告
→ dispatch/tasks 暴露任务状态，App 统一轮询并保留终态快照
```

最后记住三句话：

1. **先找数据对象，再找转换函数，不要从 Prompt 开始猜全系统。**
2. **模型负责语义，确定性代码负责结构、状态、引用、事实和产物一致性。**
3. **允许降级不等于隐藏失败；任务成功不等于内容可以直接提交。**
