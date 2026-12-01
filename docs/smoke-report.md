# 冒烟测试报告 — hermes-dsh-delegation 0.3.7

日期 2026-12-01 · 环境：Hermes（本机 gateway 常驻）/ dsh `0.2.2-rc.5` / Hindsight self-hosted `127.0.0.1:8888`
被测对象：`hermes-dsh-delegation` 0.3.7（钩子 3 个、工具 0 个、系统提示词 1 段）

## 1. 结论

**可以用于真实项目开发。** 单元 96 个用例全绿；真实链路 8 个场景全部通过（其中 3 个场景在测试中被发现有问题并已修复）。不覆盖"给别人发布"所需的三项（安装链路、跨平台、长任务）。

## 2. 单元层（`python3 -m unittest discover -s tests` → 96 passed）

| 文件 | 覆盖 |
|---|---|
| `tests/test_bank_contract.py` | bank 解析（opt-in / paths 禁用 / 模板 / worktree / 显式映射 / 配置缺失）、契约解析（残缺回执 5 种形态）、作用域过滤与环境标注 |
| `tests/test_hooks.py` | block / modify / 豁免 / 空返回 / 审计落盘 / 会话 bank 追踪 |
| `tests/test_edge_matrix.py` | 路径写法（绝对、相对、`~`、尾斜杠、`..`、软链）、畸形参数（None/列表/字符串/空白 cwd）、resume 无任务、fanout 逐任务判定、失败与超时的静默 |
| `tests/test_report.py` | 审计聚合脚本（正常/坏文件/`--json`/空目录） |

## 3. 真实链路场景

| # | 场景 | 结果 |
|---|---|---|
| 1 | 项目目录 + 缺说明/验收 | 拦截，提示里带 `bank=coding-agent::<repo> (project, template …)` ✅ |
| 2 | 项目目录 + 带说明/验收（acp） | 放行、追加回执要求、**首轮回执完整** ✅ |
| 3 | 项目目录（headless `dsh_agent`） | 同上 ✅ |
| 4 | 非项目目录（`~/.hermes/cache/scratch`） | 完全不动工具结果 ✅（修复前会误报"缺回执"，见 B1） |
| 5 | `resume` 只有 session_id、无 task | 不拦截 ✅（修复前会被判"没有 task"，见 B2） |
| 6 | `fanout` 两个任务 | 逐任务判定："任务1: 回执完整 / 任务2: 回执完整"，1 轮完成 ✅（修复前整体被误报空结果，见 B3） |
| 7 | 审批场景（写工作区外 `/tmp`） | 调用正常返回，`pending_approvals` / `decision=needs-user` 如实出现，插件不卡不吞 ✅ |
| 8 | 并发两个调用（同目录同时发起） | 两个都被稳定拦截，错误信息一致，无竞态 ✅ |
| 9 | **git worktree**（`~/.dsh/worktrees/hdd-smoke`，分支 `smoke/worktree`） | 认作 `coding-agent::hermes-dsh-delegation`（与主仓库同一个 bank，`reason=template coding-agent::{gitProject}`），回执完整 ✅ |
| 10 | **长任务**（12 轮 bash + 20 余次工具调用，291s） | 回执完整、6 行纯文本无加粗无列表无代码块；`[contract]` 只在编排侧出现，dsh 自己看不到（符合设计） ✅ |

补充：`scripts/report.py` 与 `tests/test_report.py` 是**用本插件把任务派给 dsh 写出来的**（dogfood），我复核并跑通其验收命令后提交。

## 4. 本轮发现并修复的缺陷

| # | 现象 | 根因 | 修复 |
|---|---|---|---|
| B1 | 非项目目录也被要求交回执 | `transform_tool_result` 对所有 dsh 调用都判回执 | 只对落入项目 bank 的调用给结论 |
| B2 | `resume` 无 task 被拦截 | `resume` 被当作任务调用 | 无 task 的 `resume` 视为控制动作 |
| B3 | `fanout` 被判"返回空结果" | 只读顶层 `text`，而 fanout 把结果放在 `results[]` | 逐任务解析回执，审计记 `fanout: [{session_id, present, complete, missing}]` |
| B4 | 相对 cwd 不触发拦截 | 未按进程目录补全 | `abspath` 补全后再判定 |
| B5 | 软链到项目的 cwd 不触发拦截 | 未 realpath | 字面路径优先，其次按 realpath 再判一次 |
| B6 | 运行失败/超时仍索要回执 | 未检查 `ok=false` / `timed_out` | 静默返回，不改工具结果 |
| B7 | 审计全部显示"回执缺失" | 审计解析的是**已被追加脚注**的结果，脚注里空标记对先匹配 | 取"字段最多"的块 + 审计前剥掉自己的脚注 |
| B8 | 合法的通用结论被降级成项目事实 | `env_labelled` 只认行首的"dsh 运行时:"，而 dsh 常写成"…，属系统级 git 行为" | 后缀形式也认（`，属系统级 …` / `，属 dsh 运行时 …`） |
| B9 | 只有一条通用结论时，结论行与"可回流候选"行内容完全重复 | 候选块无条件输出 | 只有 1 条且无降级时不重复输出 |

