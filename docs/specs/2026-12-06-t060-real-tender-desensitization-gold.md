# 规格：真实招标文件脱敏管道与首份货物样本抽取层 gold（T-060）

## 1. 用户场景与业务目标

路线图 W-1「真实效果评测基线」要求 3–5 份脱敏真实招标文件支撑效果度量。T-059 已下载
两份货物类公开招标文件并登记来源（`招标文件/`，gitignored），本任务把首份货物样本
（高校网络设备公开招标，79 页）接入既有 eval 抽取评测链路：

1. 提供零网络、可复跑的「PDF → 章节归一 markdown → 确定性脱敏 → loader 可消费数据集」
   工具链，真实样本与可逆映射只存本地、不入库；
2. 产出首份真实样本的**抽取层** gold（人工核定、逐字溯源），复用 T-054 真实 caller
   模式完成一次授权付费冒烟，得到字段级 P/R/F1 与未溯源率的真实基线；
3. 离线冻结基线（`eval/datasets/golden/` 3 份合成样本）行为零变化，CI 不触网。

本任务不做编写层 gold、不处理其余 3 份真实样本、不修改 `src/` 生产代码。

## 2. 事实基线与设计决策

- 事实 F-1：源 PDF 无内置书签，标题字体存在 ToUnicode 缺陷（「第X章」被映射为
  「第X部分」），正文无独立开章标题行，章节边界只能靠文本目录 + 每页页眉标签还原。
- 事实 F-2：eval loader（`eval/harness/loader.py`）的 H1 识别正则为 `^#\s+`，
  `\s` 含换行；源 PDF 技术规格中 20 个符号字形被 PyMuPDF 抽成独立成行的「#」，
  会与下一行小标题拼成跨两行伪 H1，导致第五章约 7k 字技术参数掉出抽取单元
  （修复前该章单元仅 2738 字，修复后 9959 字，全文 9 个抽取单元）。
- 事实 F-3：初版联系人规则只匹配「联系人：姓名」，漏匹配真实文档的
  「项目负责人：侯凤成」；且姓名经 set 收集后仅按长度排序，同长度姓名的假名顺序
  依赖 PYTHONHASHSEED（6 个 seed 实测产生 6 种排序），违反「重复运行结果完全一致」
  的模块契约。
- 事实 F-4：生产 `_ensure_bid_format_items` 的确定性模板扫描以章节名包含
  「投标文件格式」为触发条件；本样本第七章名为「投标材料格式」，不触发，bid_format
  只能依赖 LLM；章节重点路由（`src/extraction/prompts.py` FOCUS_RULES）同样未命中
  该章，focus 落为 basic。
- 事实 F-5：T-054 真实模式以 `doc_id` 一致 + 链路无异常为冒烟判据，gold 差异仅作
  信息性 diff（截断 20 条），不回写 golden、不做门禁；`VOLATILE_META_KEYS` 已剔除
  model/elapsed/cache_hit/content_sha256。
- 决策 D-1（章节归一放 eval 层）：新增 `eval/realdata.py`，复用生产
  `src.parsing.local_parser._page_text` 与 `src.parsing.toc` 的页面清洗/目录解析，
  不改生产解析代码；主策略为目录定章名 + 页眉最长包含且单调不倒退归属，无目录时
  回退正文「第X章」标题切分。
- 决策 D-2（两类 PDF 缺陷的确定性归一）：`normalize_cmap` 仅改行首「第X部分」为
  「第X章」（正文「组成部分/分包」不动）；`strip_lone_hash_markers` 仅删除整行
  独立「#」，保留下一行小标题文字。
- 决策 D-3（脱敏引擎）：新增 `eval/desensitize.py` 纯函数模块。显式实体字典
  （机构/地址/项目编号/开户行）长字面量优先替换；内置规则处理电话（手机/固话/400）、
  邮箱、身份证、银行卡、联系人姓名、「万元」金额；统一「【类别+字母】」假名，
  同值同码、单趟替换避免二次命中；评分分值（如「30 分」）不按金额脱敏。
- 决策 D-4（稳定性口径）：联系人按文本首次出现位置去重并登记假名，替换串长名优先、
  同长按位置次序；不同 PYTHONHASHSEED 下输出文件 SHA-256 实测一致。
- 决策 D-5（真实数据集隔离）：`eval/datasets/real/` 加入 `.gitignore`；样本夹具
  `llm_fixtures.json` 为空对象，真实模式注入生产 DeepSeek caller；离线 runner 误用于
  该目录时 GoldenCaller 首次调用即显式 KeyError，不产生假通过。
- 决策 D-6（gold 只认真实文本）：`expected_extraction.json` 全部条目由构建脚本
  `tmp_output/t060_build_gold.py` 生成，所有标量与 source_quote 先通过与生产
  `ground_check` 同一归一规则的逐字子串断言才落盘；缺位用空字符串/空列表，不臆造。
  `score_table` 留空（评分表已由 evaluation_factors 的 quote 覆盖）；第八章空白
  《现场考察登记表》属附件而非第七章投标材料格式，不计入 bid_format_items。

## 3. 输入输出与副作用

- 输入：`招标文件/goods_zycg_6b0e7fbc.pdf`（gitignored）+ 人工维护的
  `entities.json`（原值实体字典，仅本地）。
- 中间产物：`tmp_output/t060/raw_6b0e7fbc.md`（章节归一，未脱敏；tmp_output 已
  gitignore）。
