"""Per-call audit trail, written under Hermes' own state directory (never a repo)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home  # type: ignore

        return Path(get_hermes_home())
    except Exception:
        return Path(os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes"))


def state_dir() -> Path:
    raw = os.environ.get("HERMES_DSH_DELEGATION_STATE_DIR")
    base = Path(os.path.expanduser(raw)) if raw else _hermes_home() / "state" / "dsh-calls"
    base.mkdir(parents=True, exist_ok=True)
    return base


def write(record: dict) -> Path | None:
    """Append one JSON record. Failures are swallowed — auditing must not break a turn."""
    try:
        record = dict(record)
        # 工作树字段由 workspaces.audit_fields() 提供; 其他来源 (如后台任务)
        # 没有这些信息时也保持字段齐全, 便于审计时统一查询.
        for key in ("worktree", "branch", "base_oid", "workspace", "workspace_owner", "workspace_block"):
            record.setdefault(key, None)
        record.setdefault("offload_reason", None)
        record.setdefault("transport", None)
        record.setdefault("poll_blocked", False)
        directory = state_dir()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        tool = str(record.get("tool") or "dsh").replace("/", "-")
        path = directory / f"{stamp}-{tool}-{os.getpid()}-{int(time.time_ns() % 1_000_000):06d}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return path
    except Exception:
        return None