（B7 只会污染审计数据、不影响使用，但会让统计结论完全失真。）

## 5. 已知边界与风险（未修复，属设计范围或 dsh 侧）

1. **不管文件系统安全。** 实测审批场景里，dsh 的 `write` 工具在 workspace-write 策略下**直接写成功**了工作区外的 `/tmp/dsh-smoke-outside.txt`（bash 则被 bwrap 限制，`/tmp` 是每次调用独立的 tmpfs）。这个插件只管记忆边界，不是沙箱；需要文件边界时应在 dsh 侧用权限策略约束，而不是指望本插件。
2. **dsh 并发同目录 headless 会返回空正文**（本轮之前复现过两次）。插件会提示"返回空结果"而不是误判缺回执，但根因在 dsh。
3. **长任务会被网关 600s 工具超时截断**（本轮有一次 480s 被掐）。插件对超时静默，不会误报。
4. **未覆盖**：真正越过 600s 网关工具超时的任务（本轮长任务 291s，超时路径只有单测覆盖）、跨重启的 `resume`、Windows/macOS。
5. **成本**：每个项目任务多约 12 行格式要求；长任务里可能被模型忽略（靠兜底解析和补交提示）。

## 6. 安装与升级（已实测通过 2026-12-01）

```bash
hermes plugins install jssda/hermes-dsh-delegation --enable   # 或裸目录名 / 完整 Git URL
hermes plugins update  hermes-dsh-delegation                  # 升级到最新 main
```

- 落点是 **`~/.hermes/plugins/<name>/`**（其它 profile 是 `~/.hermes/profiles/<p>/plugins/<name>/`），克隆在顶层、不带子目录；源码见 `hermes_cli/plugins_cmd.py:268 _plugins_dir()`。
- `--force` 只在**同源**重装时用（保留未跟踪文件）；`--ref <40 位 SHA>` 可钉住版本；`--no-enable` 装了先不启用。
- 实测记录：install 输出 `Cloning https://github.com/jssda/hermes-dsh-delegation.git…` → `Installed … /home/dev/.hermes/plugins/hermes-dsh-delegation` → `enabled` → `Gateway reloaded plugins`；`plugins doctor` 报 `manifest: … 0.3.8 (standalone)`、`0 tool(s), 3 hook(s)`；从安装副本跑 `unittest discover -s tests` 81 全绿；真实项目任务仍出「回执完整」。随后一次 `plugins update` 把 `e56d5ed..c2a4cec` fast-forward 到 0.3.9 并自动 reload。
- **开发流程**：改 `~/project/hermes-dsh-delegation` 这个克隆 → `git push` → `hermes plugins update hermes-dsh-delegation`。安装副本是独立克隆，直接改它会在下次 update 时被覆盖。

## 7. 后台通道（0.4.0）

任务文本以 `[后台]` 开头时，`dsh_agent` 不在本轮执行：插件自己起 `dsh --profile headless --json`，把状态折进 `~/.hermes/state/dsh-jobs/<id>.json`，结束时用 `ctx.inject_message` 把答案送回同一会话。

实测（真实任务，非模拟）：

| 项 | 结果 |
|---|---|
| 派活返回 | 调用立刻返回任务号（<1s），本轮结束 |
| 进度文件 | 12s 时 `running / turns=1 / step_start turn=1 / elapsed_s=42.3` |
| 收工 | 52.2s，`status=done`，`last_tool=bash`，回执完整 |
| 送达 | `delivered=true`，消息以 `[dsh 后台] ab0d10 完成 …` 出现在会话里 |
| 独立复核 | 根目录 5 个 .py、tests/ 5 个、递归 11 个，与 dsh 自报一致 |
| 审计 | 一条 `status=async, async=true, job_id=ab0d10, receipt_complete=true` |

前提与限制：

- 配置必须有 `plugins.entries.hermes-dsh-delegation.allow_gateway_injection: true`（缺省为关，缺失时任务照跑但不会自动送达）。
- 只支持 `dsh_agent`；`dsh_session` 仍同步。
- 进度是文件轮询，不是推送式流；dsh 不吐事件时只有"运行中"。
- 启动时补投"已完成但没送到"的 job；进程重启会丢在途任务的送达。

## 8. 复跑方法

```bash
cd ~/project/hermes-dsh-delegation
python3 -m unittest discover -s tests          # 96 个用例，无需 Hermes/dsh/Key
python3 scripts/report.py                      # 审计汇总（--json / --dir）
hermes plugins disable hermes-dsh-delegation && hermes plugins enable hermes-dsh-delegation
```

改插件代码后**必须**执行最后一条（或 `hermes gateway restart`）才会在常驻网关里生效；只改文档不需要。
