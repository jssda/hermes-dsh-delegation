"""Read-only access to dsh session transcripts (``session.v*.jsonl[.zstd]``).

A dsh session is an append-only JSONL stream, optionally zstd-compressed. The
first line is a header; every later line carries ``type``, ``seq``, ``time`` and
``data``. The stream is written while the agent runs, so a reader can meet a
half-written final line or a zstd frame whose trailer is still missing. Both are
treated as a normal end of file: complete lines are kept, the residual is
dropped.

The functions here never write anything. They turn one session into a small
aggregate (turns, steps, tool calls, user messages) so the tool layer can render
either a budgeted overview or one fully expanded turn without loading raw chat
templates or streaming deltas.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

try:  # optional: the CLI fallback below is enough when it is absent
    import zstandard
except ImportError:  # pragma: no cover - depends on the host
    zstandard = None

logger = logging.getLogger(__name__)

SESSION_FILE_RE = re.compile(r"session\.v(\d+)\.jsonl(\.zstd)?$")
_COMPONENT_ESCAPE_RE = re.compile(r"~([0-9A-Fa-f]{4})")
_EXIT_CODE_RE = re.compile(
    r"(?:\[\s*)?(?:exit(?:ed)?(?:\s+with)?(?:\s+code|\s+status)?|EXIT)\s*[:=]?\s*(-?\d+)",
    re.IGNORECASE,
)

# User-message source kinds that are runtime scaffolding, not something the
# person typed. They are hidden unless the caller asks for injected context.
NOISE_SOURCE_KINDS = frozenset(
    {
        "agent-instructions",
        "runtime-context",
        "skill-catalog",
        "time-context",
    }
)

MAX_META_LINES = 500
MAX_META_BYTES = 512 * 1024


class TranscriptError(Exception):
    """A session file or id cannot be read."""


# ── locating sessions ───────────────────────────────────────────────────────


def dsh_home() -> Path:
    """The dsh data directory: ``$DSH_HOME`` or ``~/.dsh``."""
    raw = os.environ.get("DSH_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".dsh"


def sessions_root(home: Path | None = None) -> Path:
    """Where dsh keeps per-project session directories."""
    return (Path(home).expanduser() if home is not None else dsh_home()) / "sessions"


def decode_component(value: str) -> str:
    """Undo dsh's path/component escaping (``~XXXX`` UTF-16 code units)."""
    parts: list[str] = []
    index = 0
    while index < len(value):
        match = _COMPONENT_ESCAPE_RE.match(value, index)
        if not match:
            parts.append(value[index])
            index += 1
            continue
        code = int(match.group(1), 16)
        index = match.end()
        if 0xD800 <= code <= 0xDBFF and index < len(value):
            low = _COMPONENT_ESCAPE_RE.match(value, index)
            if low:
                low_code = int(low.group(1), 16)
                if 0xDC00 <= low_code <= 0xDFFF:
                    code = 0x10000 + ((code - 0xD800) << 10) + (low_code - 0xDC00)
                    index = low.end()
        parts.append(chr(code))
    return "".join(parts)


def _version_of(path: Path) -> int:
    match = SESSION_FILE_RE.search(path.name)
    return int(match.group(1)) if match else 0


def find_session_files(root: Path | None = None) -> list[Path]:
    """Every session transcript under the root, one file per session directory."""
    base = sessions_root().resolve() if root is None else Path(root).expanduser().resolve()
    if not base.is_dir():
        return []

    chosen: dict[Path, Path] = {}
    for dirpath, _dirnames, filenames in os.walk(base):
        for name in filenames:
            if not SESSION_FILE_RE.fullmatch(name):
                continue
            path = Path(dirpath) / name
            current = chosen.get(path.parent)
            if current is None:
                chosen[path.parent] = path
                continue
            # Prefer the newest format and the compressed variant when both exist.
            if (_version_of(path), path.name.endswith(".zstd")) > (
                _version_of(current),
                current.name.endswith(".zstd"),
            ):
                chosen[path.parent] = path
    return sorted(chosen.values())


def short_id(session_id: str) -> str:
    """The 8-character uuid prefix callers can pass back to the tools."""
    value = session_id[8:] if session_id.startswith("session-") else session_id
    return value[:8]


