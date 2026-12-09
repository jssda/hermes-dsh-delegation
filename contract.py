"""The delegation contract: what a project-scoped dsh task must carry, and what it must return.

Three markers, all plain text inside the task string / final answer:

    【派活说明】  context Hermes decided the dsh agent needs (from the shared bank)
    【验收】      the command(s) that decide whether the work is done
    【收工回执】 … 【/收工回执】   structured result the agent must return

Sections live in the task text rather than in tool arguments because the guard
layer can only inspect and rewrite the arguments of the dsh plugin's own tools,
not add fields to their schema.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

BRIEF_MARK = "【派活说明】"
ACCEPT_MARK = "【验收】"
RECEIPT_OPEN = "【收工回执】"
RECEIPT_CLOSE = "【/收工回执】"

RECEIPT_FIELDS = ("改动", "项目记忆", "通用结论", "未确认")

# First line of RECEIPT_TEMPLATE; its presence is what tells "the template is
# already attached" from "the task merely mentions the receipt".
TEMPLATE_HEADER = "输出要求（属于任务的一部分，必须遵守）"

RECEIPT_TEMPLATE = f"""
────────── {TEMPLATE_HEADER} ──────────
你的最后一次回答必须以这 6 行结尾，一行一个字段：

{RECEIPT_OPEN}
改动：<一句话说明改了什么；没改代码写 无>
项目记忆：<已用你的 hindsight 工具存进本项目记忆的要点；没存写 无>
通用结论：<换一个项目仍然成立的发现；每条都要注明它属于哪个执行环境：dsh 运行时 / Hermes shell / 系统；只有项目内事实就写 无>
未确认：<没验证的点或风险；没有写 无>
{RECEIPT_CLOSE}

格式要求（违反任一条都算未交回执，会被要求补交）：
1. 上面 6 行是纯文本行：不要加粗，不要用 - 或 1. 之类的列表符号，不要包进 ``` 代码块。
2. 字段名必须在行首，紧跟中文全角冒号「：」，字段名后面不要再加任何字。
3. 一个字段一行，字段内容不换行、不拆成小标题。
4. 交付前自查：这 6 行是否逐行都在、字段名是否都在行首、冒号是否是全角。
──────────────────────────────────────────────
""".strip()

@dataclass
class Receipt:
    """Parsed 【收工回执】 block."""

    present: bool
    fields: dict[str, str] = field(default_factory=dict)
    raw: str = ""

    @property
    def missing_fields(self) -> list[str]:
        return [name for name in RECEIPT_FIELDS if not self.fields.get(name, "").strip()]

    @property
    def complete(self) -> bool:
        return self.present and not self.missing_fields

    def summary(self, limit: int = 200) -> str:
        parts = []
        for name in RECEIPT_FIELDS:
            value = self.fields.get(name, "").strip()
            if value and value not in {"无", "none", "None"}:
                parts.append(f"{name}: {value[:limit]}")
        return " | ".join(parts)


def has_section(task: str, mark: str) -> bool:
    """Whether a marker exists with non-empty content after it."""
    if mark not in task:
        return False
    tail = task.split(mark, 1)[1]
    # stop at the next marker so an empty 【验收】 cannot borrow the next section's text
    for other in (BRIEF_MARK, ACCEPT_MARK, RECEIPT_OPEN):
        if other != mark and other in tail:
            tail = tail.split(other, 1)[0]
    return bool(tail.strip().strip("：:"))


def missing_prompt_sections(task: str) -> list[str]:
    return [mark for mark in (BRIEF_MARK, ACCEPT_MARK) if not has_section(task, mark)]


def append_receipt_request(task: str) -> tuple[str, bool]:
    """Append the receipt template once. Returns (task, changed).

    "Once" means the canonical template, not merely the marker: a task that
    mentions 【收工回执】 while describing its own format must not silently take
    the template's place (``pre_tool_call`` blocks that case instead).
    """
    if has_canonical_template(task):
        return task, False
    body = task.rstrip() + "\n\n" + RECEIPT_TEMPLATE + "\n"
    return body, True


def has_canonical_template(task: str) -> bool:
    """The six-line template this plugin appends, by its header line."""
    return TEMPLATE_HEADER in task and RECEIPT_OPEN in task


def has_receipt_spec(task: str) -> bool:
    """Any 【收工回执】 section, canonical or hand-written."""
    if not isinstance(task, str):
        return False
    return RECEIPT_OPEN in task or RECEIPT_CLOSE in task


_RECEIPT_RE = re.compile(re.escape(RECEIPT_OPEN) + r"(.*?)(?:" + re.escape(RECEIPT_CLOSE) + r"|\Z)", re.S)
_FIELD_RE = re.compile(
    r"^\s*(?:[-*·]\s*)?(?:\d+[.、)]\s*)?(?:\*\*)?(" + "|".join(RECEIPT_FIELDS) + r")(?:\*\*)?\s*[：:]\s*(.*)$"
)
_FENCE_RE = re.compile(r"^\s*```")

