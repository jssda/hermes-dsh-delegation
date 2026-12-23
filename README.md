# hermes-dsh-delegation

让 Hermes 把开发任务交给 dsh 去做的时候，**不要把项目记忆记到错的地方**，并且**要求 dsh 干完活交代清楚**。

一句话：它是 HERMES 派活前的一道检查，不管具体怎么写代码。

---

## 目录

- [先看两个场景](#先看两个场景)
- [三个角色](#三个角色)
- [整张图](#整张图)
- [它到底做了什么](#它到底做了什么)
- [装上以后是什么样](#装上以后是什么样)
- [长任务：派出去就不用等](#长任务派出去就不用等)
- [读 dsh 会话：三个只读工具](#读-dsh-会话三个只读工具)
- [需要什么](#需要什么)
- [安装](#安装)
- [换一台电脑怎么复刻](#换一台电脑怎么复刻)
- [少了某一样会怎样](#少了某一样会怎样)
- [常见问题](#常见问题)
- [想更深入看这里](#想更深入看这里)

---

## 先看两个场景

**场景一：记忆记到别人柜子里了**

你让 Hermes 修一个项目里的 bug。Hermes 把活交给 dsh，但没告诉它"在哪个目录干活"。dsh 就在 Hermes 自己的工作目录里干完了活，顺手把"这个项目的经验"存进了**公共档案柜**（Hermes 自己的记忆）。

下次你在另一个项目里问 Hermes 类似问题，它会翻出一堆只对上一个项目成立的经验，当成通用知识用。

**场景二：干完活不交代**

dsh 干完了，回了一大段话。你想知道的其实是三件事：改了哪些文件？存了什么记忆？有没有什么坑值得下次注意？——它没按这个格式说，你得自己去读 diff、翻会话记录。

这两个问题的根源是同一个：**Hermes 派活时没人规定后果**。

## 三个角色

| 角色 | 干什么 | 打个比方 |
|---|---|---|
| **Hermes** | 拆任务、验收结果、长期记忆 | 工头：接活、分活、看结果 |
| **dsh** | 真正读写代码、跑测试 | 工人：活是他干的 |
| **Hindsight** | 存记忆的服务 | 档案室：一排柜子，每个项目一个柜子 |
| **本插件** | 派活前的一道检查 | 工头派活前的交接单制度 |

Hindsight 里那些"柜子"叫 **bank**。Hermes 自己有一个公用柜子（名字叫 `hermes`），每个项目各有一个自己的柜子（名字形如 `coding-agent::项目名`）。

关键点：**dsh 往哪个柜子里记，不看它心里想什么，只看你让它"在哪个目录干活"（`cwd`）**。目录是项目目录，就记进项目柜子；目录不是，就记进公用柜子。所以"目录传错"= "记忆记到别人柜子里"。

## 整张图

```
┌────────────────────────────────────────────────────────────────────────┐
│ 入口：你怎么跟它说话                                                   │
├────────────────────────────────────────────────────────────────────────┤
│ TUI · CLI · Telegram · 微信 · 钉钉 · QQ bot · cron 定时任务            │
└────────────────────────────────────────────────────────────────────────┘
                                     ▼
                                  一句话
┌────────────────────────────────────────────────────────────────────────┐
│ Hermes（工头 + 自己的长期记忆）                                        │
├────────────────────────────────────────────────────────────────────────┤
│ 记忆 provider = Hindsight  →  bank「hermes」公用柜子                   │
│                                                                        │
│ 插件 dsh                 → 暴露 dsh_agent / dsh_session 两个工具       │
│ 插件 hermes-dsh-delegation → 3 个钩子：算 cwd→bank、管交接单、写审计   │
└────────────────────────────────────────────────────────────────────────┘
                                     ▼
              起一个 dsh 进程，它的工作目录 = 派活时传的 cwd
┌────────────────────────────────────────────────────────────────────────┐
│ dsh 0.2.2（工人：真正读写代码、跑测试）                                │
├────────────────────────────────────────────────────────────────────────┤
│ 工具：read / write / edit / bash / 任务编排                            │
│ 记忆插件 hindsight-coding-agents（挂在 dsh 上）                        │
│ 规则：cwd 落在哪个仓库，就写哪个仓库的柜子                             │
└────────────────────────────────────────────────────────────────────────┘
                                     ▼
                             读写文件、跑测试
┌────────────────────────────────────────────────────────────────────────┐
│ 磁盘上的仓库（代码在这里）                                             │
├────────────────────────────────────────────────────────────────────────┤
│ ~/project/仓库A    ~/project/仓库B                                     │
│ ~/project/仓库C    ~/project/仓库D                                     │
└────────────────────────────────────────────────────────────────────────┘
        ⇅  Hermes 和 dsh 各自用 HTTP + token 连同一个 Hindsight
┌────────────────────────────────────────────────────────────────────────┐
│ Hindsight（档案室：所有记忆都在这，127.0.0.1:8888）                    │
├────────────────────────────────────────────────────────────────────────┤
│ bank「hermes」                     ← Hermes 写的公用记忆               │
│ bank「coding-agent::仓库A」        ← 仓库A 自己的柜子                  │
│ bank「coding-agent::仓库B」        ← 仓库B 自己的柜子                  │
│ bank「coding-agent::仓库C」                                            │
│ bank「coding-agent::仓库D」                                            │
└────────────────────────────────────────────────────────────────────────┘
```

看着这张图容易搞混的两个地方，先说清楚：

- **仓库在磁盘上，柜子在 Hindsight 里**，是两个东西。仓库是代码目录，柜子是记忆库；两边靠"`cwd` → 柜子名"这条规则对应起来。
- **入口只有 Hermes 有**。微信、钉钉、QQ bot 这些都是跟 Hermes 说话，dsh 没有对外通道，它只被 Hermes 叫起来干活。

## 它到底做了什么

只在**这次调用会写进项目柜子**的时候才管。三种要求：

1. **说清在哪儿干。** 必须明确写出工作目录，不能空着让 dsh 自己猜。
2. **说清干什么、怎么算干完。** 任务里要包含两段：
   - `【派活说明】`：背景、用什么工具链、有什么约束
   - `【验收】`：跑什么命令或者看什么结果才算完成
   缺一段就拦下来，并在提示里告诉你"这次会记进哪个柜子"。
3. **干完交交接单。** 插件自动在任务末尾补一段格式要求，dsh 的最后一次回答必须包含这 6 行：

   ```
   【收工回执】
   改动：一句话说明改了什么
   项目记忆：存进本项目柜子的要点
   通用结论：换一个项目也成立的发现（要注明是哪个环境下的现象）
   未确认：没验证的点或风险
   【/收工回执】
   ```

   少字段会被告知少了哪几个、用哪个 session 补交。

**不管的时候：** 你在临时目录里让 dsh 写个小脚本、修个格式，插件一个字都不插嘴——那种活不产生项目记忆，不需要交接单。

## 装上以后是什么样

第一次，你想要一个"修一下登录 bug"的活，直接派了出去：

```
[dsh-delegation] 这次调用会写进项目记忆，但缺少契约要求：
  - 没有显式 cwd
  - 没有【派活说明】
  - 没有【验收】
  目标：cwd=…/project/my-app → bank=coding-agent::my-app
```

提示里连"会落到哪个柜子"都告诉你了。补上之后：

```
【收工回执】
改动：修正 token 过期判断，登录页补了错误提示
项目记忆：已记录本项目登录态的存储位置与测试命令
通用结论：无
未确认：只在 Chromium 里试过，Safari 未验证
【/收工回执】
```

而 Hermes 这边看到的是：

```
[contract] 回执完整。
```

除此之外，每次调用都会在 `~/.hermes/state/dsh-calls/` 留一条记录（用了哪个目录、落到哪个柜子、有没有交交接单），可以用仓库里的 `scripts/report.py` 统计。它只做判定和提示，从不替你往别人的柜子里写东西。

## 默认异步：派出去就不用等

dsh 的工具调用本身是**同步**的：调一次，这一轮就等在返回值上，最长半小时。干等是最难受的体验，所以 0.6 起**所有任务调用默认都走后台**——不用再加任何前缀：

```python
dsh_agent(task="把整个模块改成异步
【派活说明】…
【验收】pytest -q", cwd="/home/dev/project/shop-api/.agents/worktrees/hermes-dsh-async-1a2b")
```

这一次调用不会被真的执行，而是立刻返回一个任务号（下面是实测输出）：

```
[dsh 后台] 已派出 ab0d10（后台执行，不占用本轮）
  cwd=…/.agents/worktrees/hermes-dsh-async-1a2b → bank=coding-agent::shop-api
  预计上限 600 秒；进度文件：~/.hermes/state/dsh-jobs/ab0d10.json
  取消：写一个同名文件 ~/.hermes/state/dsh-jobs/ab0d10.cancel
```

于是这一轮**立刻结束**，你可以继续聊别的。任务跑完后结果会以 `[dsh 后台] …` 开头的消息自动注入回来，Hermes 接着验收。

| 想干什么 | 怎么做 |
|---|---|
| 同步等结果 | task 里写 `[同步]`（唯一的 opt-out，插件会把它从正文里剥掉） |
| 看进度 | 读 `~/.hermes/state/dsh-jobs/<job>.json`；但 job 刚开始 60 秒内模型被禁止去读它——"派完就等"正是这条硬闸要挡的事 |
| 取消 | 往同目录写一个 `<job>.cancel` 文件 |
| 重启后没收到结果 | 插件启动时重扫 job 目录，把"已完成但没送到"的补投一次 |

`dsh_agent` 走 `dsh --profile headless`；`dsh_session` 的 `prompt`/`fanout`/带 task 的 `resume` 走进程内 ACP handler，同样在后台线程里跑，取消文件和超时都会立即生效（被放弃的那次调用在后台收尾，结果丢弃）。后台 headless 任务带 `session_id` 时也会追加 `--session-id <id>` 续接原 dsh 会话（0.6.1）。

**要用这条通道，配置里必须有一行**，否则不会 offload：任务降级为同步执行，并在结果前面附一行告警：

```yaml
plugins:
  entries:
    hermes-dsh-delegation:
      allow_gateway_injection: true
```

## 并发：一棵树一个任务

插件不建树、不删树、不合并——它只做**断言**。建树/合并交给 `scripts/delegate.py`（运维脚本，不注册成插件工具）：

```bash
python3 scripts/delegate.py new  --repo ~/project/shop-api --task async-refactor
# 一次建多棵（并行派活用）：重复 --task，输出 {"worktrees": [{path, branch, base_oid, slug}, ...]}
python3 scripts/delegate.py new  --repo ~/project/shop-api --task async-refactor --task ui-cleanup
# → .agents/worktrees/hermes-dsh-async-refactor-9f3c  branch hermes-dsh/async-refactor-9f3c
python3 scripts/delegate.py list --repo ~/project/shop-api
python3 scripts/delegate.py merge --repo ~/project/shop-api --name hermes-dsh-async-refactor-9f3c
python3 scripts/delegate.py drop --repo ~/project/shop-api --name hermes-dsh-async-refactor-9f3c
```

单个 `--task` 输出一个 JSON 对象（`path / branch / base_oid / repo / git_common_dir`），多个 `--task` 输出 `{"repo", "git_common_dir", "worktrees": [...]}`；中途某棵建失败会报错并列出已经建好的路径。

`new` 只生成 `hermes-dsh-<slug>-<4hex>` 命名的树；`merge` / `drop` 可操作 `<repo>/.agents/worktrees/` 下**所有**合法工作树（包含 dsh 官方实验性 worktree 插件建出的 `dsh-<8hex>` 树，如 `dsh-1a2b3c4d`），名字不能为空、不能以 `.` 开头、不能包含 `/`、`\` 或 `..`，且目标必须出现在 `git worktree list` 中并位于受管根目录下。分支名不靠命名猜测，一律取 `git worktree list` 里的实际分支（所以 dsh 树合并/删除的是同名 `dsh-xxxxxxxx` 分支，不是 `hermes-dsh/...`）；`drop --keep-branch` 可保留该分支。`list` 同时列出两类树。

`pre_tool_call` 里三条硬断言，命中就 block：

1. **必须在受管工作树里**：cwd 的 git toplevel 要在 `<repo>/.agents/worktrees/` 下，否则给出该建树命令。建树时会在 `<repo>/.agents/worktrees/.gitignore` 写 `*`，并在 `.git/info/exclude` 幂等写入 `.agents/worktrees/`（旧的单数路径行会自动迁移替换）。
2. **一树一主**：这棵树已有另一个 live owner（已知 dsh 会话或 running 的 job）时拒绝。
3. **主检出只读**：cwd 就是主检出的，只有 task 以 `[只读]` 开头才放行。

于是"两个会话改同一份文件"从并发问题变成编排问题：要并行就开两棵树，忘了开会直接被拦下，而不是悄悄互相覆盖。审计里每次调用都带 `worktree / branch / base_oid / workspace / workspace_owner / workspace_block`。

**代价说清楚**：worktree 共享 `.git` 的 `refs`/`objects`，所以树里不要跑 `git gc`/`fetch`/`branch -D`，这些留在主检出做；前端项目每棵树要各自装依赖。


## 读 dsh 会话：三个只读工具

dsh 每次运行都会把过程写进会话日志。Hermes 想知道"刚才那一轮到底跑了什么、哪一步失败了"，不用去翻原始 JSONL，本插件提供三个**只读**工具，按轮聚合后给出可读结果。它们不写项目记忆，也不改现有钩子的行为。

| 工具 | 主要参数 | 返回 |
|---|---|---|
| `dsh_sessions` | `query`、`limit` | 会话列表：短 id、标题、cwd、mtime、字节数；按 mtime 倒序 |
| `dsh_read` | `session_id`、`turns`、`tools`、`reasoning`、`injected`、`max_chars` | 按轮速读的文本：轮次、起止时间、结束原因、步数/工具数/用量、用户输入、最后一段正文、工具调用、压缩点、交付物 |
| `dsh_detail` | `session_id`、`turn`、`step`、`reasoning`、`max_result_chars`、`max_chars`、`full` | 某一轮按时间序全量展开：用户原文、每步 reasoning/正文、完整工具参数、工具结果、usage、结束原因 |

典型用法：

```python
dsh_sessions(query="shop-api")
dsh_read(session_id="9c1f4a2e", turns="1-5")
dsh_detail(session_id="9c1f4a2e", turn=12)
```

`session_id` 接受完整 `session-<uuid>`、裸 uuid、至少 8 位前缀或子串。匹配到多个时不会猜，返回最多 10 条候选（id/title/cwd/mtime）并提示补字符；完全找不到时提示先调 `dsh_sessions`。解析出的文件必须位于会话根之内，带 `..` 或绝对路径的输入会被拒绝。

### 数据从哪来

- 根目录：`$DSH_HOME` 或 `~/.dsh`，会话根是 `<root>/sessions`。
- 布局：`sessions/<projectKey>/<encodedId>/session.v<ver>.jsonl.zstd`；压缩关掉时是 `session.v<ver>.jsonl`，两种都支持。
- 首行是 header（没有 `data` 键）：`{"type":"session","version":4,"id":"session-<uuid>","createdAt":<ms>,"cwd":"/abs/path"}`。
- 之后每行是 `{"type","seq","time","data"}`，可能多一个 `surfaceOp`。
- 解压优先用 Python 的 `zstandard`（可选依赖，没装就退回 `zstd -dc`）。正在写入的会话会让 `zstd -dc` 以 1 退出，但完整行已经输出；读取端忽略退出码并丢掉最后半行。
- 每个文件只解压到拿到 header 和标题就停，不会为了列目录把 12 MB 的会话整份读完。

### 事件映射

| 日志事件 | 用来做什么 |
|---|---|
| `session` | 首行 header：会话 id、cwd、创建时间 |
| `session/title` | 标题；多次出现时取最后一次 |
| `turn/start` / `turn/end` | 轮边界；`turn/end.data.reason.kind` 为 `completed` / `interrupted` / `error` / `aborted` |
| `step/start` / `step/end` | 步数与步骤边界 |
| `user/message` 且 `source.kind == "user"` | 真实用户输入 |
| `agent/inbox/spliced` 的 `inserted[]` 且 `source.kind == "user"` | 轮中插话；按消息 id 与 `user/message` 去重 |
| `assistant/message` | 正文、reasoning、usage；`data.stream` 是流式增量，直接忽略 |
| `tool/call` | 工具名、参数（JSON 字符串）、callId |
| `tool/result` | 结果正文、`isError`、文本里的 `exit code`/`exit status`/`EXIT=N` |
| `request/context` | 真实 provider/model/contextWindow；取最后一次 |
| `compaction/summary` | 上下文压缩点 |
| `deliverables/presented` | 交付物文件清单 |

默认过滤的注入噪声：`user/message` 中 `source.kind` 为 `agent-instructions`、`runtime-context`、`skill-catalog`、`time-context` 的消息，以及 `developer/message`、`request/header`、`session/title-llm-request`、`job/registered`、`job/settled`、`plugin:*`、assistant 的 `stream`。需要看这些内容时给 `dsh_read` 传 `injected=true`。

### 预算和截断

实测最大的会话解压后约 12.4 MB、7483 行、82 轮；单轮中位数约 40 KB，最大约 1 MB。因此两个读取工具都有字符预算：

- `dsh_read` 默认 `max_chars=20000`，到预算就停在某一轮，末尾给出 `[已输出到 T<n>，还剩 k 轮：用 turns="x-y" 继续]`。
- `dsh_detail` 默认 `max_chars=40000`，每条工具结果默认截到 `max_result_chars=2000`；`full=true` 同时关掉整段和单条结果的截断。
- `dsh_sessions` 每个文件只读到 header 和标题，列表本身也有 `limit`。

## 需要什么

| 需要 | 说明 |
|---|---|
| Hermes | 0.22 或更新。插件用的是它的三个钩子（钩子=在工具调用前后插一段代码的挂点） |
| dsh 插件 | 给 Hermes 提供 `dsh_agent` / `dsh_session` 两个工具，作者 haroon0x，2.x |
| dsh | 真正干活的命令行程序（node 环境的） |
| Hindsight | **可选但有它才有意义**。没有它，就没有"项目柜子"这回事，插件会安静地什么都不做 |

## 安装

```bash
hermes plugins install jssda/hermes-dsh-delegation --enable
```

装完确认一下：

```bash
hermes plugins doctor hermes-dsh-delegation
```

看到 `3 tool(s), 3 hook(s)` 就对了——三个只读会话工具，加三个钩子。

以后升级：

```bash
hermes plugins update hermes-dsh-delegation
```

> 改代码后行为没变化？常驻的 Hermes 网关不会自动重载，需要 `hermes plugins disable <名字>` 再 `enable` 一次。系统提示词那段要开新会话才生效。

## 换一台电脑怎么复刻

目标：在新电脑上，你也能"让 Hermes 派活给 dsh，记忆按项目分开存"。

顺序不要乱：**先有档案室，再让工人会记，最后才是派活的检查。**

### 第 1 步：准备 Hindsight（档案室）

它是个 HTTP 服务，默认在 `127.0.0.1:8888`。两种做法：

- **本机跑一份**（自己部署 Hindsight 服务），或者
- **转发一个现成的**：如果另一台机器上已经有 Hindsight，用 SSH 隧道把它的 8888 转过来：

  ```ini
  # ~/.config/systemd/user/hindsight-tunnel.service
  [Unit]
  Description=SSH tunnel to hindsight
  After=network-online.target

  [Service]
  Type=simple
  ExecStart=/usr/bin/ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes \
    -L 127.0.0.1:8888:127.0.0.1:8888 <你的 ssh 别名>
  Restart=always
  RestartSec=5

  [Install]
  WantedBy=default.target
  ```

  ```bash
  systemctl --user daemon-reload
  systemctl --user enable --now hindsight-tunnel.service
  ```

**怎么算成功：**

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8888/health
```

返回 `200` 就对了。顺便记下访问它用的 token，后面两处配置都要用，但**不要提交进任何仓库**。

### 第 2 步：让 dsh 会记事

Hindsight 官方有一个"编码 agent 记忆"插件，自带安装器：

```bash
npm i -g @vectorize-io/hindsight-coding-agents

hindsight-coding-agents install dsh \
  --server self-hosted \
  --api-url http://127.0.0.1:8888 \
  --api-token <上一步的 token>
```

它会往 `~/.dsh/cordis.patch.yml` 里加一段挂载配置（带 `HINDSIGHT_CODING_AGENTS_DSH_START/END` 标记，别手动删标记）。它管的是"dsh 在哪些目录记、目录怎么对应到柜子"，配置在 `~/.hindsight/coding-agent.json`。

最小可用配置长这样（把路径换成你自己的项目目录）：

```json
{
  "serverMode": "self-hosted",
  "apiUrl": "http://127.0.0.1:8888",
  "apiToken": "<token>",
  "optInOnly": true,
  "optInPaths": ["~/project"],
  "mapPathToBank": { "~": "hermes", "~/project": "" }
}
```

意思：只有 `~/project` 下面的目录会记项目记忆；`~/project` 里的每个仓库按模板 `coding-agent::仓库名` 各得一个柜子；其他位置记进公用柜子 `hermes`。

**怎么算成功：**

```bash
node ~/.hindsight/coding-agents/dist/status.js --repo .
```

看输出里的 `bank` 是不是 `coding-agent::你的仓库名`。

### 第 3 步：让 Hermes 会记事

Hermes 自己也要能读写记忆（否则回执里"值得记的结论"没人接）。

- `~/.hermes/config.yaml` 里 `memory.provider` 要是 `hindsight`
- 然后写 `~/.hermes/hindsight/config.json`：

```json
{
  "mode": "local_external",
  "api_url": "http://127.0.0.1:8888",
  "api_key": "<同一个 token>",
  "bank_id": "hermes",
  "auto_recall": true,
  "auto_retain": true
}
```

注意：**这两个配置文件不是同一个文件**。Hermes 读 `~/.hermes/hindsight/config.json`（它自己用哪个柜子），dsh 读 `~/.hindsight/coding-agent.json`（哪些目录算项目、怎么分柜子）。两边的地址和 token 必须指向同一个 Hindsight。

### 第 4 步：装那对 dsh 工具

```bash
hermes plugins install haroon0x/hermes-dsh --enable
hermes plugins doctor dsh      # 期望：2 tool(s), 1 hook(s)
```

### 第 5 步：装本插件

```bash
hermes plugins install jssda/hermes-dsh-delegation --enable
hermes plugins doctor hermes-dsh-delegation    # 期望：3 tool(s), 3 hook(s)
```

### 最后：验一遍闭环

在任意一个 git 仓库里，故意不写说明派一个只读任务：

- 应该被拦，提示里带 `目标：cwd=… → bank=coding-agent::仓库名`
- 补上 `【派活说明】` 和 `【验收】` 再派
- 返回里应该出现 `[contract] 回执完整`

## 少了某一样会怎样

**设计原则：缺东西不会把系统弄坏，插件会安静地退回"什么都不管"。**

| 缺了 | 会怎样 | 怎么补 |
|---|---|---|
| Hindsight 服务 | dsh 记不了记忆；插件算不出柜子，一律放行 | 第 1 步 |
| dsh 侧的配置 `~/.hindsight/coding-agent.json` | dsh 不记项目记忆；插件不管事 | 第 2 步 |
| dsh 侧挂载（`cordis.patch.yml` 里没有那段） | dsh 完全没有记忆 | 第 2 步 |
| Hermes 侧 `~/.hermes/hindsight/config.json` | dsh 照记项目记忆，但 Hermes 自己不会记，"通用结论"没人接 | 第 3 步 |
| Hermes 的 dsh 插件 | 根本没有 `dsh_agent`/`dsh_session`，插件无钩子可挂 | 第 4 步 |
| 本插件 | dsh 照常干活，只是没有交接单、没有拦截、没有记录 | 第 5 步 |
| token 或端口改了 | 两边都会 401 或连不上 | 两个配置文件一起改 |

补上之后**不用改本插件的任何配置**：它每次调用都现场去读 `~/.hindsight/coding-agent.json`，读到项目柜子就自动开始管事。

## 常见问题

**为什么我在项目里干活，它却不拦？**
三种可能：没有 `~/.hindsight/coding-agent.json`；`optInPaths` 没覆盖这个目录；或者这个目录在配置里被映射到了公用柜子 `hermes`。看拦截提示里有没有 `目标：… bank=…` 就能判断插件到底算出了什么。

**它老让我补交回执，可我已经交了？**
最常见是格式问题：字段名不在行首、用了半角冒号、把 6 行包进了代码块、或者写成了 `**改动**：` / `- 改动：`。插件能容忍加粗和列表符号，但"字段名在行首 + 中文全角冒号"是硬要求。

**升级了/改了代码，行为为什么没变？**
Hermes 网关是常驻进程，装完或改完要 `hermes plugins disable <名字>` 再 `enable`（或者重启网关）。系统提示词里的那段话只有新会话才会用上。

**它会不会把代码写到不该写的地方？**
不会，但它也**不是沙箱**。实测过：在 dsh 的默认权限档（只允许写工作区）下，它的 `write` 工具仍然能直接写工作区外的路径（比如 `/tmp`）；真正的文件边界要靠 dsh 那边的权限策略，不归这个插件管。

**两个任务同时派给 dsh 会怎样？**
- **不同工作树**：互不冲突，真的并行跑。插件每次派活各起一个线程 + 独立 `dsh --profile headless` 子进程，cwd 各指一棵树；实测同一条回复里同时发出的两个任务重叠跑满全程、各自送回结果。系统提示词和派活回执里都会提醒模型这一点，并且可以先 `delegate.py new --task a --task b` 一次建好所有树，再一条回复里发多个 `dsh_agent`。
- **同一棵树（同一目录）**：会被「一树一主」拦下；如果绕过插件直接在同一个目录并发跑 headless，dsh 有时会返回「成功但没有正文」——插件会把这种情况单独标出来，不会误判成「没交回执」。所以结论是：**同一棵树别并发，要并行就多开树**。

**一次任务跑了十分钟被掐了？**
不是 Hermes 的限制，是 dsh 插件自己的默认值：`dsh_agent` 和 `dsh_session` 的 `timeout_s` 默认 600 秒，可以显式传更大的值，上限 1800 秒。所以长任务有两种做法：派活时把 `timeout_s` 调大（最多半小时），或者拆成几轮，每轮做完交一次回执、下一轮用 `session_id` 续上。

## 想更深入看这里

### 柜子到底是怎么算出来的

和 Hindsight 自己的规则完全一致，按顺序判断：

1. 读不到 `~/.hindsight/coding-agent.json` → 不管（没有项目记忆这回事）
2. 配了 `optInOnly`，而这个目录既不在 `optInPaths` 里、也没有被 `mapPathToBank` 命中 → 不管
3. 这个目录在 `paths` 里被 `disabled: true` → 不管
4. `mapPathToBank` 里最长的那条前缀命中，且值非空 → 用这个柜子
5. 否则按模板生成，默认 `coding-agent::{gitProject}`。`{gitProject}` 取 git 仓库根目录名；worktree 也算主仓库；不是 git 仓库就看目录最后一段
6. 算出来的柜子如果正好是公用柜子（默认 `hermes`）→ 不管

几个容易踩的细节，都是实测踩出来的：相对路径会按当前目录补全、软链接会按真实路径再判一次、worktree 和主仓库用同一个柜子。

### 拦截提示和交接单模板（逐字）

拦截时：

```
[dsh-delegation] 这次调用会写进项目记忆，但缺少契约要求：
  - 没有【派活说明】
  - 没有【验收】
  目标：cwd=/…/project/my-app → bank=coding-agent::my-app (project, template coding-agent::{gitProject})
```

放行时追加到任务末尾的（6 行 + 4 条格式要求）：

```
────────── 输出要求（属于任务的一部分，必须遵守） ──────────
你的最后一次回答必须以这 6 行结尾，一行一个字段：

【收工回执】
改动：<一句话说明改了什么；没改代码写 无>
项目记忆：<已用你的 hindsight 工具存进本项目记忆的要点；没存写 无>
通用结论：<换一个项目仍然成立的发现；每条都要注明它属于哪个执行环境：dsh 运行时 / Hermes shell / 系统；只有项目内事实就写 无>
未确认：<没验证的点或风险；没有写 无>
【/收工回执】

格式要求（违反任一条都算未交回执，会被要求补交）：
1. 上面 6 行是纯文本行：不要加粗，不要用 - 或 1. 之类的列表符号，不要包进 ``` 代码块。
2. 字段名必须在行首，紧跟中文全角冒号「：」，字段名后面不要再加任何字。
3. 一个字段一行，字段内容不换行、不拆成小标题。
4. 交付前自查：这 6 行是否逐行都在、字段名是否都在行首、冒号是否是全角。
──────────────────────────────────────────────
```

为什么写这么死：早期版本只给了一个占位模板，实测模型经常漏交，或者写成加粗/列表形式，导致三四轮补交。**一个要三轮才能满足的要求，本身就是坏要求。**

### "通用结论"为什么要过滤

因为模型不知道你的公用柜子里已经有什么，它会顺手把项目内的事实也写进去（"这个仓库用 unittest"、"README 是中文的"）。

所以这一项定了硬口径：**把仓库名、路径、文件名去掉之后还成立**，并且要注明是哪个环境下的现象（dsh 运行时 / Hermes shell / 系统）；同一个事实在不同环境可能相反——比如 dsh 里的 `python3` 和系统里的 `python3` 常常不是同一个版本。

插件会机械检查：提到仓库名、路径、`README`、`本次/本仓库` 的，判为项目级，降级并点出来；以环境名开头或结尾的条目豁免（那种路径是论据，不是泄漏）。

### 审计与统计

每次 dsh 调用在 `~/.hermes/state/dsh-calls/` 留一个 JSON：

```
tool action status ok cwd cwd_explicit session_known guarded bank bank_reason
bank_disabled tasks has_brief receipt_present receipt_complete receipt_missing_fields
generalizable_kept generalizable_demoted generalizable_items
generalizable_env_unlabeled fanout[] session_id text_chars
```

```bash
python3 scripts/report.py            # 汇总：按工具/柜子统计、守门比例、回执成功率
python3 scripts/report.py --json     # 机器可读
```

### 配置与环境变量

`~/.hindsight/coding-agent.json` 的字段：

| 字段 | 意思 |
|---|---|
| `optInOnly` | 只有列出的目录才记记忆 |
| `optInPaths` | 允许记项目记忆的目录前缀 |
| `mapPathToBank` | 目录 → 柜子，最长前缀生效；空串表示"用模板"；指向 `hermes` 表示公用柜子 |
| `paths.<目录>.disabled` | 单独把某个目录的记忆关掉 |
| `bankId` / `bankIdTemplate` | 固定的柜子名，或模板（默认 `coding-agent::{gitProject}`） |

环境变量：

| 变量 | 默认 | 作用 |
|---|---|---|
| `HINDSIGHT_CODING_AGENT_CONFIG` | `~/.hindsight/coding-agent.json` | 换一份配置来判断 |
| `HERMES_DSH_SHARED_BANK` | `hermes` | 公用柜子的名字 |
| `HERMES_DSH_DELEGATION_STATE_DIR` | `~/.hermes/state/dsh-calls` | 审计记录放哪 |

### 开发与发布

```bash
git clone git@github.com:jssda/hermes-dsh-delegation.git ~/project/hermes-dsh-delegation
cd ~/project/hermes-dsh-delegation
python3 -m unittest discover -s tests    # 174 个测试，不需要 Hermes、dsh 或 token
```

- 本地开发：把仓库软链到 `~/.hermes/plugins/` 下，改完 `disable`/`enable` 重载。这样装 `hermes plugins update` 管不到。
- 正式发布：`git push` → `hermes plugins update hermes-dsh-delegation`。

测试覆盖在 `tests/`，实测场景和踩过的坑记在 [`docs/smoke-report.md`](docs/smoke-report.md)。

## License

MIT
