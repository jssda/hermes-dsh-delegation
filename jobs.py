"""Background dsh runs: dispatch now, answer later.

A task call is no longer run inside the turn by default. ``dsh_agent`` spawns
``dsh --profile headless --json`` itself; ``dsh_session`` runs the ACP handler on
a worker thread. Either way the job record lives under
``<state>/dsh-jobs/<id>.json`` and the finished answer is injected back into the
same session. The model therefore reports and ends the turn instead of blocking
on a tool call, and the answer arrives as a new message.

The job file is also the progress channel: anything that can read a file (the
model, the user, a shell) sees status, elapsed time, turn count and the last tool
dsh called. Writing ``<id>.cancel`` next to it stops the run.

Nothing here talks to Hindsight: the bank is only recorded for the audit trail.
"""

from __future__ import annotations

import json
import logging
import os
import select
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable

try:  # loaded as a package by Hermes
    from . import audit, contract
except ImportError:  # imported as a top-level module: tests, ad-hoc probes
    import audit  # type: ignore[no-redef]
    import contract  # type: ignore[no-redef]

logger = logging.getLogger(__name__)

MARKER = "[后台]"
ALT_MARKER = "[bg]"
SYNC_MARKER = "[同步]"
NOTICE_PREFIX = "[dsh 后台]"
DEFAULT_TIMEOUT_S = 1500
MAX_TEXT_CHARS = 20000
FINISHED = {"done", "failed", "timeout", "cancelled"}
TRANSPORTS = {"headless", "acp"}

# Set by configure(); delivery needs the host context captured at hook time.
_deliver: Callable[[str, str], bool] | None = None


# ── paths ────────────────────────────────────────────────────────────────────

def jobs_dir() -> Path:
    override = os.environ.get("HERMES_DSH_DELEGATION_JOB_DIR")
    if override:
        return Path(override).expanduser()
    return audit.state_dir().parent / "dsh-jobs"


def _job_path(job_id: str) -> Path:
    return jobs_dir() / f"{job_id}.json"


def _cancel_path(job_id: str) -> Path:
    return jobs_dir() / f"{job_id}.cancel"


def _write(job: dict) -> None:
    path = _job_path(job["id"])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:  # a job that cannot be recorded must not break the turn
        logger.warning("dsh-delegation: cannot write job file %s: %s", path, exc)


# ── marker helpers ───────────────────────────────────────────────────────────

def has_marker(task: Any) -> bool:
    if not isinstance(task, str):
        return False
    head = task.lstrip()[:8].lower()
    return head.startswith(MARKER) or head.startswith(ALT_MARKER)


def strip_marker(task: str) -> str:
    text = task.lstrip()
    for marker in (MARKER, ALT_MARKER):
        if text.lower().startswith(marker):
            return text[len(marker):].lstrip()
    return text


def has_sync_marker(task: Any) -> bool:
    return isinstance(task, str) and SYNC_MARKER in task


def strip_sync_marker(task: str) -> str:
    if not has_sync_marker(task):
        return task
    return task.replace(SYNC_MARKER, "").strip()


def strip_marks(task: str) -> str:
    """Remove both the old opt-in marker and the new opt-out marker."""
    text = task
    for _ in range(2):
        text = strip_sync_marker(strip_marker(text))
    return text


def looks_like_job_notice(text: Any) -> bool:
    return isinstance(text, str) and text.lstrip().startswith(NOTICE_PREFIX)


# ── child process setup ──────────────────────────────────────────────────────

def find_dsh() -> str | None:
    found = shutil.which("dsh")
    if found:
        return found
    import glob

    for pattern in ("~/.nvm/versions/node/*/bin/dsh", "/usr/local/bin/dsh", "~/.local/bin/dsh"):
        hits = sorted(glob.glob(os.path.expanduser(pattern)))
        if hits:
            return hits[-1]
    return None


_ENV_PASSTHROUGH = frozenset({
    "PATH", "HOME", "SHELL", "TERM", "LANG", "LANGUAGE", "TZ",
    "TMPDIR", "TMP", "TEMP",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE",
    "DSH_HOME", "DSH_TELEMETRY_DISABLED",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
})
_ENV_PREFIXES = ("LC_", "NODE_", "XDG_")
_ENV_SECRET = ("KEY", "PASSWORD", "PASSWD", "SECRET", "TOKEN", "CREDENTIAL")
_PROVIDER_KEY_ENVS = ("DEEPSEEK_API_KEY", "OPENCODE_API_KEY", "OPENCODE_GO_API_KEY")


