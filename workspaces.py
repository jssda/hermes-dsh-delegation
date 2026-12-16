"""工作树隔离断言.

pre_tool_call 调用 check(): 只有目标 git toplevel 位于
<repo>/.agents/worktrees/ 下才允许写入; 主检出只放行 [只读] 任务; 同一工作树
已有 live owner 时拒绝并发写入. 取不到 git 信息时一律放行, 插件不负责建树、
删树或合并.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:  # 作为插件包的一部分加载
    from . import audit, jobs, transcript
except ImportError:  # 顶层导入: 单测或临时探测
    import audit  # type: ignore[no-redef]
    import jobs  # type: ignore[no-redef]
    import transcript  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

DSH_TOOLS = ("dsh_agent", "dsh_session")
WORKTREES_DIR = Path(".agents") / "worktrees"
READ_ONLY_MARK = "[只读]"
_TASK_ACTIONS = {"start", "prompt", "fanout"}
_GIT_TIMEOUT = 5.0
_AUDIT_KEYS = ("worktree", "branch", "base_oid", "workspace", "workspace_owner", "workspace_block")


# ── 基础工具 ────────────────────────────────────────────────────────────────

def _git(cwd: str, *args: str) -> str | None:
    """运行只读 git 命令; 失败返回 None 并留日志, 绝不因此拦住调用."""
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("dsh-delegation: git %s failed in %s: %s", " ".join(args), cwd, exc)
        return None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        logger.warning("dsh-delegation: git %s failed in %s: %s", " ".join(args), cwd, detail)
        return None
    return proc.stdout.strip()


def _same(left: str, right: str) -> bool:
    try:
        return os.path.realpath(left) == os.path.realpath(right)
    except (OSError, ValueError):
        return False


def _inside(child: str, parent: str) -> bool:
    try:
        child_real = os.path.realpath(child)
        parent_real = os.path.realpath(parent)
        return os.path.commonpath([child_real, parent_real]) == parent_real
    except (OSError, ValueError):
        return False


def _plugin_module() -> Any | None:
    """拿到正在运行的插件模块, 以复用它的 _SESSIONS 台账."""
    package = __package__ or ""
    if package:
        module = sys.modules.get(package)
        if module is not None:
            return module
    return sys.modules.get("hermes_dsh_delegation")


def _sessions() -> dict[str, dict]:
    module = _plugin_module()
    if module is not None:
        loader = getattr(module, "_load_sessions", None)
        if callable(loader):
            try:
                loader()
            except Exception:  # noqa: BLE001 - 台账读不出来不影响放行
                pass
        data = getattr(module, "_SESSIONS", None)
        if isinstance(data, dict):
            return data
    # 顶层导入时插件模块可能不存在, 直接读同一份持久化台账.
    try:
        path = audit.state_dir().parent / "dsh-delegation-sessions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _tasks_of(args: dict) -> list[str]:
    out: list[str] = []
    task = args.get("task")
    if isinstance(task, str) and task.strip():
        out.append(task)
    items = args.get("tasks")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, str) and item.strip():
                out.append(item)
            elif isinstance(item, dict) and isinstance(item.get("task"), str) and item["task"].strip():
                out.append(item["task"])
    return out


def _in_scope(tool: str, args: dict) -> bool:
    if tool not in DSH_TOOLS:
        return False
    if tool == "dsh_agent":
        return True
    action = str(args.get("action") or "").strip().lower()
    if action in _TASK_ACTIONS:
        return True
    return action == "resume" and bool(_tasks_of(args))


def _effective_cwd(tool: str, args: dict, record: dict | None = None) -> str:
    """与 dsh 一致: 已知会话沿用它的 cwd, 否则用参数里的 cwd 或进程目录.

    ``record`` 由调用方 (__init__) 从自己的会话台账里取, 免得这里反查模块实例;
    本模块独立导入时 (单测、临时探针) 才回退到按名字查.
    """
    if tool == "dsh_session":
        session_id = str(args.get("session_id") or "")
        if record is None and session_id:
            record = _sessions().get(session_id)
        if isinstance(record, dict) and record.get("cwd"):
            return str(record["cwd"])
    raw = args.get("cwd")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return os.getcwd()


def _toplevel(cwd: str) -> str | None:
    out = _git(cwd, "rev-parse", "--show-toplevel")
    return os.path.realpath(out) if out else None


def _common_parent(cwd: str) -> str | None:
    out = _git(cwd, "rev-parse", "--git-common-dir")
    if not out:
        return None
    path = Path(out)
    if not path.is_absolute():
        path = Path(cwd) / path
    try:
        return str(path.resolve().parent)
    except (OSError, ValueError):
        return None


def _branch(toplevel: str) -> str | None:
    out = _git(toplevel, "rev-parse", "--abbrev-ref", "HEAD")
    return None if not out or out == "HEAD" else out


def _base_oid(toplevel: str, repo: str, branch: str | None) -> str | None:
    if branch:
        main_head = _git(repo, "rev-parse", "HEAD")
        if main_head:
            merged = _git(repo, "merge-base", branch, main_head)
            if merged:
                return merged
    return _git(toplevel, "rev-parse", "HEAD")


def _workspace_label(toplevel: str, repo: str | None) -> str:
    if not repo:
        return "external"
    if _same(toplevel, repo):
        return "main"
    if _inside(toplevel, str(Path(repo) / WORKTREES_DIR)):
        return "worktree"
    return "external"


# ── live owner 台账 ─────────────────────────────────────────────────────────

def _trim(text: Any, limit: int = 60) -> str:
    flat = " ".join(str(text or "").replace("\n", " ").split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _session_facts(session_id: str) -> tuple[str, float | None]:
    """从 dsh 会话文件补任务标题与创建时间; 读不到就返回空."""
    try:
        resolved = transcript.resolve_session(session_id)
        if not resolved.path:
            return "", None
        meta = transcript.read_meta(resolved.path)
        title = str(meta.get("title") or "")
        created_ms = int(meta.get("created_at") or 0)
        elapsed = max(0.0, time.time() - created_ms / 1000) if created_ms else None
        return title, elapsed
    except Exception:  # noqa: BLE001 - 摘要只是提示信息
        return "", None


def _job_elapsed(job: dict) -> float | None:
    started = job.get("started_at") or job.get("created_at")
    try:
        return max(0.0, time.time() - float(started))
    except (TypeError, ValueError):
        return None


def _owners(toplevel: str, self_session: str) -> list[dict]:
    """同一工作树里的另一个 live owner: 已知会话或 running 后台任务."""
    owners: list[dict] = []
    seen: set[str] = set()

    try:
        job_paths = sorted(jobs.jobs_dir().glob("*.json"))
    except OSError:
        job_paths = []
    for path in job_paths:
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict) or job.get("status") != "running":
            continue
        cwd = job.get("cwd")
        if not isinstance(cwd, str) or not _inside(cwd, toplevel):
            continue
        job_id = str(job.get("id") or path.stem)
        if job_id in seen:
            continue
        seen.add(job_id)
        owners.append({
            "kind": "后台任务",
            "id": job_id,
            "task": _trim(job.get("task")),
            "elapsed": _job_elapsed(job),
        })

    for session_id, record in _sessions().items():
        if session_id == self_session or not isinstance(record, dict):
            continue
        cwd = record.get("cwd")
        if not isinstance(cwd, str) or not _same(cwd, toplevel):
            continue
        if session_id in seen:
            continue
        seen.add(session_id)
        title, elapsed = _session_facts(session_id)
        if elapsed is None:
            elapsed = _ledger_elapsed(record)
        owners.append({
            "kind": "会话",
            "id": session_id,
            "task": _trim(record.get("task") or title),
            "elapsed": elapsed,
        })
    return owners


def _ledger_elapsed(record: dict) -> float | None:
    """台账若带 started_at 就用它; epoch 秒与“已跑秒数”都兼容."""
    value = record.get("started_at")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds > 1_000_000_000:  # epoch 秒
        return max(0.0, time.time() - seconds)
    return max(0.0, seconds)


def _owner_line(owner: dict) -> str:
    elapsed = owner.get("elapsed")
    if isinstance(elapsed, (int, float)):
        duration = f"已跑 {elapsed:.0f} 秒"
    else:
        duration = "已跑时长未知"
    return (
        f"owner={owner['id']}（{owner['kind']}） "
        f"任务={owner.get('task') or '（无任务摘要）'} {duration}"
    )


# ── block 消息 ──────────────────────────────────────────────────────────────

def _suggest_slug(repo: str) -> str:
    raw = Path(repo).name.lower()
    slug = "".join(
        ch if ch.isascii() and (ch.isalnum() or ch == "-") else "-" for ch in raw
    ).strip("-")
    if not slug or not slug[0].isalnum():
        slug = "task"
    # 建树时脚本会统一加 hermes-dsh- 前缀，仓库名里已有的前缀要去掉，否则
    # 会拼成 hermes-dsh-hermes-dsh-delegation-xxxx
    for prefix in ("hermes-dsh-", "hermes-", "dsh-"):
        if slug.startswith(prefix) and len(slug) > len(prefix) + 1:
            slug = slug[len(prefix):]
            break
    slug = slug[:32].strip("-") or "task"
    return slug if len(slug) >= 2 else f"{slug}-task"


def _new_command(repo: str) -> str:
    return f"python3 scripts/delegate.py new --repo {shlex.quote(repo)} --task {_suggest_slug(repo)}"


def _block(message: str) -> dict:
    return {"action": "block", "message": message}


def _main_block(toplevel: str, repo: str) -> dict:
    return _block(
        "[dsh-delegation] 目标是主检出，写入任务已被阻止：\n"
        f"  主检出：{toplevel}\n"
        f"  主检出只允许 task 以 {READ_ONLY_MARK} 开头；写入请先建一棵隔离工作树，再用它的路径作为 cwd：\n"
        f"  {_new_command(repo)}"
    )


def _outside_block(toplevel: str, repo: str) -> dict:
    root = Path(repo) / WORKTREES_DIR
    return _block(
        "[dsh-delegation] 目标不在隔离工作树里，已被阻止：\n"
        f"  git toplevel：{toplevel}\n"
        f"  要求：toplevel 必须位于 {root}/ 下。\n"
        "  先建一棵工作树，再用它的路径作为 cwd：\n"
        f"  {_new_command(repo)}"
    )


def _owner_block(toplevel: str, repo: str, owner: dict) -> dict:
    return _block(
        "[dsh-delegation] 这棵工作树已有另一个 live owner，已被阻止：\n"
        f"  工作树：{toplevel}\n"
        f"  {_owner_line(owner)}\n"
        "  同一工作树同时只允许一个写入者；等它结束，或者另建一棵树：\n"
        f"  {_new_command(repo)}"
    )


# ── 分析入口 ────────────────────────────────────────────────────────────────

def _empty_fields() -> dict:
    return {key: None for key in _AUDIT_KEYS}


def _analyze(tool: str, args: dict, record: dict | None = None) -> tuple[dict, dict | None]:
    fields = _empty_fields()
    if tool not in DSH_TOOLS or not isinstance(args, dict):
        return fields, None

    cwd = _effective_cwd(tool, args, record)
    toplevel = _toplevel(cwd)
    if not toplevel:
        return fields, None
    # 空仓库 (没有 HEAD) 建不了工作树; 按 git 不可用处理, 放行.
    if _git(toplevel, "rev-parse", "HEAD") is None:
        logger.warning("dsh-delegation: no HEAD at %s; workspace guard skipped", toplevel)
        return fields, None
    repo = _common_parent(cwd)
    if not repo:
        return fields, None

    branch = _branch(toplevel)
    fields.update(
        worktree=toplevel,
        branch=branch,
        base_oid=_base_oid(toplevel, repo, branch),
        workspace=_workspace_label(toplevel, repo),
    )

    if not _in_scope(tool, args):
        return fields, None

    tasks = _tasks_of(args)
    if _same(toplevel, repo):
        if tasks and all(task.lstrip().startswith(READ_ONLY_MARK) for task in tasks):
            return fields, None
        return fields, _main_block(toplevel, repo)

    if not _inside(toplevel, str(Path(repo) / WORKTREES_DIR)):
        return fields, _outside_block(toplevel, repo)

    self_session = str(args.get("session_id") or "") if tool == "dsh_session" else ""
    owners = _owners(toplevel, self_session)
    if owners:
        fields["workspace_owner"] = owners[0]["id"]
        return fields, _owner_block(toplevel, repo, owners[0])
    return fields, None


def check(tool_name: str, args: dict | None = None, record: dict | None = None) -> dict | None:
    """命中隔离断言时返回 block dict; 其余情况返回 None."""
    try:
        _fields, block = _analyze(tool_name, args if isinstance(args, dict) else {}, record)
        return block
    except Exception:  # noqa: BLE001 - 断言自身不能拦住调用
        logger.warning("dsh-delegation: workspace guard failed", exc_info=True)
        return None


def audit_fields(tool_name: str, args: dict | None = None, record: dict | None = None) -> dict:
    """供 post_tool_call 记账: 六个工作树字段, 失败时全为 None."""
    try:
        fields, block = _analyze(tool_name, args if isinstance(args, dict) else {}, record)
        fields["workspace_block"] = block is not None
        return fields
    except Exception:  # noqa: BLE001
        logger.warning("dsh-delegation: workspace audit failed", exc_info=True)
        return _empty_fields()