def _parse_line(line: bytes) -> dict[str, Any] | None:
    if not line.strip():
        return None
    try:
        value = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _iter_reader(reader: Any) -> Iterator[bytes]:
    """Yield complete lines from a binary reader, dropping a partial tail."""
    buffer = b""
    while True:
        try:
            chunk = reader.read(65536)
        except Exception:  # noqa: BLE001 - a truncated zstd frame ends the stream
            break
        if not chunk:
            break
        buffer += chunk
        while True:
            index = buffer.find(b"\n")
            if index < 0:
                break
            yield buffer[:index]
            buffer = buffer[index + 1 :]
    # No newline at EOF: keep the residual only when it is already a complete
    # JSON record, otherwise a live writer was interrupted mid-line.
    if buffer.strip():
        try:
            json.loads(buffer.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            pass
        else:
            yield buffer


def _iter_plain(path: Path) -> Iterator[bytes]:
    with path.open("rb") as handle:
        yield from _iter_reader(handle)


def _iter_zstd(path: Path) -> Iterator[bytes]:
    if zstandard is not None:
        yielded = False
        try:
            with path.open("rb") as handle:
                with zstandard.ZstdDecompressor().stream_reader(handle) as reader:
                    for line in _iter_reader(reader):
                        yielded = True
                        yield line
            return
        except Exception:  # noqa: BLE001 - a damaged frame ends the stream
            logger.debug("zstandard could not read %s completely", path, exc_info=True)
            if yielded:
                # Re-running the CLI here would emit the same lines twice.
                return

    try:
        process = subprocess.Popen(
            ["zstd", "-dc", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise TranscriptError(
            "读取压缩会话需要 zstd 命令或 zstandard 模块，两者都不可用"
        ) from exc
    assert process.stdout is not None
    try:
        yield from _iter_reader(process.stdout)
    finally:
        process.stdout.close()
        # zstd -dc exits 1 on a premature end; the complete lines were already
        # yielded above, so the status is deliberately ignored.
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def iter_lines(path: Path) -> Iterator[bytes]:
    """Decompress ``path`` line by line, tolerating a half-written tail."""
    if path.name.endswith(".zstd"):
        yield from _iter_zstd(path)
    else:
        yield from _iter_plain(path)


def read_header(path: Path) -> dict[str, Any]:
    """Read only the first line and require a dsh session header."""
    for line in iter_lines(path):
        record = _parse_line(line)
        if record is None:
            continue
        if record.get("type") == "session":
            return record
        raise TranscriptError(f"首行不是 session header：{path}")
    raise TranscriptError(f"会话文件是空的：{path}")


def read_meta(path: Path, max_lines: int = MAX_META_LINES, max_bytes: int = MAX_META_BYTES) -> dict[str, Any]:
    """Header, title and file facts, stopping as soon as both are known."""
    header: dict[str, Any] | None = None
    title = ""
    consumed = 0
    for count, line in enumerate(iter_lines(path), 1):
        consumed += len(line) + 1
        if count > max_lines or consumed > max_bytes:
            break
        record = _parse_line(line)
        if record is None:
            continue
        kind = record.get("type")
        if kind == "session":
            header = record
        elif kind == "session/title":
            title = str((record.get("data") or {}).get("title") or "").strip()
        if header is not None and title:
            break
    if header is None:
        raise TranscriptError(f"会话文件没有可解析的 header：{path}")
    stat = path.stat()
    return {
        "id": str(header.get("id") or decode_component(path.parent.name)),
        "title": title,
        "cwd": str(header.get("cwd") or ""),
        "created_at": int(header.get("createdAt") or 0),
        "mtime": stat.st_mtime,
        "bytes": stat.st_size,
        "path": path,
    }


def format_mtime(seconds: float) -> str:
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S")


# ── id resolution ───────────────────────────────────────────────────────────


@dataclass
class ResolveResult:
    path: Path | None = None
    session_id: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


def _id_keys(session_id: str, path: Path) -> list[str]:
    keys = [session_id, path.parent.name, decode_component(path.parent.name)]
    bare = session_id[8:] if session_id.startswith("session-") else session_id
    keys.append(bare)
    if path.parent.name.startswith("session-"):
        keys.append(path.parent.name[8:])
    return [key for key in dict.fromkeys(keys) if key]


def _match_rank(query: str, keys: list[str]) -> int | None:
    folded = query.casefold()
    folded_keys = [key.casefold() for key in keys]
    if any(key == folded for key in folded_keys):
        return 0
    if any(key.startswith(folded) for key in folded_keys):
        return 1
    if any(folded in key for key in folded_keys):
        return 2
    return None


def _candidate(path: Path, session_id: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    info = meta or {}
    return {
        "id": session_id,
        "title": str(info.get("title") or ""),
        "cwd": str(info.get("cwd") or ""),
        "mtime": format_mtime(float(info["mtime"])) if info.get("mtime") else "",
    }


def resolve_session(session_id: str, root: Path | None = None) -> ResolveResult:
    """Resolve an id, bare uuid, prefix or substring to exactly one file."""
    raw = str(session_id or "").strip()
    if not raw:
        return ResolveResult(error="session_id 不能为空；先调用 dsh_sessions 找 id")
    if os.path.isabs(raw) or raw.startswith(("/", "\\")):
        return ResolveResult(error="不接受绝对路径；session_id 只能是 dsh_sessions 返回的 id")
    if "/" in raw or "\\" in raw or ".." in Path(raw).parts:
        return ResolveResult(error="session_id 不能包含路径；先调用 dsh_sessions 找 id")

    base = sessions_root().resolve() if root is None else Path(root).expanduser().resolve()
    files = find_session_files(base)
    if not files:
        return ResolveResult(
            error=f"会话目录里没有可读会话：{base}；先调用 dsh_sessions 找 id"
        )

    ranked: list[tuple[int, Path, str]] = []
    for path in files:
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(base):
                continue
            header = read_header(resolved)
        except (OSError, TranscriptError):
            continue
        canonical = str(header.get("id") or decode_component(path.parent.name))
        rank = _match_rank(raw, _id_keys(canonical, path))
        if rank is not None:
            ranked.append((rank, resolved, canonical))

    if not ranked:
        return ResolveResult(
            error=f"未找到会话 {raw}；先调用 dsh_sessions 列出可用会话，再用 dsh_read 读取"
        )

    best = min(rank for rank, _path, _sid in ranked)
    winners = [(path, sid) for rank, path, sid in ranked if rank == best]
    if len(winners) == 1:
        path, canonical = winners[0]
        return ResolveResult(path=path, session_id=canonical)

    candidates: list[dict[str, Any]] = []
    for path, canonical in winners[:10]:
        try:
            meta = read_meta(path)
        except (OSError, TranscriptError):
            meta = None
        candidates.append(_candidate(path, canonical, meta))
    lines = [
        f"会话 id 不唯一：{raw} 匹配到 {len(winners)} 个，请补足更多字符：",
        *[
            f"  - {item['id']}  {item['title'] or '（无标题）'}  {item['cwd']}  {item['mtime']}"
            for item in candidates
        ],
    ]
    if len(winners) > 10:
        lines.append(f"  ...还有 {len(winners) - 10} 个")
    return ResolveResult(candidates=candidates, error="\n".join(lines))


# ── aggregation ─────────────────────────────────────────────────────────────


@dataclass
class UserMessage:
    text: str
    time: int
    seq: int
    source_kind: str
    message_id: str


@dataclass
class AssistantMessage:
    time: int
    step: int
    text: str
    reasoning: list[str]
    usage: dict[str, Any]
    provider: str
    model: str


@dataclass
class ToolCall:
    call_id: str
    name: str
    arguments: str
    time: int
    step: int
    result_text: str = ""
    result_time: int = 0
    is_error: bool = False
    has_result: bool = False


@dataclass
class Turn:
    number: int
    start_time: int = 0
    end_time: int = 0
    reason: str = ""
    steps: set[int] = field(default_factory=set)
    tool_calls: list[ToolCall] = field(default_factory=list)
    assistant: list[AssistantMessage] = field(default_factory=list)
    user_messages: list[UserMessage] = field(default_factory=list)
    compactions: list[str] = field(default_factory=list)
    deliverables: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SessionLog:
    path: Path
    id: str
    title: str
    cwd: str
    created_at: int
    provider: str
    model: str
    context_window: int | None
    turns: list[Turn]

    @property
    def total_steps(self) -> int:
        return sum(len(turn.steps) for turn in self.turns)

    @property
    def total_tool_calls(self) -> int:
        return sum(len(turn.tool_calls) for turn in self.turns)


def _ensure_turn(turns: dict[int, Turn], number: int) -> Turn:
    turn = turns.get(number)
    if turn is None:
        turn = Turn(number=number)
        turns[number] = turn
    return turn


def _text_blocks(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text") or "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()


def _user_record(
    content: Any,
    source: dict[str, Any],
    message_id: str,
    time: int,
    seq: int,
) -> UserMessage | None:
    text = _text_blocks(content)
    if not text:
        return None
    return UserMessage(
        text=text,
        time=time,
        seq=seq,
        source_kind=str(source.get("kind") or ""),
        message_id=message_id,
    )


def _attach_user(turn: Turn, message: UserMessage, seen: set[str]) -> None:
    key = message.message_id or f"{message.source_kind}\x00{message.time}\x00{message.text}"
    if key in seen:
        return
    seen.add(key)
    turn.user_messages.append(message)
    turn.items.append(
        {
            "kind": "user",
            "time": message.time,
            "seq": message.seq,
            "step": 0,
            "message": message,
        }
    )


def load_session(path: Path) -> SessionLog:
    """Parse a whole transcript into turns, tool calls and user input."""
    header = read_header(path)
    turns: dict[int, Turn] = {}
    title = ""
    provider = ""
    model = ""
    context_window: int | None = None
    current_turn: int | None = None
    pending_users: list[UserMessage] = []
    pending_compactions: list[str] = []
    seen_users: set[str] = set()

    def attach_pending(turn: Turn) -> None:
        for message in pending_users:
            _attach_user(turn, message, seen_users)
        pending_users.clear()
        for summary in pending_compactions:
            turn.compactions.append(summary)
            turn.items.append(
                {"kind": "compaction", "time": turn.start_time, "seq": 0, "text": summary}
            )
        pending_compactions.clear()

    for line in iter_lines(path):
        record = _parse_line(line)
        if record is None:
            continue
        kind = record.get("type")
        data = record.get("data") if isinstance(record.get("data"), dict) else {}
        time = int(record.get("time") or 0)
        seq = int(record.get("seq") or 0)

        if kind == "session":
            header = record
            continue
        if kind == "session/title":
            title = str(data.get("title") or "").strip() or title
            continue
        if kind == "request/context":
            provider = str(data.get("provider") or provider)
            model = str(data.get("model") or model)
            context_window = data.get("contextWindow", context_window)
            continue

        if kind == "turn/start":
            number = int(data.get("turn") or 0)
            turn = _ensure_turn(turns, number)
            turn.start_time = time
            attach_pending(turn)
            current_turn = number
            continue
        if kind == "turn/end":
            number = int(data.get("turn") or current_turn or 0)
            turn = _ensure_turn(turns, number)
            turn.end_time = time
            turn.reason = str((data.get("reason") or {}).get("kind") or "")
            if current_turn == number:
                current_turn = None
            continue

        number = data.get("turn")
        if number is None:
            number = current_turn
        if number is None:
            if kind in {"user/message", "agent/inbox/spliced"}:
                source = data.get("source") if isinstance(data.get("source"), dict) else {}
                if kind == "user/message":
                    message = _user_record(
                        data.get("content"), source, str(data.get("id") or ""), time, seq
                    )
                    if message is not None:
                        pending_users.append(message)
                else:
                    for item in data.get("inserted") or []:
                        if not isinstance(item, dict):
                            continue
                        source = item.get("source") if isinstance(item.get("source"), dict) else {}
                        if item.get("role") != "user" and source.get("kind") != "user":
                            continue
                        message = _user_record(
                            item.get("content"), source, str(item.get("id") or ""), time, seq
                        )
                        if message is not None:
                            pending_users.append(message)
            elif kind == "compaction/summary":
                summary = _text_blocks(data.get("summary"))
                if summary:
                    pending_compactions.append(summary)
            continue

        turn = _ensure_turn(turns, int(number))

        if kind == "step/start":
            step = int(data.get("step") or 0)
            turn.steps.add(step)
            turn.items.append({"kind": "step", "time": time, "seq": seq, "step": step})
        elif kind == "user/message":
            source = data.get("source") if isinstance(data.get("source"), dict) else {}
            message = _user_record(
                data.get("content"), source, str(data.get("id") or ""), time, seq
            )
            if message is not None:
                _attach_user(turn, message, seen_users)
        elif kind == "agent/inbox/spliced":
            for item in data.get("inserted") or []:
                if not isinstance(item, dict):
                    continue
                source = item.get("source") if isinstance(item.get("source"), dict) else {}
                if item.get("role") != "user" and source.get("kind") != "user":
                    continue
                message = _user_record(
                    item.get("content"), source, str(item.get("id") or ""), time, seq
                )
                if message is not None:
                    _attach_user(turn, message, seen_users)
        elif kind == "assistant/message":
            message_data = data.get("message") if isinstance(data.get("message"), dict) else {}
            source = message_data.get("source") if isinstance(message_data.get("source"), dict) else {}
            content = message_data.get("content") or []
            reasoning = [
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "reasoning"
            ]
            message = AssistantMessage(
                time=time,
                step=int(data.get("step") or 0),
                text=_text_blocks(content),
                reasoning=[text for text in reasoning if text],
                usage=dict(data.get("usage") or {}),
                provider=str(source.get("provider") or provider),
                model=str(source.get("model") or model),
            )
            turn.assistant.append(message)
            turn.items.append(
                {
                    "kind": "assistant",
                    "time": time,
                    "seq": seq,
                    "step": message.step,
                    "message": message,
                }
            )
        elif kind == "tool/call":
            call = ToolCall(
                call_id=str(data.get("callId") or ""),
                name=str(data.get("name") or ""),
                arguments=str(data.get("arguments") or ""),
                time=time,
                step=int(data.get("step") or 0),
            )
            turn.tool_calls.append(call)
            turn.items.append(
                {"kind": "tool_call", "time": time, "seq": seq, "step": call.step, "call": call}
            )
        elif kind == "tool/result":
            message_data = data.get("message") if isinstance(data.get("message"), dict) else {}
            call_id = str(message_data.get("toolCallId") or "")
            text = _text_blocks(message_data.get("content"))
            is_error = bool(message_data.get("isError"))
            call = next((item for item in turn.tool_calls if item.call_id == call_id), None)
            if call is not None:
                call.result_text = text
                call.result_time = time
                call.is_error = is_error
                call.has_result = True
            turn.items.append(
                {
                    "kind": "tool_result",
                    "time": time,
                    "seq": seq,
                    "step": int(data.get("step") or 0),
                    "call_id": call_id,
                    "text": text,
                    "is_error": is_error,
                }
            )
        elif kind == "compaction/summary":
            summary = _text_blocks(data.get("summary"))
            if summary:
                turn.compactions.append(summary)
                turn.items.append(
                    {"kind": "compaction", "time": time, "seq": seq, "step": 0, "text": summary}
                )
        elif kind == "deliverables/presented":
            files = [item for item in data.get("files") or [] if isinstance(item, dict)]
            if files:
                turn.deliverables.extend(files)
                turn.items.append(
                    {
                        "kind": "deliverable",
                        "time": time,
                        "seq": seq,
                        "step": 0,
                        "files": files,
                    }
                )

    ordered = [turns[number] for number in sorted(turns)]
    return SessionLog(
        path=path,
        id=str(header.get("id") or decode_component(path.parent.name)),
        title=title,
        cwd=str(header.get("cwd") or ""),
        created_at=int(header.get("createdAt") or 0),
        provider=provider,
        model=model,
        context_window=context_window,
        turns=ordered,
    )


# ── formatting helpers ──────────────────────────────────────────────────────


def _fmt_full(ms: int) -> str:
    if not ms:
        return "未知"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_clock(ms: int) -> str:
    if not ms:
        return "?"
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M:%S")


def _one_line(text: str, limit: int) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def _sum_usage(turn: Turn) -> tuple[int, int]:
    input_tokens = 0
    output_tokens = 0
    for message in turn.assistant:
        try:
            input_tokens += int(message.usage.get("inputTokens") or 0)
            output_tokens += int(message.usage.get("outputTokens") or 0)
        except (TypeError, ValueError):
            continue
    return input_tokens, output_tokens


def _last_text(turn: Turn) -> str:
    for message in reversed(turn.assistant):
        if message.text:
            return message.text
    return ""


def _last_reasoning(turn: Turn) -> str:
    for message in reversed(turn.assistant):
        for text in reversed(message.reasoning):
            if text:
                return text
    return ""


def _arg_summary(name: str, raw: str, limit: int = 80) -> str:
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        value = None
    if isinstance(value, dict):
        preferred = (
            "command",
            "file_path",
            "path",
            "pattern",
            "query",
            "agent",
            "job_id",
            "task",
            "prompt",
            "url",
            "description",
            "session_id",
        )
        for key in preferred:
            if key in value and value[key] not in (None, ""):
                return f"{key}={_one_line(str(value[key]), limit)}"
        summary = json.dumps(value, ensure_ascii=False, sort_keys=True)
    elif value is not None:
        summary = json.dumps(value, ensure_ascii=False)
    else:
        summary = str(raw)
    return _one_line(summary, limit)


def _exit_code(text: str) -> int | None:
    match = _EXIT_CODE_RE.search(str(text or "")[:2000])
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _tool_status(call: ToolCall) -> str:
    if not call.has_result:
        return "无结果"
    if call.is_error:
        return "失败"
    code = _exit_code(call.result_text)
    if code is not None:
        return f"exit {code}"
    return "ok"


def parse_turns(value: Any) -> list[tuple[int, int]]:
    """Parse ``None``, ``3``, ``"3"`` or ``"3-5"`` into inclusive ranges."""
    if value is None or value == "":
        return []
    if isinstance(value, int):
        return [(value, value)]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", text)
        if not match:
            raise ValueError(f"turns 格式应为 \"3\" 或 \"3-5\"：{value!r}")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if end < start:
            start, end = end, start
        return [(start, end)]
    if isinstance(value, (list, tuple)):
        ranges: list[tuple[int, int]] = []
        for item in value:
            ranges.extend(parse_turns(item))
        return ranges
    raise ValueError(f"turns 格式应为 \"3\" 或 \"3-5\"：{value!r}")


def _select_turns(turns: list[Turn], ranges: list[tuple[int, int]]) -> list[Turn]:
    if not ranges:
        return list(turns)
    return [
        turn
        for turn in turns
        if any(start <= turn.number <= end for start, end in ranges)
    ]


def _render_header(session: SessionLog) -> list[str]:
    model = f"{session.provider}/{session.model}" if session.provider and session.model else (
        session.model or session.provider or "未知"
    )
    if session.context_window:
        model += f"（context {session.context_window}）"
    return [
        f"会话: {session.id}",
        f"标题: {session.title or '（无标题）'}",
        f"cwd: {session.cwd or '未知'}",
        f"创建: {_fmt_full(session.created_at)}",
        f"模型: {model}",
        f"轮数: {len(session.turns)}  步数: {session.total_steps}  工具调用: {session.total_tool_calls}",
    ]


def _render_turn_read(
    turn: Turn, tools: bool, reasoning: bool, injected: bool
) -> str:
    input_tokens, output_tokens = _sum_usage(turn)
    lines = [
        f"T{turn.number} {_fmt_clock(turn.start_time)}→{_fmt_clock(turn.end_time)} "
        f"{turn.reason or '?'} steps={len(turn.steps)} tools={len(turn.tool_calls)} "
        f"tok={input_tokens}→{output_tokens}"
    ]
    for message in turn.user_messages:
        if not injected and message.source_kind != "user":
            continue
        lines.append(f"用户: {_one_line(message.text, 200)}")
    text = _last_text(turn)
    if text:
        lines.append(f"助手: {_one_line(text, 400)}")
    if reasoning:
        thought = _last_reasoning(turn)
        if thought:
            lines.append(f"推理: {_one_line(thought, 200)}")
    if tools:
        for call in turn.tool_calls:
            lines.append(
                f"▸ {call.name} {_arg_summary(call.name, call.arguments)} → {_tool_status(call)}"
            )
    for summary in turn.compactions:
        lines.append(f"[压缩] {_one_line(summary, 120)}")
    for item in turn.deliverables:
        path = str(item.get("path") or "")
        description = str(item.get("description") or "")
        lines.append(f"[交付物] {path}" + (f" — {_one_line(description, 120)}" if description else ""))
    return "\n".join(lines)


def render_read(
    session: SessionLog,
    turns: Any = None,
    tools: bool = True,
    reasoning: bool = False,
    injected: bool = False,
    max_chars: int = 20000,
) -> str:
    """A budgeted per-turn overview: one block per turn, stop at max_chars."""
    budget = max(256, int(max_chars))
    text_budget = max(200, budget - max(128, budget // 20))
    output = "\n".join(_render_header(session))
    selected = _select_turns(session.turns, parse_turns(turns))
    if not selected:
        return output + "\n\n（没有轮次）"

    emitted = 0
    last_number: int | None = None
    next_index = 0
    for index, turn in enumerate(selected):
        block = _render_turn_read(turn, tools, reasoning, injected)
        addition = "\n\n" + block
        if len(output) + len(addition) > text_budget:
            if emitted == 0:
                available = text_budget - len(output) - 2
                if available > 0:
                    output += "\n\n" + block[:available].rstrip()
                    last_number = turn.number
                    emitted = 1
                    next_index = index + 1
            break
        output += addition
        emitted += 1
        last_number = turn.number
        next_index = index + 1

    remaining = len(selected) - next_index
    if remaining > 0 and last_number is not None:
        last_selected = selected[-1].number
        output += (
            f'\n\n[已输出到 T{last_number}，还剩 {remaining} 轮：'
            f'用 turns="{last_number + 1}-{last_selected}" 继续]'
        )
    elif remaining > 0:
        output += (
            '\n\n[预算不足，未输出任何轮次：调大 max_chars，'
            '或用 turns="1-1" 指定范围]'
        )
    return output


# ── detail rendering ────────────────────────────────────────────────────────


def _render_detail_items(
    turn: Turn, step: int | None, reasoning: bool, max_result_chars: int, full: bool
) -> list[str]:
    lines: list[str] = []
    calls = {call.call_id: call for call in turn.tool_calls}
    for item in sorted(turn.items, key=lambda entry: (entry.get("seq", 0), entry.get("time", 0))):
        kind = item.get("kind")
        item_step = int(item.get("step") or 0)
        if step is not None and kind != "user" and item_step != step:
            continue
        if kind == "user":
            message: UserMessage = item["message"]
            if message.source_kind != "user":
                continue
            lines.append(f"用户 [{_fmt_full(message.time)}]:")
            lines.append(message.text)
            lines.append("")
        elif kind == "step":
            lines.append(f"-- 步骤 {item_step} --")
        elif kind == "assistant":
            message = item["message"]
            if reasoning:
                for text in message.reasoning:
                    lines.append(f"[推理] {_fmt_full(message.time)}")
                    lines.append(text)
                    lines.append("")
            if message.text:
                lines.append(f"[正文] {_fmt_full(message.time)}")
                lines.append(message.text)
                lines.append("")
            usage = message.usage or {}
            if usage:
                lines.append(
                    "[usage] "
                    f"in={usage.get('inputTokens', 0)} out={usage.get('outputTokens', 0)} "
                    f"total={usage.get('totalTokens', 0)} cache={usage.get('cacheReadTokens', 0)}"
                )
                lines.append("")
        elif kind == "tool_call":
            call: ToolCall = item["call"]
            lines.append(f"[工具调用] {call.name} ({call.call_id}) {_fmt_full(call.time)}")
            arguments = call.arguments
            try:
                parsed = json.loads(arguments) if arguments else None
                if parsed is not None:
                    arguments = json.dumps(parsed, ensure_ascii=False, indent=2)
            except ValueError:
                pass
            lines.append(arguments)
            lines.append("")
        elif kind == "tool_result":
            call_id = str(item.get("call_id") or "")
            call = calls.get(call_id)
            marker = " [失败]" if item.get("is_error") else ""
            name = f" {call.name}" if call is not None else ""
            lines.append(f"[工具结果]{name} ({call_id}){marker} {_fmt_full(int(item.get('time') or 0))}")
            text = str(item.get("text") or "")
            if not full and max_result_chars >= 0 and len(text) > max_result_chars:
                text = text[:max_result_chars] + f"…[截断，共 {len(text)} 字符]"
            lines.append(text)
            lines.append("")
        elif kind == "compaction":
            lines.append(f"[压缩] {_fmt_full(int(item.get('time') or 0))}")
            lines.append(str(item.get("text") or ""))
            lines.append("")
        elif kind == "deliverable":
            for file in item.get("files") or []:
                path = str(file.get("path") or "")
                description = str(file.get("description") or "")
                lines.append(f"[交付物] {path}" + (f" — {description}" if description else ""))
            lines.append("")
    return lines


def render_detail(
    session: SessionLog,
    turn_number: int,
    step: int | None = None,
    reasoning: bool = True,
    max_result_chars: int = 2000,
    max_chars: int = 40000,
    full: bool = False,
) -> str:
    """Expand one turn in stream order, with its tool arguments and results."""
    turn = next((item for item in session.turns if item.number == turn_number), None)
    if turn is None:
        available = ", ".join(str(item.number) for item in session.turns[:20]) or "无"
        raise TranscriptError(
            f"会话 {session.id} 没有第 {turn_number} 轮（共 {len(session.turns)} 轮，现有轮次：{available}）"
        )
    if step is not None and not any(
        int(item.get("step") or 0) == step and item.get("kind") != "user"
        for item in turn.items
    ):
        raise TranscriptError(f"会话 {session.id} 的第 {turn_number} 轮没有 step {step}")

    model = f"{session.provider}/{session.model}" if session.provider and session.model else (
        session.model or session.provider or "未知"
    )
    lines = [
        f"会话: {session.id}",
        f"标题: {session.title or '（无标题）'}",
        f"cwd: {session.cwd or '未知'}",
        f"模型: {model}",
        f"轮次: T{turn.number} {_fmt_full(turn.start_time)}→{_fmt_full(turn.end_time)} "
        f"{turn.reason or '?'} steps={len(turn.steps)} tools={len(turn.tool_calls)}",
        "",
    ]
    lines.extend(_render_detail_items(turn, step, reasoning, max_result_chars, full))
    lines.append(f"结束: {turn.reason or '未知'}")
    text = "\n".join(lines)

    if not full:
        limit = max(256, int(max_chars))
        if len(text) > limit:
            note = f"\n[已截断，共 {len(text)} 字符；用 full=True 查看完整内容]"
            keep = max(0, limit - len(note))
            cut = text.rfind("\n", 0, keep)
            if cut < keep // 2:
                cut = keep
            text = text[:cut] + note
    return text


# ── tool handlers ───────────────────────────────────────────────────────────


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _dump(payload: dict[str, Any], max_chars: int | None = None) -> str:
    text = json.dumps(payload, ensure_ascii=False)
    if max_chars is None or len(text) <= max_chars:
        return text
    body = payload.get("text")
    if isinstance(body, str):
        suffix = "\n[输出超过 max_chars，已截断]"
        low, high = 0, len(body)
        while low < high:
            middle = (low + high + 1) // 2
            payload["text"] = body[:middle] + suffix
            candidate = json.dumps(payload, ensure_ascii=False)
            if len(candidate) <= max_chars:
                low = middle
            else:
                high = middle - 1
        payload["text"] = body[:low] + (suffix if low < len(body) else "")
        candidate = json.dumps(payload, ensure_ascii=False)
        if len(candidate) <= max_chars:
            return candidate
    return json.dumps(
        {"ok": False, "error": "输出超过 max_chars，请调大 max_chars 或缩小查询范围"},
        ensure_ascii=False,
    )


def _session_row(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": short_id(str(meta["id"])),
        "title": meta["title"],
        "cwd": meta["cwd"],
        "mtime": format_mtime(float(meta["mtime"])),
        "bytes": int(meta["bytes"]),
    }


def list_sessions(query: Any = None, limit: int = 10) -> dict[str, Any]:
    """List sessions by mtime, matching title/cwd/id case-insensitively."""
    root = sessions_root()
    files = find_session_files(root)
    needle = str(query or "").strip().casefold()
    limit = max(0, int(limit))

    if not needle:
        # Without a text filter the order is known from stat(), so only the
        # requested rows need a decompressor. The count still covers every file.
        ordered = sorted(
            ((path.stat().st_mtime, path) for path in files), reverse=True
        )
        rows: list[dict[str, Any]] = []
        for _mtime, path in ordered:
            if len(rows) >= limit:
                break
            try:
                rows.append(_session_row(read_meta(path)))
            except (OSError, TranscriptError):
                continue
        total = len(files)
        return {
            "ok": True,
            "root": str(root),
            "sessions": rows,
            "total": total,
            "returned": len(rows),
            "truncated": total > len(rows),
        }

    rows = []
    ordered = sorted(((path.stat().st_mtime, path) for path in files), reverse=True)
    for _mtime, path in ordered:
        try:
            meta = read_meta(path)
        except (OSError, TranscriptError):
            continue
        haystack = f"{meta['title']}\n{meta['cwd']}\n{meta['id']}".casefold()
        if needle not in haystack:
            continue
        rows.append(_session_row(meta))
    total = len(rows)
    rows = rows[:limit]
    return {
        "ok": True,
        "root": str(root),
        "sessions": rows,
        "total": total,
        "returned": len(rows),
        "truncated": total > len(rows),
    }


def handle_dsh_sessions(args: dict[str, Any] | None = None, **_: Any) -> str:
    options = args or {}
    try:
        limit = _as_int(options.get("limit"), 10, 1, 100)
        return _dump(list_sessions(options.get("query"), limit))
    except Exception as exc:  # noqa: BLE001 - tool handlers must not raise
        logger.warning("dsh_sessions failed", exc_info=True)
        return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def handle_dsh_read(args: dict[str, Any] | None = None, **_: Any) -> str:
    options = args or {}
    session_id = str(options.get("session_id") or "").strip()
    max_chars = _as_int(options.get("max_chars"), 20000, 256, 200000)
    try:
        resolved = resolve_session(session_id)
        if resolved.path is None:
            return _dump(
                {"ok": False, "error": resolved.error, "candidates": resolved.candidates},
                max_chars,
            )
        session = load_session(resolved.path)
        budget = max(256, max_chars - max(128, max_chars // 20))
        text = render_read(
            session,
            turns=options.get("turns"),
            tools=_as_bool(options.get("tools"), True),
            reasoning=_as_bool(options.get("reasoning"), False),
            injected=_as_bool(options.get("injected"), False),
            max_chars=budget,
        )
        payload = {"ok": True, "session_id": session.id, "text": text}
        return _dump(payload, max_chars)
    except (TranscriptError, ValueError, OSError) as exc:
        return _dump({"ok": False, "error": str(exc)})
    except Exception as exc:  # noqa: BLE001
        logger.warning("dsh_read failed", exc_info=True)
        return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def handle_dsh_detail(args: dict[str, Any] | None = None, **_: Any) -> str:
    options = args or {}
    session_id = str(options.get("session_id") or "").strip()
    max_chars = _as_int(options.get("max_chars"), 40000, 256, 500000)
    full = _as_bool(options.get("full"), False)
    try:
        turn_number = int(options.get("turn"))
    except (TypeError, ValueError):
        return _dump({"ok": False, "error": "turn 必须是整数（轮次号）"})
    step_value = options.get("step")
    step: int | None
    if step_value is None or step_value == "":
        step = None
    else:
        try:
            step = int(step_value)
        except (TypeError, ValueError):
            return _dump({"ok": False, "error": "step 必须是整数"})

    try:
        resolved = resolve_session(session_id)
        if resolved.path is None:
            return _dump(
                {"ok": False, "error": resolved.error, "candidates": resolved.candidates},
                max_chars,
            )
        session = load_session(resolved.path)
        text = render_detail(
            session,
            turn_number,
            step=step,
            reasoning=_as_bool(options.get("reasoning"), True),
            max_result_chars=_as_int(options.get("max_result_chars"), 2000, 0, 200000),
            max_chars=max_chars,
            full=full,
        )
        payload = {"ok": True, "session_id": session.id, "text": text}
        return _dump(payload, None if full else max_chars)
    except (TranscriptError, ValueError, OSError) as exc:
        return _dump({"ok": False, "error": str(exc)})
    except Exception as exc:  # noqa: BLE001
        logger.warning("dsh_detail failed", exc_info=True)
        return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


TOOLS = (
    {
        "name": "dsh_sessions",
        "schema": {
            "name": "dsh_sessions",
            "description": (
                "List dsh sessions (id, title, cwd, mtime, bytes), newest first. "
                "Use this to find the id for dsh_read/dsh_detail."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Case-insensitive substring match on title, cwd or id.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum rows to return. Default 10, max 100.",
                    },
                },
                "additionalProperties": False,
            },
        },
        "handler": handle_dsh_sessions,
        "description": "List dsh sessions, newest first.",
    },
    {
        "name": "dsh_read",
        "schema": {
            "name": "dsh_read",
            "description": (
                "Read a dsh session as a budgeted per-turn digest: user input, "
                "last assistant text, tool calls/results, compactions and deliverables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Id from dsh_sessions."},
                    "turns": {
                        "type": "string",
                        "description": 'Optional turn range such as "3" or "3-5".',
                    },
                    "tools": {"type": "boolean", "description": "Show tool calls. Default true."},
                    "reasoning": {
                        "type": "boolean",
                        "description": "Show an excerpt of the last reasoning block. Default false.",
                    },
                    "injected": {
                        "type": "boolean",
                        "description": "Show injected runtime messages as user lines. Default false.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Output budget in characters. Default 20000.",
                    },
                },
                "required": ["session_id"],
                "additionalProperties": False,
            },
        },
        "handler": handle_dsh_read,
        "description": "Read a dsh session as a per-turn digest.",
    },
    {
        "name": "dsh_detail",
        "schema": {
            "name": "dsh_detail",
            "description": (
                "Expand one dsh turn in stream order: user text, reasoning, assistant "
                "text, full tool arguments, tool results and usage."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Id from dsh_sessions."},
                    "turn": {"type": "integer", "description": "Turn number to expand."},
                    "step": {
                        "type": "integer",
                        "description": "Only this step (user messages and turn end are still shown).",
                    },
                    "reasoning": {
                        "type": "boolean",
                        "description": "Show reasoning blocks. Default true.",
                    },
                    "max_result_chars": {
                        "type": "integer",
                        "description": "Per tool-result cap. Default 2000.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Whole-output budget. Default 40000.",
                    },
                    "full": {
                        "type": "boolean",
                        "description": "Disable all truncation. Default false.",
                    },
                },
                "required": ["session_id", "turn"],
                "additionalProperties": False,
            },
        },
        "handler": handle_dsh_detail,
        "description": "Expand one dsh turn in stream order.",
    },
)