def child_env(binary: str | None = None) -> dict[str, str]:
    """Same allowlist the dsh plugin uses: no blanket credential inheritance."""
    env = {
        name: value
        for name, value in os.environ.items()
        if name in _ENV_PASSTHROUGH
        or (name.startswith(_ENV_PREFIXES) and not any(s in name.upper() for s in _ENV_SECRET))
    }
    if binary:
        bin_dir = os.path.dirname(os.path.abspath(binary))
        if bin_dir:
            path = env.get("PATH") or ""
            if bin_dir not in path.split(os.pathsep):
                env["PATH"] = bin_dir + (os.pathsep + path if path else "")
    for name in _PROVIDER_KEY_ENVS:
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


# ── job provenance ───────────────────────────────────────────────────────────

def _git_value(cwd: str, *args: str) -> str:
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", *args],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
    except Exception:  # noqa: BLE001 - provenance is best effort
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _provenance(cwd: str) -> dict:
    return {
        "worktree": _git_value(cwd, "rev-parse", "--show-toplevel"),
        "branch": _git_value(cwd, "rev-parse", "--abbrev-ref", "HEAD"),
        "base_oid": _git_value(cwd, "merge-base", "main", "HEAD"),
    }


# ── running one job ──────────────────────────────────────────────────────────

def _cancelled(job_id: str) -> bool:
    return _cancel_path(job_id).exists()


def _session_id_of(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    return str(args.get("session_id") or "").strip()


def _spawn(task: str, cwd: str, binary: str, session_id: str | None = None):
    cmd = [binary, "--profile", "headless", "--json"]
    sid = str(session_id or "").strip()
    if sid:
        cmd += ["--session-id", sid]
    cmd.append(task)
    return subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        env=child_env(binary),
        start_new_session=True,
    )


def _apply_event(job: dict, event: dict) -> str | None:
    """Fold one NDJSON event into the job record; return the final text if this was it."""
    kind = event.get("type")
    if kind == "status":
        phase = event.get("phase")
        if phase in {"turn_start", "turn_end"}:
            job["turns"] = max(int(job.get("turns") or 0), int(event.get("turn") or 0))
        job["last_event"] = f"{phase} turn={event.get('turn')}"
    elif kind == "tool_call":
        job["last_tool"] = str(event.get("tool") or "")
        desc = event.get("input") if isinstance(event.get("input"), dict) else {}
        job["last_event"] = f"tool_call {job['last_tool']} {str(desc.get('description') or '')[:60]}".strip()
    elif kind == "final":
        sid = event.get("sessionId")
        if sid:
            job["session_id"] = sid
        reason = event.get("reason") if isinstance(event.get("reason"), dict) else {}
        job["final_reason"] = reason.get("kind")
        return str(event.get("text") or "")
    return None


def _begin(job: dict) -> None:
    if job.get("status") != "running":
        job["status"] = "running"
        job["started_at"] = time.time()
    _write(job)


def run_job(job: dict) -> None:
    """Dispatch one job to its transport; ACP falls back to headless on failure."""
    if job.get("transport") == "acp":
        _run_acp(job)
    else:
        job["transport"] = "headless"
        _run_headless(job)


