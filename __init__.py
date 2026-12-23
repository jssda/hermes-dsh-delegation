"""hermes-dsh-delegation — keep project memory inside project banks when Hermes calls dsh.

Hermes' dsh plugin exposes `dsh_agent` (one-shot headless) and `dsh_session` (ACP).
Both let the caller choose a cwd, and the Hindsight coding-agent plugin decides
which bank receives the run *from that cwd*. Nothing in the tool schema protects
that boundary, so a task can silently land in a project bank without the context
it needs — or in the shared bank when the work belonged to a project.

It also registers three read-only tools for inspecting dsh session transcripts:
`dsh_sessions`, `dsh_read` and `dsh_detail`. They never write memory. The hooks
still apply only to the two dsh calls and, only when the run would write into a
project bank, require:

    * an explicit absolute cwd (the bank follows it),
    * 【派活说明】 — the context Hermes decided the agent needs,
    * 【验收】      — the command(s) that decide the work is done,

then appends a 【收工回执】 template and, when the answer comes back without a
receipt, tells the model how to ask for it in the same session. It never reads or
writes Hindsight itself: memory stays Hermes' business (shared bank) and dsh's
business (project bank).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

try:  # loaded as a package by Hermes (submodule_search_locations=[plugin_dir])
    from . import audit, bank, config, contract, jobs, transcript, workspaces
    from .bank import Resolution
except ImportError:  # imported as a top-level module: tests, ad-hoc probes
    import audit  # type: ignore[no-redef]
    import bank  # type: ignore[no-redef]
    import config  # type: ignore[no-redef]
    import contract  # type: ignore[no-redef]
    import jobs  # type: ignore[no-redef]
    import transcript  # type: ignore[no-redef]
    import workspaces  # type: ignore[no-redef]
    from bank import Resolution  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

DSH_TOOLS = ("dsh_agent", "dsh_session")
SESSION_TASK_ACTIONS = {"prompt", "fanout", "resume"}
POLL_TOOLS = {"read_file", "search_files"}
POLL_LIMIT_S = 60.0
DEGRADED_NOTICE = (
    "[dsh-delegation] 允许注入未开启（plugins.entries.hermes-dsh-delegation.allow_gateway_injection），"
    "后台结果无法送回，本次已降级为同步"
)

SYSTEM_PROMPT = """## dsh 调度
- 用户更愿意把开发任务交给 dsh 执行，而不是自己动手写代码。
- 缺省异步：dsh_agent 和 dsh_session 的任务调用都不占本轮，立刻返回 job 号，完成后以「[dsh 后台]」消息注入。本轮要派的任务都派出后再结束本轮——不要 sleep、不要轮询、不要读 job 文件等结果；确实要同步等结果时在 task 里写 [同步]。
- 每次派活先建一棵隔离工作树，再用它当 cwd：`python3 scripts/delegate.py new --repo <repo> --task <slug>`（要并行就重复 `--task`，一次建好所有树）。主检出只读（task 以 [只读] 开头才放行），一棵树同时只能有一个活着的任务；收工后先 merge 再 drop。
- 并行是安全的：「一棵树一个任务」只是树内约束，不同工作树互不共享状态，可以同时跑、同时写记忆。多个互不依赖的任务：先一口气建好各自的树，再在同一条回复里一次发出多个 dsh_agent 调用（每个 cwd 指向不同的树）；不要排成串行队列，也不要等前一个结果回来再派下一个。同一棵树上的第二个任务仍会被拦。
- cwd 决定记忆库。任务落在项目目录（有独立 bank）时：必须显式传绝对 cwd，任务里写【派活说明】和【验收】，结束时交【收工回执】。
- 其他目录不限制；工具按能力选（要取消/审批/看历史用 dsh_session（cancel/events/list），一次过用 dsh_agent）。
- 读某个 dsh 会话（含你手动跑的）：dsh_sessions 找 id → dsh_read 速读 → dsh_detail 看某一轮。
- 收到以「[dsh 后台]」开头的消息，就是后台任务的结果，接着验收即可，不要重复派活。"""


# ── helpers ──────────────────────────────────────────────────────────────────

def _action(args: dict) -> str:
    return str(args.get("action") or "").strip().lower()


def _cwd_of(args: dict) -> tuple[str, bool]:
    """(effective cwd, was it explicit). dsh's handlers use `cwd or os.getcwd()`."""
    raw = args.get("cwd")
    if isinstance(raw, str) and raw.strip():
        return raw.strip(), True
    return os.getcwd(), False


