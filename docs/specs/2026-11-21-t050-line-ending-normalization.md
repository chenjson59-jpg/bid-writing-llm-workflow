# 规格：仓库行尾规范化与工作区收口（T-050）

> 流程属性：AGENTS.md §3.2 可裁剪流程（无代码行为变化，不适用 TDD），验证方式见第 5 节。
> 执行环境：用户本机仓库根目录（PowerShell）；本卡自包含，执行者无需任何会话上下文。
> 本规格经用户确认后执行；执行者按 AGENTS.md §13 在本地台账登记状态流转。

## 1. 用户场景与业务目标

工作区相对 HEAD（d469d0e）有 167 个已跟踪文件被标记修改。实测拆解：163 个为纯行尾差异（索引 LF、工作区被翻成 CRLF），3 个为真实内容改动，1 个 uv.lock 被 2402 处镜像 URL 重写污染；另有 4 份文档未跟踪、`.git/index.lock` 残留。行尾与镜像噪声淹没真实改动，T-045～T-049 的文档工作无法干净入库。

目标：

1. 行尾策略唯一化：新增 `.gitattributes` 作为唯一事实源，仓库级 `core.autocrlf` 固定为 `false`；
2. uv.lock 恢复官方 PyPI URL（镜像重写不入库，依据 README「PyPI 镜像」节与 T-027 决策：镜像偏好保持在本机环境，不锁进仓库）；
3. 真实内容改动与新增文档单独成提交；
4. 工作区恢复干净；
5. 全程不使用 `reset --hard` / `clean -fd`（AGENTS.md §3.3）。

## 2. 事实基线（2026-11-21 实测，执行时按 3.1 复核）

| 项 | 实测值 |
|---|---|
| HEAD | d469d0e（Merge PR #34，T-023） |
| 索引 EOL | 全部 i/lf，无 CRLF blob |
| 工作区 EOL | 164 个 crlf、52 个 lf、2 个 mixed（README.md 与 docs/code-guide.md）、11 个无换行 |
| 167 个 M 的构成 | 3 个真实内容改动（AGENTS.md ±87 / README.md ±3 / docs/code-guide.md ±440）+ 163 个纯行尾 + 1 个 uv.lock |
| uv.lock | 4862 行 diff 全部为 `pypi.org`/`files.pythonhosted.org` → `pypi.tuna.tsinghua.edu.cn` 的 URL 域名替换（2402 处含 tuna）；包名、版本、hash、size 零变化（`^[+-]name = ` 与 `^[+-]version = ` 均 0 命中） |
| 未跟踪 | docs/core-code-walkthrough.md（921 行，T-047/048 成果）、docs/roadmap.md、docs/specs/2026-11-21-t050-*.md（本卡）、docs/specs/2026-11-21-t051-*.md |
| core.autocrlf | 仓库级未设置；执行机全局值以 `git config --show-origin --get core.autocrlf` 实查，无论结果，3.2 步统一固化为仓库级 false |
| .gitattributes | 不存在 |
| .git/index.lock | 残留 0 字节（沙箱 git status 副产物），3.0 步删除 |

## 3. 操作步骤（按序执行，任一步复核不符即停止并报告）

### 3.0 删除残留锁

```powershell
Remove-Item .git\index.lock -ErrorAction SilentlyContinue
```

后续任何 git 命令报 `Unable to create index.lock` 时重复本步。

### 3.1 复核诊断基线（两项都符合才继续）

```powershell
git --no-optional-locks diff --ignore-cr-at-eol --stat
# 期望：仅 AGENTS.md / README.md / docs/code-guide.md / uv.lock 四个文件

git --no-optional-locks diff --ignore-cr-at-eol -- uv.lock | Select-String -Pattern '^[+-]name = |^[+-]version = '
# 期望：零输出（证明 uv.lock 为纯 URL 重写）
```

若 uv.lock 出现包名或版本变化（说明期间发生过真实依赖变更），**停止并报告用户**，等待处置指示后按第 4 节第二分支执行。

### 3.2 固化行尾策略

新建 `.gitattributes`（仓库根，内容逐行照抄）：

```gitattributes
# 行尾策略唯一事实源：文本一律 LF 入库与检出，Windows 脚本例外 CRLF
* text=auto eol=lf
*.ps1 text eol=crlf
*.bat text eol=crlf
*.cmd text eol=crlf

# 二进制文件不做任何转换
*.pdf binary
*.png binary
*.jpg binary
*.jpeg binary
*.gif binary
*.ico binary
*.docx binary
*.xlsx binary
*.woff binary
*.woff2 binary
*.ttf binary
*.dump binary
```