def _run_headless(job: dict) -> None:
    """Execute one job with ``dsh --profile headless``, updating its file as it goes."""
    _begin(job)
    binary = find_dsh()
    if not binary:
        job.update(status="failed", error="找不到 dsh 可执行文件", ended_at=time.time())
        _write(job)
        _finish(job, "")
        return
    log_path = jobs_dir() / f"{job['id']}.ndjson"
    deadline = job["started_at"] + float(job["timeout_s"])
    final_text = ""
    stderr_tail: list[str] = []
    try:
        resume_of = str(job.get("resume_of") or _session_id_of(job.get("args"))).strip()
        proc = _spawn(job["task"], job["cwd"], binary, resume_of)
    except Exception as exc:  # noqa: BLE001 - report anything the spawn threw
        job.update(status="failed", error=f"起进程失败：{exc}", ended_at=time.time())
        _write(job)
        _finish(job, "")
        return
    job["pid"] = proc.pid
    _write(job)
    try:
        with open(log_path, "wb") as log:
            while True:
                if _cancelled(job["id"]):
                    proc.terminate()
                    job["status"] = "cancelled"
                    break
                remaining = deadline - time.time()
                if remaining <= 0:
                    proc.kill()
                    job["status"] = "timeout"
                    break
                ready, _, _ = select.select([proc.stdout], [], [], min(1.0, max(0.05, remaining)))
                if not ready:
                    continue
                raw = proc.stdout.readline() if proc.stdout else b""
                if not raw:
                    break
                log.write(raw)
                log.flush()
                try:
                    event = json.loads(raw.decode("utf-8", "replace").strip())
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                text = _apply_event(job, event)
                if text is not None:
                    final_text = text
                job["elapsed_s"] = round(time.time() - job["started_at"], 1)
                _write(job)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if proc.stderr is not None:  # the child is gone: read() returns immediately
            try:
                stderr_tail = [proc.stderr.read().decode("utf-8", "replace")[-2000:]]
            except Exception:  # noqa: BLE001 - stderr is best effort
                stderr_tail = []
    finally:
        if job.get("status") == "running":
            job["status"] = "done" if final_text else "failed"
        if job["status"] == "failed" and not job.get("error"):
            job["error"] = (stderr_tail[0] if stderr_tail else "进程退出但没有 final 事件").strip()
        job["ended_at"] = time.time()
        job["duration_s"] = round(job["ended_at"] - job["started_at"], 1)
        job["last_event"] = job["status"]
        _write(job)
    _finish(job, final_text)


def _payload_of(result: Any) -> dict:
    """The dsh tool result is JSON text (or already a dict); hooks may append notes."""
    if isinstance(result, dict):
        return result
    if not isinstance(result, str):
        return {}
    text = result.split("\n[contract]")[0]
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _acp_text(payload: dict) -> str:
    text = str(payload.get("text") or "")
    if text.strip():
        return text
    results = payload.get("results")
    if isinstance(results, list):
        parts: list[str] = []
        for index, item in enumerate(results, 1):
            if not isinstance(item, dict):
                continue
            body = str(item.get("text") or "").strip()
            error = str(item.get("error") or "").strip()
            parts.append(f"[任务{index}]\n{body or ('错误：' + error if error else '（空结果）')}")
        return "\n\n".join(parts)
    return ""


def _fallback_headless(job: dict, reason: str) -> None:
    logger.warning(
        "dsh-delegation: job %s acp unavailable, falling back to headless: %s", job["id"], reason
    )
    job["transport"] = "headless"
    job["fallback_reason"] = reason
    _write(job)
    _run_headless(job)


def _call_acp(args: dict) -> tuple[object, Exception | None]:
    """Call the host ``dsh_session`` handler once; any failure comes back as an exception."""
    try:
        import model_tools  # type: ignore
    except Exception as exc:  # noqa: BLE001 - host package always optional here
        return None, exc
    try:
        raw = model_tools.handle_function_call(
            "dsh_session", dict(args), skip_pre_tool_call_hook=True
        )
    except Exception as exc:  # noqa: BLE001 - never let one failed call kill the job
        return None, exc
    return raw, None