def _tasks_of(args: dict) -> list[str]:
    """Every task string this call will send to dsh."""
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


def _is_task_call(tool: str, args: dict) -> bool:
    if tool == "dsh_agent":
        return True
    action = _action(args)
    if action in {"prompt", "fanout"}:
        return True
    # `resume` only reattaches a session; a task is optional there
    return action == "resume" and bool(_tasks_of(args))


def _sync_requested(args: dict) -> bool:
    return any(jobs.has_sync_marker(task) for task in _tasks_of(args))


def _would_offload(tool: str, args: dict) -> bool:
    return _is_task_call(tool, args) and bool(_tasks_of(args)) and not _sync_requested(args)


def _offload_reason(tool: str, args: dict) -> str:
    if not _is_task_call(tool, args) or not _tasks_of(args):
        return "not_task_call"
    if _sync_requested(args):
        return "sync_marker"
    if not config.injection_enabled():
        return "injection_disabled"
    return "default_async"


def _base_result(result: Any) -> str:
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


def _poll_path(args: dict) -> Path | None:
    """The job file a read_file/search_files call points at, if any."""
    try:
        root = jobs.jobs_dir().expanduser().resolve()
    except OSError:
        return None
    for value in args.values():
        if not isinstance(value, str) or not value.strip().endswith(".json"):
            continue
        try:
            path = Path(value).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if path.parent == root:
            return path
    return None


def _poll_gate(tool_name: str, args: dict) -> str | None:
    """Stop a turn from polling a still-fresh running job; terminal is never gated."""
    if tool_name not in POLL_TOOLS:
        return None
    path = _poll_path(args)
    if path is None:
        return None
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if job.get("status") != "running":
        return None
    try:
        started = float(job.get("started_at") or job.get("created_at") or 0)
    except (TypeError, ValueError):
        started = 0
    if started:
        elapsed = max(0.0, time.time() - started)
    else:
        try:
            elapsed = max(0.0, float(job.get("elapsed_s") or 0))
        except (TypeError, ValueError):
            elapsed = 0.0
    if elapsed >= POLL_LIMIT_S:
        return None
    job_id = str(job.get("id") or path.stem)
    message = f"[dsh 后台] {job_id} 还在跑（已 {int(elapsed)}s）。结束本轮，完成会注入。"
    try:
        audit.write({
            "tool": tool_name, "action": None, "status": "blocked", "ok": False,
            "cwd": str(path.parent), "offload_reason": None, "transport": None,
            "poll_blocked": True, "job_id": job_id, "job_status": "running",
            "elapsed_s": round(elapsed, 1),
        })
    except Exception:  # noqa: BLE001 - auditing must not break the gate
        logger.warning("dsh-delegation: poll-block audit failed", exc_info=True)
    return message


def _block(message: str) -> dict:
    return {"action": "block", "message": message}


def _fmt_missing(res: Resolution, problems: list[str]) -> str:
    lines = [
        "[dsh-delegation] 这次调用会写进项目记忆，但缺少契约要求：",
        *[f"  - {p}" for p in problems],
        f"  目标：cwd={res.cwd} → {res.describe()}",
        "",
        "请补齐后重新调用：",
        f"  1) cwd 传绝对路径（当前目录：{res.cwd}）",
        f"  2) task 里加一段 {contract.BRIEF_MARK}<本次任务需要知道的项目背景，来自通用记忆>",
        f"  3) task 里加一段 {contract.ACCEPT_MARK}<验收命令，例如 pytest、npm test>",
        "其他目录（不写项目记忆）不受此限制。",
    ]
    if any(contract.RECEIPT_OPEN in p for p in problems):
        lines[lines.index("其他目录（不写项目记忆）不受此限制。"):] = [
            f"  4) 删掉 task 里自己写的 {contract.RECEIPT_OPEN} 段，"
            "把其中额外要的信息挪进正文或【验收】（例如「回执里要写迁移版本」→ 变成【验收】的一条）",
            "     回执的 6 行格式由插件统一追加，任务里不要自己定义，否则「通用结论」字段永远收不到。",
            "其他目录（不写项目记忆）不受此限制。",
        ]
    return "\n".join(lines)


# ── session bookkeeping ─────────────────────────────────────────────────────
# A dsh session's bank is fixed by the cwd it was started with; later prompts
# carry only the session id. Remember start -> (cwd, bank) so continuation
# calls are audited (and guarded) against the session's bank, not the Hermes
# process directory.