ENV_MARKERS = ("dsh", "DSH", "Hermes", "hermes", "系统", "shell", "运行时", "容器", "docker")

# An item that opens with one of these says *which* runtime it describes, which is
# exactly what makes an environment fact safe to reuse elsewhere — a path inside
# such a claim is evidence, not a leak of this repository.
_ENV_LABEL_RE = re.compile(
    r"^\s*(?:[-*·]\s*)?(?:\*\*)?(Hermes shell|hermes shell|dsh 运行时|dsh runtime|DSH 运行时|系统级|系统层面|系统环境|系统|host)\s*(?:\*\*)?\s*[：:]"
)


_ENV_SUFFIX_RE = re.compile(
    r"[，,；;]\s*(?:这|那)?(?:是|属于|属|系)?\s*(?:一[个种条])?\s*"
    r"(Hermes shell|hermes shell|dsh 运行时|dsh runtime|DSH 运行时|系统级|系统层面|系统环境|系统|host)"
    r"[^。；;!?]{0,24}$"
)


def env_labelled(item: str) -> bool:
    """True when the item names its runtime — as a prefix ('dsh 运行时: …') or a suffix ('…，属系统级 git 行为')."""
    text = (item or "").strip()
    return bool(_ENV_LABEL_RE.match(text) or _ENV_SUFFIX_RE.search(text))


def missing_env_annotation(items: list[str]) -> list[str]:
    """Generalizable items that do not say which runtime they describe."""
    return [item for item in items if not any(marker in item for marker in ENV_MARKERS)]


def _parse_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current: str | None = None
    for line in body.splitlines():
        found = _FIELD_RE.match(line)
        if found:
            current = found.group(1)
            fields[current] = found.group(2).strip()
        elif current and line.strip() and not _FENCE_RE.match(line):
            fields[current] = (fields[current] + " " + line.strip()).strip()
    return fields


def _receipt_bodies(text: str) -> list[str]:
    """Every marker-delimited body, best candidate first."""
    bodies = []
    for match in _RECEIPT_RE.finditer(text):
        body = "\n".join(line for line in match.group(1).splitlines() if not _FENCE_RE.match(line))
        bodies.append(body)
    # a note we appended ourselves can mention 【收工回执】…【/收工回执】 with an empty
    # body; the real receipt is the block that actually carries fields
    return sorted(bodies, key=lambda body: (len(_parse_fields(body)), len(body)), reverse=True)


def parse_receipt(text: str) -> Receipt:
    """Extract the receipt from a dsh final answer.

    Deliberately tolerant of two shapes seen in real runs: a block opened but
    never closed, and fields written with no 【收工回执】 header at all. Requiring
    the exact wrapper just costs another round trip for a receipt the agent did
    produce.
    """
    if not text:
        return Receipt(present=False)
    normalized = text.replace("／", "/")
    if "\\n" in normalized and normalized.count("\n") < 3:
        # a tool result that carried the answer as an escaped string: without this
        # every field sits on one physical line and nothing parses
        normalized = normalized.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "  ")
    bodies = _receipt_bodies(normalized)
    if bodies:
        body = bodies[0]
        return Receipt(present=True, fields=_parse_fields(body), raw=body.strip())

    # no wrapper: accept a block that carries at least three of the four fields
    fields = _parse_fields(normalized)
    if len(fields) >= 3:
        return Receipt(present=True, fields=fields, raw=normalized[-600:].strip())
    return Receipt(present=False)