def _run_acp(job: dict) -> None:
    """Run ``dsh_session`` through the in-process ACP handler on this worker thread.

    The handler blocks until the session answers, so the call runs on a nested
    thread that this one supervises: a cancel file or the job deadline ends the
    *wait* immediately (the abandoned call finishes in the background and its
    answer is dropped), which keeps the progress file and the injected notice
    honest even when dsh itself is slow.
    """
    _begin(job)
    args = job.get("args")
    if not isinstance(args, dict):
        args = {"action": "prompt", "task": str(job.get("task") or "")}

    slot: dict = {}
    caller = threading.Thread(
        target=lambda: slot.update(zip(("raw", "error"), _call_acp(args))),
        name=f"dsh-acp-{job['id']}",
        daemon=True,
    )
    caller.start()

    try:
        timeout_s = float(job.get("timeout_s") or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout_s = float(DEFAULT_TIMEOUT_S)
    deadline = job["started_at"] + timeout_s

    while caller.is_alive():
        caller.join(0.5)
        job["elapsed_s"] = round(time.time() - job["started_at"], 1)
        stopped = None
        if _cancelled(job["id"]):
            stopped = ("cancelled", "取消文件出现；被放弃的 ACP 调用仍在后台收尾，结果丢弃")
        elif time.time() >= deadline:
            stopped = ("timeout", f"超过 {int(timeout_s)}s；被放弃的 ACP 调用仍在后台收尾，结果丢弃")
        if stopped:
            job["status"], job["error"], job["ended_at"] = stopped[0], stopped[1], time.time()
            job["duration_s"] = round(job["ended_at"] - job["started_at"], 1)
            _write(job)
            _finish(job, "")
            return

    error, raw = slot.get("error"), slot.get("raw")
    if error is not None:
        if isinstance(error, ImportError):
            _fallback_headless(job, f"import model_tools 失败：{error}")
        else:
            _fallback_headless(job, f"handle_function_call 抛错：{error}")
        return

    payload = _payload_of(raw)
    text = _acp_text(payload)
    ok = payload.get("ok") is not False and not payload.get("timed_out")
    job["session_id"] = payload.get("session_id") or job.get("session_id")
    job["turns"] = payload.get("turns") or job.get("turns") or 0
    job["last_event"] = "acp"
    job["elapsed_s"] = round(time.time() - job["started_at"], 1)
    if ok and text:
        job["status"] = "done"
    else:
        job["status"] = "failed"
        detail = str(payload.get("error") or "").strip()
        if detail:
            job["error"] = detail
        elif ok is False or payload.get("timed_out"):
            job["error"] = "ACP 调用失败"
        else:
            job["error"] = "ACP 调用没有返回正文"
    job["ended_at"] = time.time()
    job["duration_s"] = round(job["ended_at"] - job["started_at"], 1)
    _write(job)
    _finish(job, text if ok else "")


def _finish(job: dict, final_text: str) -> None:
    """Record the receipt verdict, audit the run, deliver the answer."""
    text = final_text or ""
    receipt = contract.parse_receipt(text)
    kept, demoted = contract.generalizable_split(receipt, job["cwd"]) if text else ([], [])
    job["text"] = text[:MAX_TEXT_CHARS]
    job["text_chars"] = len(text)
    job["receipt"] = {
        "present": receipt.present,
        "complete": receipt.complete,
        "missing": receipt.missing_fields if receipt.present else None,
    }
    job["generalizable_kept"] = len(kept)
    job["generalizable_demoted"] = len(demoted)
    _write(job)
    try:
        audit.write({
            "tool": job.get("tool") or "dsh_agent", "action": None, "status": "async",
            "ok": job["status"] == "done", "cwd": job["cwd"],
            "cwd_explicit": True, "session_known": False,
            "guarded": True, "bank": job["bank"], "bank_reason": "async job",
            "bank_disabled": None, "tasks": 1, "has_brief": job.get("has_brief"),
            "receipt_present": receipt.present, "receipt_complete": receipt.complete,
            "receipt_missing_fields": job["receipt"]["missing"],
            "generalizable_kept": len(kept), "generalizable_demoted": len(demoted),
            "generalizable_items": kept[:10],
            "generalizable_env_unlabeled": len(contract.missing_env_annotation(kept)),
            "session_id": job.get("session_id"), "text_chars": len(text),
            "fanout": None, "job_id": job["id"], "async": True,
            "job_status": job["status"],
            "offload_reason": job.get("offload_reason"),
            "transport": job.get("transport") or "headless",
            "poll_blocked": False,
            "worktree": job.get("worktree"),
            "branch": job.get("branch"),
            "base_oid": job.get("base_oid"),
            "workspace": job.get("worktree"),
            "workspace_owner": None,
            "workspace_block": False,
        })
    except Exception:  # noqa: BLE001 - audit failures never break the run
        logger.warning("dsh-delegation: async audit failed for %s", job["id"], exc_info=True)
    _maybe_deliver(job)


def deliver_text(job: dict) -> str:
    """The message injected into the session when a job ends."""
    head = {
        "done": "完成",
        "failed": "失败",
        "timeout": f"超时（{job['timeout_s']:.0f}s 上限）",
        "cancelled": "已取消",
    }.get(job["status"], job["status"])
    lines = [
        f"{NOTICE_PREFIX} {job['id']} {head} · 用时 {job.get('duration_s', 0)}s · bank={job['bank']}",
        f"cwd={job['cwd']}",
    ]
    body = str(job.get("text") or "").strip()
    if body:
        lines += ["", body]
    elif job.get("error"):
        lines += ["", f"错误：{job['error']}"]
    receipt = job.get("receipt") or {}
    if job["status"] == "done":
        if receipt.get("complete"):
            lines += ["", "[contract] 回执完整"]
        elif receipt.get("present"):
            lines += ["", f"[contract] 回执缺字段 {'、'.join(receipt.get('missing') or [])}"]
        else:
            lines += ["", "[contract] 没有【收工回执】——可以用 session_id 再要一次"]
    if job.get("session_id"):
        lines += ["", f"session_id={job['session_id']}"]
    return "\n".join(lines)


def _maybe_deliver(job: dict) -> None:
    if job["status"] not in FINISHED:
        return
    key = str(job.get("session_key") or "")
    if not key or _deliver is None:
        job["delivered"] = False
        job["delivery_error"] = "没有会话 key（无法注入）" if not key else "插件未连接宿主"
        _write(job)
        return
    try:
        ok = bool(_deliver(deliver_text(job), key))
    except Exception as exc:  # noqa: BLE001
        ok = False
        job["delivery_error"] = str(exc)
    job["delivered"] = ok
    if ok:
        job.pop("delivery_error", None)
    else:
        job.setdefault("delivery_error", "宿主拒绝注入（检查 allow_gateway_injection）")
    _write(job)


def deliver_pending() -> int:
    """Re-deliver finished jobs whose message never reached the session (restart)."""
    count = 0
    for path in sorted(jobs_dir().glob("*.json")):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if job.get("status") not in FINISHED or job.get("delivered"):
            continue
        _maybe_deliver(job)
        count += 1
    return count


# ── public entry points ──────────────────────────────────────────────────────

def configure(deliver: Callable[[str, str], bool] | None) -> None:
    global _deliver
    _deliver = deliver


def submit(
    *,
    task: str,
    cwd: str,
    bank_name: str,
    session_key: str,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    has_brief: bool | None = None,
    runner: Callable[[dict], None] | None = None,
    start: bool = True,
    transport: str = "headless",
    tool: str = "dsh_agent",
    args: dict | None = None,
    offload_reason: str | None = None,
) -> dict:
    """Create the job record and (by default) start it on a daemon thread."""
    runner = runner or run_job
    job_id = uuid.uuid4().hex[:6]
    transport = transport if transport in TRANSPORTS else "headless"
    job_args = dict(args) if isinstance(args, dict) else {"task": task}
    resume_of = _session_id_of(job_args)
    job = {
        "id": job_id,
        "status": "queued",
        "task": task,
        "args": job_args,
        "tool": tool,
        "transport": transport,
        "offload_reason": offload_reason,
        "cwd": cwd,
        "bank": bank_name,
        "session_key": session_key,
        "session_id": resume_of or None,
        "resume_of": resume_of or None,
        "timeout_s": float(timeout_s),
        "created_at": time.time(),
        "turns": 0,
        "has_brief": has_brief,
        "delivered": False,
        **_provenance(cwd),
    }
    _write(job)
    if start:
        thread = threading.Thread(
            target=_guarded_run, args=(job, runner), name=f"dsh-job-{job_id}", daemon=True
        )
        thread.start()
    return job


def _guarded_run(job: dict, runner: Callable[[dict], None]) -> None:
    try:
        runner(job)
    except Exception as exc:  # noqa: BLE001 - a worker crash must still settle the job
        logger.warning("dsh-delegation: job %s crashed: %s", job["id"], exc, exc_info=True)
        job.update(status="failed", error=f"后台任务异常：{exc}", ended_at=time.time())
        _write(job)
        _maybe_deliver(job)


def notice(job: dict) -> str:
    """What the blocked tool call returns to the model."""
    path = _job_path(job["id"])
    return "\n".join([
        f"{NOTICE_PREFIX} 已派出 {job['id']}（后台执行，不占用本轮）",
        f"  cwd={job['cwd']} → bank={job['bank']} · transport={job.get('transport') or 'headless'}",
        f"  预计上限 {job['timeout_s']:.0f} 秒；进度文件：{path}",
        f"  取消：写一个同名文件 {path.with_suffix('.cancel')}",
        "  并行：不同工作树互不冲突，可在同一条回复里一次发出多个 dsh 调用（同一棵树仍只允许一个）；",
        "        本轮要派的都派完再结束本轮。",
        "",
        "不要 sleep、不要轮询：直接向用户说明任务已在后台，结束本轮；",
        "完成时结果会以「[dsh 后台]」开头的消息自动送达，届时再验收。",
    ])


def cancel(job_id: str) -> bool:
    path = _cancel_path(job_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("cancel\n", encoding="utf-8")
        return True
    except OSError:
        return False


def list_jobs() -> Iterable[dict]:
    for path in sorted(jobs_dir().glob("*.json")):
        try:
            yield json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