```powershell
git config core.autocrlf false
```

### 3.3 提交行尾策略

```powershell
git add .gitattributes
git commit -m "chore: 增加 .gitattributes 行尾策略（文本 LF，ps1/bat CRLF，二进制免转换）"
```

### 3.4 行尾噪声消除与 uv.lock 恢复

```powershell
git add --renormalize .
git status --short
# 期望：renormalize 未暂存任何文件（索引已全 LF）；
# status 中 163 个纯行尾文件全部消失，仅剩 3 个内容文件（M）与 4 个未跟踪（??）
```

若 renormalize 暂存了任何文件（与第 2 节基线矛盾），停止并报告。

```powershell
# uv.lock 恢复官方 PyPI URL（镜像重写不入库，T-027 决策）
git restore -- uv.lock
git status --short -- uv.lock
# 期望：无输出（uv.lock 回到 HEAD 状态）
```

### 3.5 收口提交（真实改动 + 新增文档）

```powershell
git add AGENTS.md README.md docs/code-guide.md
git add docs/core-code-walkthrough.md docs/roadmap.md
git add docs/specs/2026-11-21-t050-line-ending-normalization.md
git add docs/specs/2026-11-21-t051-code-hygiene-timezone-bidid-pagination.md
git commit -m "docs: 收口 T-045~T-049 文档工作与二期改进路线图

- AGENTS.md：T-049 协作规则分级修订（87 行）
- docs/code-guide.md：T-045 按当前实现更新（440 行）
- docs/core-code-walkthrough.md：T-047/T-048 新增精读文档（921 行）
- README.md：文档导航同步（3 行）
- docs/roadmap.md + docs/specs/：二期改进路线图与 T-050/T-051 规格"
```

commit message 可按仓库风格微调，但须逐文件列明。

### 3.6 物理刷新工作区行尾（推荐执行）

把磁盘上 164 个 CRLF 文件与 2 个 mixed 文件统一为策略规定形态：

```powershell
git checkout-index --force --all
git ls-files --eol | Select-String "w/crlf"
# 期望：仅剩 *.ps1（eol=crlf 属性所致），其余全部 w/lf
```

本步必须在 3.5 完成后执行（工作区已干净）；只重写已跟踪文件，不影响 gitignored 与未跟踪内容。

### 3.7 推送

沿用仓库既有 PR 流程（分支名 `codex/t050-line-ending-normalization`），或按用户当次指示直推 main。

## 4. 异常路径与回滚

- 3.1 复核不符（环境已漂移）：停止，把实际 `--stat` 输出报告用户，等待指示；
- uv.lock 出现真实依赖变化的第二分支：`git restore` 步取消，改为将 uv.lock 一并纳入 3.5 收口提交并在 message 说明，**须经用户确认后执行**；
- renormalize 暂存了文件：索引存在非 LF blob，与基线矛盾，停止报告；
- 提交后发现内容异常：`git revert <commit>` 单提交回滚；
- 推送被拒：`git pull --rebase origin main` 后重推，禁止 force-push。

## 5. 验收标准

1. `git status --short` 为空；
2. `git --no-optional-locks diff d469d0e HEAD --ignore-cr-at-eol --stat` 仅列 3 个内容文件与 4 个新增文档（uv.lock 不在其中）；
3. `git --no-optional-locks diff d469d0e HEAD -- uv.lock --stat` 为空（uv.lock 零变化）；
4. `git ls-files --eol` 抽查：除 *.ps1 外工作区全部 w/lf（执行 3.6 后）；
5. CI 绿（无 .py/.ts 内容改动，ruff / pytest / 两 runner / npm build 应全保持绿）；
6. 按 AGENTS.md §13 更新本地台账与工作日志（T-050 状态改已完成，记录验证输出）。

## 6. 不做项

- 不修改 3 个内容文件的既有改动内容（原样入库）；
- 不处理 gitignored 文件、`招标文件/` 与其他本地目录；
- 不重写历史（无 rebase -i / filter-branch / force-push）；
- 不动 .git 内部结构（除删除 index.lock）；
- 不在本卡内执行 T-051 的任何代码改动；
- 不为行尾变化生成对外公告（内部工程卫生）。