_SESSIONS: dict[str, dict] = {}
_SESSIONS_LOADED = False


def _sessions_path():
    return audit.state_dir().parent / "dsh-delegation-sessions.json"


def _load_sessions() -> None:
    global _SESSIONS_LOADED
    if _SESSIONS_LOADED:
        return
    _SESSIONS_LOADED = True
    try:
        _SESSIONS.update(json.loads(_sessions_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass


def _remember_session(session_id: str, cwd: str, bank_name: str | None, guarded: bool) -> None:
    _load_sessions()
    _SESSIONS[session_id] = {"cwd": cwd, "bank": bank_name, "guarded": guarded}
    try:
        path = _sessions_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_SESSIONS, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _session_record(session_id: str | None) -> dict | None:
    if not session_id:
        return None
    _load_sessions()
    return _SESSIONS.get(session_id)


def _resolve_target(tool: str, args: dict) -> tuple[str, bool, bool]:
    """(cwd, explicit, known_session) for a call.

    Continues an existing session when the args name one we remember; otherwise
    falls back to `cwd` or the Hermes process directory, exactly like dsh does.
    """
    record = _session_record(args.get("session_id")) if tool == "dsh_session" else None
    if record and record.get("cwd"):
        return str(record["cwd"]), True, True
    effective_cwd, explicit = _cwd_of(args)
    return effective_cwd, explicit, False


# ── hooks ────────────────────────────────────────────────────────────────────

def _session_key() -> str:
    """The Hermes session this hook runs for, used later to deliver the answer."""
    try:
        from gateway.session_context import bound_session_key

        return str(bound_session_key() or "")
    except Exception:  # noqa: BLE001 - no host context (tests, ad-hoc probes)
        return ""


def _timeout_of(args: dict) -> float:
    try:
        value = float(args.get("timeout_s") or jobs.DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        return float(jobs.DEFAULT_TIMEOUT_S)
    return max(60.0, min(1800.0, value))


def _offload(tool: str, args: dict, cwd: str, res: Resolution) -> str:
    tasks = _tasks_of(args)
    job = jobs.submit(
        task="\n\n".join(tasks),
        args=args,
        tool=tool,
        transport="acp" if tool == "dsh_session" else "headless",
        cwd=cwd,
        bank_name=str(res.bank or ""),
        session_key=_session_key(),
        timeout_s=_timeout_of(args),
        has_brief=all(not contract.missing_prompt_sections(t) for t in tasks) if tasks else None,
        offload_reason="default_async",
    )
    logger.info(
        "dsh-delegation: offloaded %s (%s, bank=%s cwd=%s)",
        job["id"], job["transport"], job["bank"], cwd,
    )
    return jobs.notice(job)


def pre_tool_call(tool_name: str, args: dict | None = None, **_: Any) -> dict | None:
    """Block or rewrite a dsh call, and stop the turn from polling a fresh job.

    Every task call is offloaded by default; ``[同步]`` opts one call back into the
    turn. Offloading is only safe when the host may inject the answer back, so the
    disabled switch degrades the same calls to the old synchronous path.
    """
    if isinstance(args, dict):
        poll = _poll_gate(tool_name, args)
        if poll:
            return _block(poll)
    if tool_name not in DSH_TOOLS or not isinstance(args, dict):
        return None
    if tool_name == "dsh_session" and _action(args) not in (SESSION_TASK_ACTIONS | {"start"}):
        return None  # cancel/list/events/config/cwd/shutdown touch no memory
    if tool_name == "dsh_session" and _action(args) == "resume" and not _tasks_of(args):
        return None  # reattaching a session creates nothing

    would_offload = _would_offload(tool_name, args)
    offload = would_offload and config.injection_enabled()
    degraded = would_offload and not offload
    effective_cwd, explicit, _known = _resolve_target(tool_name, args)
    needed, res = bank.guard_needed(effective_cwd)

    # Strip opt-in/opt-out markers before anything else is derived from the task.
    changed = False
    new_args = dict(args)
    if isinstance(new_args.get("task"), str):
        text = jobs.strip_marks(new_args["task"])
        if text != new_args["task"]:
            new_args["task"], changed = text, True
    items = new_args.get("tasks")
    if isinstance(items, list):
        rewritten = []
        for item in items:
            if isinstance(item, str):
                text = jobs.strip_marks(item)
                rewritten.append(text)
                changed = changed or text != item
            elif isinstance(item, dict) and isinstance(item.get("task"), str):
                text = jobs.strip_marks(item["task"])
                rewritten.append({**item, "task": text})
                changed = changed or text != item["task"]
            else:
                rewritten.append(item)
        if changed:
            new_args["tasks"] = rewritten

    if not needed and not offload:
        return {"action": "modify", "args": new_args} if changed else None

    problems: list[str] = []
    if needed:
        if not explicit:
            problems.append(f"没有显式传 cwd（会落到 {effective_cwd}）")
        elif not os.path.isabs(effective_cwd):
            problems.append(f"cwd 必须是绝对路径：{effective_cwd}")
        elif not os.path.isdir(effective_cwd):
            problems.append(f"cwd 目录不存在：{effective_cwd}")
    elif offload and not os.path.isdir(effective_cwd):
        problems.append(f"后台任务的 cwd 必须是已存在的绝对目录：{effective_cwd}")

    tasks = _tasks_of(args) if _is_task_call(tool_name, args) else []
    if needed and tasks and args.get("session_id") and all(contract.is_receipt_only(t) for t in tasks):
        # continuing an existing session only to collect the receipt: no new work,
        # no new bank binding, so the brief/acceptance gate must not fire here.
        return {"action": "modify", "args": new_args} if changed else None
    if needed and _is_task_call(tool_name, args):
        if not tasks:
            problems.append("没有 task")
        else:
            for task in tasks:
                missing = contract.missing_prompt_sections(task)
                if missing:
                    problems.append("task 缺少 " + "、".join(missing))
                elif contract.has_receipt_spec(task) and not contract.has_canonical_template(task):
                    # A hand-written 【收工回执】 section silently replaces the
                    # template: no 通用结论 field, so nothing can flow back to the
                    # shared bank and the run reads as a missing receipt.
                    problems.append(
                        "task 自己定义了【收工回执】格式（插件不会覆盖它）；"
                        "自定义格式里没有「通用结论」，这次跑完也收不回通用记忆"
                    )

    if problems:
        message = _fmt_missing(res, problems)
        if degraded:
            message = DEGRADED_NOTICE + "\n" + message
        return _block(message)

    decision = workspaces.check(tool_name, args, _session_record(args.get("session_id")))
    if decision:
        return decision

    # Everything present: make sure the receipt request rides along exactly once.
    if isinstance(new_args.get("task"), str):
        text, did = contract.append_receipt_request(new_args["task"])
        if did:
            new_args["task"], changed = text, True
    items = new_args.get("tasks")
    if isinstance(items, list):
        rewritten = []
        for item in items:
            if isinstance(item, str):
                text, did = contract.append_receipt_request(item)
                rewritten.append(text)
                changed = changed or did
            elif isinstance(item, dict) and isinstance(item.get("task"), str):
                text, did = contract.append_receipt_request(item["task"])
                rewritten.append({**item, "task": text})
                changed = changed or did
            else:
                rewritten.append(item)
        if changed:
            new_args["tasks"] = rewritten
    if offload:
        return _block(_offload(tool_name, new_args, effective_cwd, res))
    if changed:
        logger.info("dsh-delegation: appended receipt request (bank=%s cwd=%s)", res.bank, res.cwd)
        return {"action": "modify", "args": new_args}
    return None


def _result_text(result: Any) -> tuple[dict, str, str | None]:
    """(payload, final text, session id) from a dsh tool result."""
    payload: dict = {}
    if isinstance(result, dict):
        payload = result
    elif isinstance(result, str):
        try:
            parsed = json.loads(result)
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            return {}, result, None
    text = str(payload.get("text") or "")
    session_id = payload.get("session_id")
    return payload, text, str(session_id) if session_id else None


def _append_note(result: Any, note: str) -> str:
    base = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    return base + note


def _fanout_items(payload: dict) -> list[dict]:
    """Per-task results of a fanout call: each carries its own text and session."""
    results = payload.get("results")
    if isinstance(results, list):
        return [item for item in results if isinstance(item, dict)]
    return []


def _fanout_note(items: list[dict]) -> str:
    lines = [f"\n\n[contract] fanout 共 {len(items)} 个任务，逐个判定回执："]
    for index, item in enumerate(items, 1):
        session = item.get("session_id")
        if item.get("timed_out") or item.get("ok") is False:
            lines.append(f"- 任务{index}: 运行失败（{item.get('error') or '无正文'}），不要求回执")
            continue
        body = str(item.get("text") or "")
        if not body.strip():
            lines.append(f"- 任务{index}: 返回空结果，不要求回执")
            continue
        receipt = contract.parse_receipt(body)
        if receipt.complete:
            lines.append(f"- 任务{index}: 回执完整")
        elif receipt.present:
            lines.append(
                f"- 任务{index}: 回执缺字段 {'、'.join(receipt.missing_fields)}"
                f"（补交用 session_id={session}）"
            )
        else:
            lines.append(f"- 任务{index}: 没有【收工回执】（补交用 session_id={session}）")
    return "\n".join(lines)


def transform_tool_result(tool_name: str, args: dict | None = None, result: Any = None, **_: Any) -> str | None:
    """Append the contract verdict to the tool result the model reads."""
    if tool_name not in DSH_TOOLS or not isinstance(args, dict):
        return None
    if not _is_task_call(tool_name, args):
        return None  # start/list/events/... carry no answer and owe no receipt
    degraded = _would_offload(tool_name, args) and not config.injection_enabled()
    prefix = DEGRADED_NOTICE + "\n" if degraded else ""
    payload, text, session_id = _result_text(result)
    if jobs.looks_like_job_notice(text):
        return None  # offloaded: the real answer arrives later as an injected message
    if payload.get("timed_out") or payload.get("ok") is False:
        return prefix + _base_result(result) if degraded else None
    needed, _res = bank.guard_needed(_resolve_target(tool_name, args)[0])
    items = _fanout_items(payload)
    if items:
        if needed:
            return prefix + _append_note(result, _fanout_note(items))
        return prefix + _base_result(result) if degraded else None
    ok = bool(payload.get("ok", True))
    turns = payload.get("turns")
    empty_run = ok and not str(text or "").strip() and not turns
    if not needed and not empty_run:
        return prefix + _base_result(result) if degraded else None

    receipt = contract.parse_receipt(text)
    if empty_run:
        note = (
            "\n\n[contract] dsh 这次返回空结果（ok=true 但没有正文）。"
            "常见原因：同一棵树（同一目录）里并发跑 headless、或会话被锁；"
            "不同工作树之间并发不受影响。请先确认任务是否真的执行，"
            "不要把它当成「回执缺失」。"
        )
    else:
        note = contract.guidance_block(receipt, session_id)
        reusable, demoted = contract.generalizable_split(receipt, _resolve_target(tool_name, args)[0])
        if demoted:
            note += (
                "\n[contract] 以下条目写进了「通用结论」但其实是本项目事实，不计入通用记忆"
                "（要么改写成本项目之外仍然成立的环境/工具/流程事实，要么删掉）：\n"
                + "\n".join(f"  - {item[:120]}" for item in demoted)
            )
        if reusable and (len(reusable) > 1 or demoted):
            # one kept item and nothing demoted: guidance_block already printed it
            note += "\n[contract] 可回流到通用记忆的候选：" + "；".join(item[:120] for item in reusable)
            unlabeled = contract.missing_env_annotation(reusable)
            if unlabeled:
                note += (
                    "\n[contract] 其中这些没有注明执行环境（dsh 运行时 / Hermes shell / 系统），"
                    "写进通用记忆时必须补上，否则会在别的上下文里被误用：" + "；".join(i[:80] for i in unlabeled)
                )

    return prefix + _base_result(result) + note


def _strip_contract_note(result: Any) -> Any:
    """post_tool_call sees the text after transform_tool_result prepended/appended notes."""
    if isinstance(result, str):
        text = result
        if text.startswith(DEGRADED_NOTICE):
            text = text[len(DEGRADED_NOTICE):].lstrip("\n")
        return text.split("\n[contract]")[0]
    return result


def post_tool_call(tool_name: str, args: dict | None = None, result: Any = None, status: str = "", **_: Any) -> None:
    """One JSON record per call: enough to audit bank routing and receipt coverage."""
    if tool_name not in DSH_TOOLS or not isinstance(args, dict):
        return
    if _would_offload(tool_name, args) and config.injection_enabled():
        return  # offloaded: jobs.py writes the record when the run ends
    effective_cwd, explicit, known_session = _resolve_target(tool_name, args)
    needed, res = bank.guard_needed(effective_cwd)
    payload, text, session_id = _result_text(_strip_contract_note(result))
    if tool_name == "dsh_session" and _action(args) == "start" and session_id and payload.get("cwd"):
        _remember_session(session_id, str(payload["cwd"]), res.bank, needed)
    items = _fanout_items(payload)
    if items:
        texts = [str(item.get("text") or "") for item in items]
        receipts = [contract.parse_receipt(body) for body in texts]
        fanout = [
            {
                "session_id": item.get("session_id"),
                "present": r.present,
                "complete": r.complete,
                "missing": r.missing_fields,
            }
            for item, r in zip(items, receipts)
        ]
        receipt_present = any(r.present for r in receipts)
        receipt_complete = bool(receipts) and all(r.complete for r in receipts)
        missing_fields = next((r.missing_fields for r in receipts if r.present and not r.complete), None)
        reusable: list[str] = []
        demoted: list[str] = []
        for r in receipts:
            kept, dropped = contract.generalizable_split(r, effective_cwd)
            reusable += kept
            demoted += dropped
        text_chars = sum(len(body) for body in texts)
    else:
        receipt = contract.parse_receipt(text)
        receipt_present, receipt_complete = receipt.present, receipt.complete
        missing_fields = receipt.missing_fields if receipt.present else None
        reusable, demoted = contract.generalizable_split(receipt, effective_cwd)
        fanout = None
        text_chars = len(text)
    tasks = _tasks_of(args)
    workspace_fields = workspaces.audit_fields(tool_name, args, _session_record(args.get("session_id")))
    audit.write(
        {
            "tool": tool_name,
            "action": _action(args) or None,
            "status": status,
            "ok": payload.get("ok"),
            "cwd": effective_cwd,
            "cwd_explicit": explicit,
            "session_known": known_session,
            "guarded": needed,
            "bank": res.bank,
            "bank_reason": res.reason,
            "bank_disabled": res.disabled,
            "tasks": len(tasks),
            "has_brief": all(not contract.missing_prompt_sections(t) for t in tasks) if tasks else None,
            "receipt_present": receipt_present,
            "receipt_complete": receipt_complete,
            "receipt_missing_fields": missing_fields,
            "fanout": fanout,
            "generalizable_kept": len(reusable),
            "generalizable_demoted": len(demoted),
            "generalizable_items": reusable[:10],
            "generalizable_env_unlabeled": len(contract.missing_env_annotation(reusable)),
            "session_id": session_id,
            "text_chars": text_chars,
            **workspace_fields,
            "offload_reason": _offload_reason(tool_name, args),
            "transport": None,
            "poll_blocked": False,
        }
    )


# ── registration ─────────────────────────────────────────────────────────────

def _wire_jobs(ctx: Any) -> None:
    """Connect background jobs to the host: deliver answers, recover after restart."""

    def inject(text: str, session_key: str) -> bool:
        if not session_key:
            return False
        try:
            return bool(ctx.inject_message(text, **{"session_key": session_key}))
        except TypeError:  # host without the session_key argument
            try:
                return bool(ctx.inject_message(text))
            except Exception:  # noqa: BLE001
                return False
        except Exception:  # noqa: BLE001
            return False

    jobs.configure(inject)

    def recover() -> None:
        time.sleep(5)  # let the host bind its injector before replaying
        try:
            delivered = jobs.deliver_pending()
            if delivered:
                logger.info("dsh-delegation: re-delivered %d finished job(s) after restart", delivered)
        except Exception:  # noqa: BLE001
            logger.warning("dsh-delegation: job recovery failed", exc_info=True)

    threading.Thread(target=recover, name="dsh-jobs-recover", daemon=True).start()


def register(ctx: Any) -> None:
    for tool in transcript.TOOLS:
        ctx.register_tool(
            name=tool["name"],
            toolset="dsh",
            schema=tool["schema"],
            handler=tool["handler"],
            description=tool["description"],
        )
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("transform_tool_result", transform_tool_result)
    ctx.register_hook("post_tool_call", post_tool_call)
    try:
        ctx.register_system_prompt_section(
            id="dsh-delegation",
            content=SYSTEM_PROMPT,
            position="after_memory",
        )
    except Exception as exc:  # older Hermes without prompt sections
        logger.debug("dsh-delegation: system prompt section unavailable: %s", exc)
    try:
        _wire_jobs(ctx)
    except Exception:  # noqa: BLE001 - background jobs are optional, hooks are not
        logger.warning("dsh-delegation: background jobs unavailable", exc_info=True)
