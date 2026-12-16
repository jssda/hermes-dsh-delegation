# 0.6 方案：默认异步 + 工作树隔离

状态：已定稿（用户 2026-12-09 审核通过）。本文件是两个开发分支的基线。
实现对齐：0.6.0 曾误写成单数 `.agent/worktrees/`，0.6.1 起按本文约定改为复数 `.agents/worktrees/`，`delegate.py new` 会把 `.git/info/exclude` 里的旧行迁移为新行并在工作树根写 `.gitignore` 内容 `*`。0.6.2 起 `delegate.py merge` / `drop` 放宽为可操作 `.agents/worktrees/` 下任意合法工作树（含 dsh 建的 `dsh-<8hex>` 树），分支以 `git worktree list` 为准；`new` 仍只建 `hermes-dsh-<slug>-<4hex>`。

## 0. 目标与非目标

**目标**
1. 异步成为默认：派活不再占住本轮，完成经注入回传；模型不能再"派完就等"。
2. 并发靠分区而非互斥：一次派活一棵工作树，树之间物理隔离；主检出只做审查与合并。

**非目标**
- 插件不建树、不删树、不合并：`git worktree` 的增删由运维脚本 `scripts/delegate.py` 负责，不注册为插件工具，不进 `provides_tools`。
- 不依赖 dsh 的 worktree 插件（`@deepseek-ai/dsh-experimental-tool-worktree` 只挂在 web profile，acp/headless 没有）。
- 不改 `contract.py` / `bank.py` 的记忆边界逻辑。

## 1. 工作树约定（固定值，不做成配置）

| 项 | 值 |
|---|---|
| 根 | `<repo>/.agents/worktrees/`（复数，与 dsh 习惯对齐） |
| 名字 | `hermes-dsh-<slug>-<4hex>`，slug `^[a-z0-9][a-z0-9-]{1,40}$` |
| 分支 | `hermes-dsh/<slug>-<4hex>` |
| base | 派活时 `git -C <repo> rev-parse HEAD` |
| 排除 | `.git/info/exclude` 幂等追加 `.agents/worktrees/`（不改仓库 `.gitignore`；建树时另写 `.agents/worktrees/.gitignore` 内容 `*` 与 dsh 对齐） |
| skills | 建树后软链 `.dsh/skills`、`.agents/skills`、`.claude/skills`（存在才链） |

`dsh` 自己建的树用 `dsh-` 前缀，本插件的树用 `hermes-dsh-` 前缀，一眼可分。