def is_receipt_only(task: str) -> bool:
    """True for a follow-up turn that only asks for the receipt again.

    Such a turn continues an existing session (same cwd, same bank) and asks for
    no new work, so it must not be forced through the brief/acceptance gate.
    """
    text = task.strip()
    if RECEIPT_OPEN not in text.replace("／", "/"):
        return False
    if BRIEF_MARK in text or ACCEPT_MARK in text:
        return False
    return len(text) <= 300


def receipt_followup_task() -> str:
    """The exact task text this plugin tells the model to send for a receipt re-ask."""
    return f"补交回执：只输出 {RECEIPT_OPEN}…{RECEIPT_CLOSE} 这一块，不要重做任何工作。"


PROJECT_SCOPE_HINTS = (
    "本仓库", "本项目", "该仓库", "该项目", "这个仓库", "这个项目",
    "当前仓库", "当前项目", "本次", "这次", "本文件", "README",
)


def split_items(value: str) -> list[str]:
    """Split a receipt field into individual claims."""
    text = (value or "").strip()
    if not text:
        return []
    for sep in ("；", ";"):
        text = text.replace(sep, "\n")
    items: list[str] = []
    for raw in text.splitlines():
        cleaned = raw.strip().lstrip("-*·").strip()
        cleaned = re.sub(r"^\d+[.、)]\s*", "", cleaned)
        if cleaned:
            items.append(cleaned)
    return items


def project_scoped(item: str, cwd: str = "") -> bool:
    """True when a claimed 'general' finding is really about this repository.

    The agent has no idea what Hermes' shared bank holds, so the mechanical
    check is scope, not truth: repo name, its path, or project-demonstratives.
    """
    text = item or ""
    root = (cwd or "").rstrip("/")
    if root and root in text:
        return True
    name = os.path.basename(root) if root else ""
    if name and len(name) > 2 and name in text:
        return True
    if env_labelled(text):
        return False  # explicitly about another runtime; paths here are evidence
    if re.search(r"(?:^|\s)(?:\./|/)[\w./-]{2,}", text):
        return True
    return any(hint in text for hint in PROJECT_SCOPE_HINTS)


def generalizable_split(receipt: Receipt, cwd: str = "") -> tuple[list[str], list[str]]:
    """(reusable, demoted) items from the 通用结论 field."""
    reusable: list[str] = []
    demoted: list[str] = []
    for item in split_items(receipt.fields.get("通用结论", "")):
        if item in {"无", "none", "None", "-"}:
            continue
        (demoted if project_scoped(item, cwd) else reusable).append(item)
    return reusable, demoted


def guidance_block(receipt: Receipt, session_id: str | None) -> str:
    """The text appended to a dsh tool result so the model knows what is missing."""
    if receipt.present and receipt.complete:
        return f"\n\n[contract] 回执完整。{receipt.summary()}"
    if receipt.present:
        missing = "、".join(receipt.missing_fields)
        return (
            f"\n\n[contract] 回执缺少字段：{missing}。"
            "补交时必须按任务末尾那 6 行的格式：纯文本、字段名在行首、中文全角冒号、不要加粗或列表符号。"
            + (f" 用同一 session_id={session_id} 再问一次，只补回执，不要重做任务。" if session_id else "")
        )
    ask = (
        f"请立刻用同一工具、session_id={session_id}，task 原样写：{receipt_followup_task()}"
        if session_id
        else "请在同一会话里补交回执。"
    )
    return (
        f"\n\n[contract] 本轮没有{RECEIPT_OPEN}。{ask}"
        " 回执必须是任务末尾给出的那 6 行纯文本，字段名在行首、全角冒号、不加粗、不放进代码块。"
    )
