"""scripts/report.py: aggregation, skipped files, JSON output, empty directory."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR / "scripts"))

import report  # noqa: E402


def _record(tool: str, bank: str, **extra: object) -> dict[str, object]:
    record: dict[str, object] = {"tool": tool, "bank": bank}
    record.update(extra)
    return record


def _sample_records() -> list[dict[str, object]]:
    return [
        _record(
            "dsh_agent",
            "coding-agent::demo",
            guarded=True,
            receipt_complete=True,
            generalizable_kept=2,
            generalizable_demoted=1,
            generalizable_env_unlabeled=1,
        ),
        _record(
            "dsh_agent",
            "coding-agent::demo",
            guarded=True,
            receipt_complete=False,
            generalizable_kept=1,
            generalizable_demoted=0,
            generalizable_env_unlabeled=0,
        ),
        # 这条没有 receipt_complete，不能进入回执成功率的分母
        _record("dsh_session", "hermes", guarded=False),
    ]


class ReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name)

    def _write(self, name: str, record: object) -> None:
        (self.directory / name).write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    def test_collect_aggregates_records(self) -> None:
        for index, record in enumerate(_sample_records()):
            self._write(f"{index}.json", record)

        data = report.collect(self.directory)

        self.assertEqual(data["total_records"], 3)
        self.assertEqual(data["by_tool"], {"dsh_agent": 2, "dsh_session": 1})
        self.assertEqual(data["by_bank"], {"coding-agent::demo": 2, "hermes": 1})
        self.assertEqual(data["guarded"], {"count": 2, "total": 3, "ratio": 2 / 3})
        self.assertEqual(data["receipt_complete"], {"count": 1, "total": 2, "ratio": 0.5})
        self.assertEqual(data["generalizable_kept"], 3)
        self.assertEqual(data["generalizable_demoted"], 1)
        self.assertEqual(data["generalizable_env_unlabeled"], 1)
        self.assertEqual(data["skipped_files"], 0)

    def test_bad_files_are_skipped_and_counted(self) -> None:
        self._write("ok.json", _record("dsh_agent", "coding-agent::demo", guarded=True))
        (self.directory / "broken.json").write_text("{not json", encoding="utf-8")
        (self.directory / "notes.txt").write_text("not an audit record", encoding="utf-8")

        data = report.collect(self.directory)

        self.assertEqual(data["total_records"], 1)
        self.assertEqual(data["skipped_files"], 1)
        self.assertEqual(data["by_tool"], {"dsh_agent": 1})

    def test_json_flag_prints_one_report(self) -> None:
        self._write("one.json", _sample_records()[0])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = report.main(["--dir", str(self.directory), "--json"])

        self.assertEqual(code, 0)
        data = json.loads(output.getvalue())
        self.assertEqual(
            set(data),
            {
                "directory",
                "total_records",
                "by_tool",
                "by_bank",
                "guarded",
                "receipt_complete",
                "skipped_files",
                "generalizable_kept",
                "generalizable_demoted",
                "generalizable_env_unlabeled",
            },
        )
        self.assertEqual(data["directory"], str(self.directory))
        self.assertEqual(data["total_records"], 1)
        self.assertEqual(data["guarded"], {"count": 1, "total": 1, "ratio": 1.0})
        self.assertEqual(data["receipt_complete"], {"count": 1, "total": 1, "ratio": 1.0})
        self.assertEqual(data["generalizable_kept"], 2)

    def test_empty_directory(self) -> None:
        data = report.collect(self.directory)

        self.assertEqual(data["total_records"], 0)
        self.assertEqual(data["by_tool"], {})
        self.assertEqual(data["by_bank"], {})
        self.assertIsNone(data["guarded"]["ratio"])
        self.assertIsNone(data["receipt_complete"]["ratio"])
        self.assertEqual(data["generalizable_kept"], 0)
        self.assertEqual(data["skipped_files"], 0)
        self.assertIn("总记录数: 0", report.render_text(data))

    def test_directory_resolution_prefers_flag_then_env(self) -> None:
        flag_dir = self.directory / "flag"
        env_dir = self.directory / "env"
        self.assertEqual(report.resolve_directory(str(flag_dir)), flag_dir)
        with mock.patch.dict(os.environ, {report.ENV_DIR: str(env_dir)}):
            self.assertEqual(report.resolve_directory(), env_dir)
            self.assertEqual(report.resolve_directory(str(flag_dir)), flag_dir)


if __name__ == "__main__":
    unittest.main()