- 数据集 `eval/datasets/real/04_goods_network_zycg/`（整目录 gitignore）：
  `tender.md`（脱敏后 8 章 H1）、`meta.json`、`llm_fixtures.json`（空对象）、
  `expected_extraction.json`、`entities.json`、`mapping.json`（可逆映射，21 项）、
  `provenance.md`（公告 URL、file_id、口径与边界）。
- 代码（入库）：`eval/realdata.py`、`eval/desensitize.py`、两个 runner 的
  `--datasets-dir` 参数（默认目录不变）、`.gitignore` 新增一行、对应
  `tests/test_eval_*.py`。
- 副作用：离线命令零网络；仅一次 `runner --real --datasets-dir eval/datasets/real`
  付费触网（9 个抽取单元，实测 11 次调用，含 2 次空结果重试），报告落
  `tmp_output/eval-real/`，不写 upload/、生产 chroma_db/、logs/。

## 4. 正常 / 异常 / 边界路径

- 正常：8 章全部切分；脱敏 21 个实体（编号 1/机构 4/地址 4/联系人 2/电话 5/邮箱 1/
  金额 4）；独立规则复扫电话/邮箱/身份证/银行卡零残留；「200」仅出现在法规年份
  （2007/2008）与技术参数（200Mpps），人工复核保留。
- 边界 1：空模板字段「联系人：」后紧跟换行，规则禁止跨行吞掉下一行标签；
  「联系人：电话/姓名」等停用词不计人名。
- 边界 2：无目录 PDF 走正文标题回退；页眉重复章节名不产生新标题；目录引导点行
  保留为正文。
- 异常：PDF 无法打开/无任何「第X章」标题时显式 ValueError；未知实体类别直接报错；
  真实模式缺 `DEEPSEEK_API_KEY` 退出码 2，运行期失败退出码 1 并按样本记录异常。

## 5. 测试计划（严格 TDD，先红后绿）

- `tests/test_eval_desensitize.py`（15 项）：手机/固话/400、邮箱、同值稳定假名、
  金额与评分分值区分、空联系人不跨行、停用词、项目联系人/项目负责人标签扩展、
  **同长度姓名按文本序分配假名（跨 PYTHONHASHSEED 回归）**、计数器、空文本、
  可复跑一致性。
- `tests/test_eval_realdata.py`（11 项）：目录引导点不是标题、页眉重复不重复建章、
  前挂并入首章、无标题报错、章节顺序、CMap 修正与「组成部分」保护、页眉切章、
  全页内容保留、**独立「#」行不生成伪 H1 且小标题保留**。
- `tests/test_eval_datasets_dir.py`（6 项）：两个 runner 的离线/真实模式均透传
  `--datasets-dir`，默认目录不变，空目录保留「未在…发现样本」错误语义。
- 全部为零网络纯函数/临时目录测试，不依赖真实文件与真实 LLM。

## 6. 验收标准

1. `uv run --frozen pytest tests/test_eval_desensitize.py tests/test_eval_realdata.py
   tests/test_eval_datasets_dir.py` 全绿（32 项），并在多个 PYTHONHASHSEED 下复跑
   脱敏测试全绿；
2. 离线 `python -m eval.harness.runner` 默认 golden 3/3 精确匹配零漂移；
3. `git check-ignore -v` 覆盖 `招标文件/` 与 `eval/datasets/real/`，`git status`
   看不到任何真实 PDF/数据集/映射文件；
4. 一次授权真实冒烟 1/1 通过（smoke 判据），报告字段级指标与信息性 diff 归档；
5. gold 全部溯源断言通过，provenance 登记公告页 URL 与处理口径。

### 6.1 首次真实冒烟实测（2026-12-06，DeepSeek，非门禁）

- 冒烟通过；字段级 TP=28、FP=69、FN=62，P=0.289、R=0.311、F1=0.300；
  溯源证据单元 11 个、未溯源 2 个（18.2%）。
- 精确命中：project_name、tender_no；preliminary_review 10/10；
  evaluation_factors 6 个对象按 name 全部配对，24 个叶子中 16 个命中（name/score
  全中，category 用词与 source_quote 空白/符号归一差异导致失配）。
- 未溯源：预算金额（模型把两个不相邻单元格拼成一句）、评分因素[5]（跨分页表格
  重建，原文在「故障隔离技术措」处被分值单元格截断）。
- 已知缺口（留后续任务，本任务不改 src/）：
  1. `qualifications` 0/9——第三章合格投标人条件未被模型抽入 qualification 块，
     ch2/ch3 各触发一次空结果重试（9 单元 11 次调用）；
  2. `bid_format_items` 0/23——「投标材料格式」未命中 FOCUS_RULES 与确定性扫描的
     「投标文件格式」关键词，路由落 basic 且无兜底；
  3. tech/service/contract 模型抽取粒度更细（14/13/25 条 vs gold 7/5/7），严格
     multiset 精确匹配下计为失配，属指标口径严格性而非内容错误；
  4. 模型另填了 6 条 score_table（gold 刻意留空），以及带前后缀的 budget/deadline
     原文，归一化规则未覆盖假名金额（`_BUDGET_RE` 仅认数字）。

## 7. 不做项

- 不做编写层 gold、不跑 writing_runner 真实冒烟；不处理第二份货物样本与既有工程/
  服务样本的脱敏入库；
- 不改 `src/`、`api/`、frontend、依赖与锁文件、.env、CI；不冻结/改写既有 3 份
  golden；不 push、不开 PR、不合并（仅本地 commit）；
- 6.1 的四个缺口只记录不改生产代码；脱敏映射与真实 PDF 永不入库。
