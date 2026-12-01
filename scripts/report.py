"""Read-only aggregation of the dsh-calls audit trail."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_DIR = "~/.hermes/state/dsh-calls"
ENV_DIR = "HERMES_DSH_DELEGATION_STATE_DIR"
GENERALIZABLE_KEYS = (
    "generalizable_kept",
    "generalizable_demoted",
    "generalizable_env_unlabeled",
)
UNKNOWN = "(none)"


def resolve_directory(value: str | None = None) -> Path:
    """--dir wins over the env var, which wins over the default."""
    raw = value or os.environ.get(ENV_DIR) or DEFAULT_DIR
    return Path(raw).expanduser()


def _load(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _number(record: dict[str, Any], key: str) -> int:
    value = record.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _counts(records: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        label = str(record.get(key) or UNKNOWN)
        counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def collect(directory: Path) -> dict[str, Any]:
    """Aggregate every readable JSON object in *directory*; never writes."""
    try:
        files = sorted(path for path in directory.iterdir() if path.is_file() and path.suffix == ".json")
    except OSError:
        files = []

    records: list[dict[str, Any]] = []
    skipped = 0
    for path in files:
        record = _load(path)
        if record is None:
            skipped += 1
        else:
            records.append(record)

    total = len(records)
    guarded = sum(1 for record in records if record.get("guarded") is True)
    receipt_total = sum(1 for record in records if "receipt_complete" in record)
    receipt_complete = sum(
        1 for record in records if "receipt_complete" in record and record.get("receipt_complete") is True
    )

    report: dict[str, Any] = {
        "directory": str(directory),
        "total_records": total,
        "by_tool": _counts(records, "tool"),
        "by_bank": _counts(records, "bank"),
        "guarded": {"count": guarded, "total": total, "ratio": _ratio(guarded, total)},
        "receipt_complete": {
            "count": receipt_complete,
            "total": receipt_total,
            "ratio": _ratio(receipt_complete, receipt_total),
        },
        "skipped_files": skipped,
    }
    for key in GENERALIZABLE_KEYS:
        report[key] = sum(_number(record, key) for record in records)
    return report


def _render_counts(counts: dict[str, int]) -> list[str]:
    if not counts:
        return ["  (无)"]
    return [f"  {name}: {count}" for name, count in counts.items()]


def _render_pair(pair: dict[str, Any]) -> str:
    ratio = pair["ratio"]
    percent = "n/a" if ratio is None else f"{ratio:.1%}"
    return f"{pair['count']}/{pair['total']} ({percent})"


def render_text(report: dict[str, Any]) -> str:
    lines = [
        f"审计目录: {report['directory']}",
        f"总记录数: {report['total_records']}",
        "按 tool 计数:",
    ]
    lines.extend(_render_counts(report["by_tool"]))
    lines.append("按 bank 计数:")
    lines.extend(_render_counts(report["by_bank"]))
    lines.append(f"guarded 比例: {_render_pair(report['guarded'])}")
    lines.append(f"回执成功率: {_render_pair(report['receipt_complete'])}")
    for key in GENERALIZABLE_KEYS:
        lines.append(f"{key}: {report[key]}")
    lines.append(f"跳过文件: {report['skipped_files']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="汇总 dsh 调用审计目录, 只读, 不修改任何文件.")
    parser.add_argument("--dir", dest="directory", help=f"审计目录, 默认 {DEFAULT_DIR}")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = collect(resolve_directory(args.directory))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