`new` 只生成并接受上表的 `hermes-dsh-<slug>-<4hex>` 名字与 `hermes-dsh/<slug>-<4hex>` 分支。`merge` / `drop` 放宽到 `<repo>/.agents/worktrees/` 下任意合法工作树名（拒绝空名、以 `.` 开头、含 `/`、`\` 或 `..`），因此也能操作 dsh 建的 `dsh-<8hex>` 树；目标必须出现在 `git worktree list` 且在受管根目录下，分支一律读取条目里的实际 `branch`（`dsh-xxxxxxxx` 树合并/删除的是同名分支，不猜 `hermes-dsh/` 前缀；`--keep-branch` 仍生效）。

## 2. 需求一：默认异步（无配置项）

- **行为**：`dsh_agent` 与 `dsh_session`（`prompt` / `fanout` / 带 task 的 `resume`）一律不在本轮执行，转后台 job；task 含 `[同步]` 时走原同步路径（唯一 opt-out）。没有 `async.mode`，没有开关，默认就是 always。
- **前置校验**：读 Hermes 配置 `plugins.entries.hermes-dsh-delegation.allow_gateway_injection`；不是 `true` 时不 offload（降级同步），并在返回消息里给一行告警。这是唯一读配置的地方。
- **执行器**：`dsh_agent` 走现有 `jobs._spawn`（headless）；`dsh_session` 新增 ACP runner——线程内 `handle_function_call("dsh_session", args, skip_pre_tool_call_hook=True)`，取不到时降级 headless 并记 warning，不抛异常。
- **轮询硬闸**：`pre_tool_call` 拦 `read_file` / `search_files`，条件是该路径命中 `~/.hermes/state/dsh-jobs/`、job `running`、已用时长 < 60 秒 → block："还在跑（已 Ns），结束本轮，完成会注入。" `terminal` 不拦。
- **job 记录**新增 `transport`、`session_id`、`worktree`、`branch`、`base_oid`；审计新增 `offload_reason`、`transport`、`poll_blocked`。

## 3. 需求二：工作树隔离与主检出保护

`workspaces.py` 三条断言，在现有 brief/acceptance 守卫之后执行：

1. **必须在工作树里**：目标 `git rev-parse --show-toplevel` 要在 `<repo>/.agents/worktrees/` 下；否则 block，消息给出 `scripts/delegate.py new --repo … --task …`。
2. **一树一主**：该 toplevel 已有另一个 live owner（已知 dsh session 或 `status=running` 的 job）→ block，消息带 owner id、任务摘要、已跑时长。
3. **主检出只读**：toplevel 等于主检出时，仅当 task 以 `[只读]` 开头才放行。

台账复用现有 `_SESSIONS` + `dsh-jobs/*.json`，不新增状态文件。审计新增 `worktree`、`branch`、`base_oid`、`workspace`、`workspace_owner`、`workspace_block`。

`scripts/delegate.py`（纯标准库，argparse，运维脚本）：

```
new   --repo R --task slug             → worktree add -b（只建 hermes-dsh-<slug>-<4hex>）；写 exclude；软链 skills；输出 JSON
list  --repo R                         → 树/分支/base/是否有 running job（两类树都列出）
merge --repo R --name N [--no-ff]      → 主检出合并 N 在 git worktree list 中的实际分支；冲突非 0 退出，不自动解
drop  --repo R --name N [--keep-branch] → worktree remove --force（+ 删除实际分支，--keep-branch 保留）
```

## 4. 系统提示与文档

`SYSTEM_PROMPT`、`README.md`、`plugin.yaml`（0.6.0）由合并后统一改，两个任务都禁止触碰。

## 5. 并发开发拆分

| | 任务 A：默认异步 | 任务 B：工作树隔离 |
|---|---|---|
| 独占新增 | `config.py`、`tests/test_async_mode.py` | `scripts/delegate.py`、`workspaces.py`、`tests/test_workspaces.py` |
| 独占修改 | `jobs.py` | — |
| 轻碰 | `__init__.py`（`_offload` + offload 判定）、`audit.py`（3 字段） | `__init__.py`（3 行断言 + 记账）、`audit.py`（6 字段） |
| 禁止 | README、plugin.yaml、contract.py、bank.py、SYSTEM_PROMPT、transcript.py | 同左 |

冲突面：`__init__.py` 两处小 hunk、`audit.py` 两处小 hunk，合并时手工解。

## 6. 编排步骤

1. 方案 commit 到 main（本文件）。
2. 手动 `git worktree add` 两棵树（`hermes-dsh-async-*`、`hermes-dsh-guard-*`），写 `.git/info/exclude`。
3. 两条 `[后台] dsh_agent`，`cwd` 分别指向两棵树，任务含【派活说明】+【验收】。
4. 跑的同时只读 `dsh-jobs/*.json`（terminal 读，不受 poll_guard 影响）。
5. 收工 → 各自复跑验收 → merge 到 main → 主树全量测试 → `worktree remove` + 删分支。
6. `hermes plugins disable/enable hermes-dsh-delegation` 重载；端到端验三件事：默认异步不回等、同树第二次派活被拦、另一棵树并行放行。

## 7. 已知风险

| 风险 | 处置 |
|---|---|
| `handle_function_call` 签名随 Hermes 版本变 | 取不到就降级 headless，测试用 fake |
| `.agents/worktrees` 在仓内污染 `git status` | 建树时写 `.git/info/exclude` 与 `.agents/worktrees/.gitignore`；merge 前自检 |
| worktree 共享 `refs/objects` | 树里禁止 `git gc`/`fetch`/`branch -D`，由主检出执行 |
| skills 不随树复制 | `delegate.py new` 软链，存在才链 |
| 前端项目每棵树独立依赖 | 本仓纯 Python 不触发 |
| 两分支都改 `__init__.py` / `audit.py` | 已按 hunk 切分，手工合并 |
