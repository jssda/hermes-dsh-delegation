"""Edge-case matrix: paths, malformed args, odd receipts, failure modes.

These are the cases that show up as "莫名其妙的 bug" in real use: a relative cwd,
a symlinked project, an agent that fails, a session resumed without a task.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

_spec = importlib.util.spec_from_file_location(
    "hermes_dsh_delegation", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)]
)
plugin = importlib.util.module_from_spec(_spec)
sys.modules["hermes_dsh_delegation"] = plugin
_spec.loader.exec_module(plugin)

bank = plugin.bank
contract = plugin.contract


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.root = root
        cls.project = root / "project"
        cls.repo = cls.project / "demo-repo"
        cls.outside = root / "elsewhere"
        for path in (cls.repo, cls.outside):
            path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(cls.repo)], check=True)
        cls.link = root / "linked-repo"
        cls.link.symlink_to(cls.repo, target_is_directory=True)
        cls.config = root / "coding-agent.json"
        cls.config.write_text(
            json.dumps(
                {
                    "optInOnly": True,
                    "optInPaths": [str(cls.project)],
                    "mapPathToBank": {str(cls.project): ""},
                }
            ),
            encoding="utf-8",
        )
        cls.state = root / "state"
        cls._env = {k: os.environ.get(k) for k in
                    ("HINDSIGHT_CODING_AGENT_CONFIG", "HERMES_DSH_SHARED_BANK",
                     "HERMES_DSH_DELEGATION_STATE_DIR")}
        os.environ["HINDSIGHT_CODING_AGENT_CONFIG"] = str(cls.config)
        os.environ["HERMES_DSH_SHARED_BANK"] = "hermes"
        os.environ["HERMES_DSH_DELEGATION_STATE_DIR"] = str(cls.state)
        cls._cwd = os.getcwd()

    @classmethod
    def tearDownClass(cls) -> None:
        os.chdir(cls._cwd)
        for key, value in cls._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def chdir(self, path: Path) -> None:
        os.chdir(path)

    def good_task(self) -> str:
        return "改 bug\n【派活说明】用 uv 装依赖\n【验收】uv run pytest"


class PathForms(Fixture):
    """Every way a model can spell the same project directory."""

    def test_absolute(self) -> None:
        self.assertTrue(bank.guard_needed(str(self.repo))[0])

    def test_trailing_slash(self) -> None:
        self.assertTrue(bank.guard_needed(str(self.repo) + "/")[0])

    def test_tilde(self) -> None:
        home = Path.home()
        if not str(self.repo).startswith(str(home)):
            self.skipTest("temp dir is not under $HOME")
        self.assertTrue(bank.guard_needed("~" + str(self.repo)[len(str(home)):])[0])

    def test_relative(self) -> None:
        self.chdir(self.root)
        self.assertTrue(bank.guard_needed("project/demo-repo")[0])

    def test_dot_segments(self) -> None:
        self.assertTrue(bank.guard_needed(str(self.project / "demo-repo" / ".." / "demo-repo"))[0])

    def test_symlinked_project(self) -> None:
        self.assertTrue(bank.guard_needed(str(self.link))[0])

    def test_missing_directory_inside_project(self) -> None:
        needed, res = bank.guard_needed(str(self.project / "not-yet-created"))
        self.assertTrue(needed)
        self.assertEqual(res.bank, "coding-agent::not-yet-created")

    def test_outside_project(self) -> None:
        self.assertFalse(bank.guard_needed(str(self.outside))[0])

    def test_shared_bank_dir(self) -> None:
        self.assertFalse(bank.guard_needed(str(Path.home()))[0])


class MalformedArgs(Fixture):
    def test_non_dict_args(self) -> None:
        for value in (None, [], "cwd", 3):
            self.assertIsNone(plugin.pre_tool_call("dsh_agent", value))
            self.assertIsNone(plugin.transform_tool_result("dsh_agent", value, "{}"))
            plugin.post_tool_call("dsh_agent", value, "{}", status="ok")  # must not raise

    def test_unknown_tool(self) -> None:
        self.assertIsNone(plugin.pre_tool_call("terminal", {"cwd": str(self.repo)}))
        self.assertIsNone(plugin.transform_tool_result("terminal", {}, "{}"))

    def test_blank_cwd_falls_back_to_process_dir(self) -> None:
        self.chdir(self.repo)
        blocked = plugin.pre_tool_call("dsh_agent", {"task": "改 bug", "cwd": "   "})
        self.assertEqual(blocked["action"], "block")
        self.assertIn("cwd", blocked["message"])

    def test_resume_without_task_is_allowed(self) -> None:
        # resume only reattaches a session; demanding a task there blocks real use
        self.assertIsNone(plugin.pre_tool_call("dsh_session", {"action": "resume", "cwd": str(self.repo),
                                                               "session_id": "s-1"}))

    def test_control_actions_untouched(self) -> None:
        for action in ("list", "events", "cancel", "shutdown", "config", "cwd"):
            self.assertIsNone(plugin.pre_tool_call("dsh_session", {"action": action, "cwd": str(self.repo)}))

    def test_whitespace_brief_is_missing(self) -> None:
        task = "改 bug\n【派活说明】   \n【验收】pytest"
        self.assertEqual(contract.missing_prompt_sections(task), ["【派活说明】"])

    def test_colon_only_section_is_missing(self) -> None:
        self.assertEqual(contract.missing_prompt_sections("改 bug\n【派活说明】：\n【验收】pytest"),
                         ["【派活说明】"])

    def test_fanout_items_without_task_are_ignored(self) -> None:
        payload = {"action": "fanout", "cwd": str(self.repo),
                   "tasks": [{"cwd": str(self.repo)}, "改 A\n【派活说明】x\n【验收】y"]}
        result = plugin.pre_tool_call("dsh_session", payload)
        self.assertEqual(result["action"], "modify")
        self.assertEqual(len(result["args"]["tasks"]), 2)


class EnvLabel(Fixture):
    """dsh often names the runtime at the end of the sentence instead of the start."""

    def receipt(self, item: str) -> "contract.Receipt":
        return contract.parse_receipt(
            "【收工回执】\n改动：无\n项目记忆：无\n通用结论：" + item + "\n未确认：无\n【/收工回执】")

    def test_suffix_label_keeps_the_item(self) -> None:
        kept, demoted = contract.generalizable_split(
            self.receipt("本次通过数要用 Ran N 减 skipped 得出，属系统级 Python 标准库行为"), str(self.repo))
        self.assertEqual(demoted, [])
        self.assertEqual(len(kept), 1)

    def test_prefix_label_still_works(self) -> None:
        kept, demoted = contract.generalizable_split(
            self.receipt("dsh 运行时: 管道接 tail -3 只剩汇总行"), str(self.repo))
        self.assertEqual(demoted, [])
        self.assertEqual(len(kept), 1)

    def test_unlabelled_project_fact_is_still_demoted(self) -> None:
        kept, demoted = contract.generalizable_split(
            self.receipt("本次测试共 78 个用例，跑起来很快"), str(self.repo))
        self.assertEqual(kept, [])
        self.assertEqual(len(demoted), 1)


class NoteRedundancy(Fixture):
    """A single kept item is already printed by the verdict line; do not repeat it."""

    def note(self, conclusion: str) -> str:
        text = ("done\n【收工回执】\n改动：无\n项目记忆：无\n通用结论：" + conclusion
                + "\n未确认：无\n【/收工回执】")
        out = plugin.transform_tool_result(
            "dsh_agent", {"task": "x", "cwd": str(self.repo)},
            json.dumps({"ok": True, "text": text, "turns": 3}))
        return out[out.find("[contract]"):]

    def test_single_kept_item_is_not_repeated(self) -> None:
        note = self.note("dsh 运行时: bash 无 exit code 标记即 0")
        self.assertEqual(note.count("bash 无 exit code 标记即 0"), 1, note)

    def test_two_kept_items_are_listed(self) -> None:
        note = self.note("dsh 运行时: 甲\n通用结论：系统: 乙".replace("\n通用结论：", "；"))
        self.assertIn("可回流到通用记忆的候选", note)


class Fanout(Fixture):
    """A fanout returns one result per task: each needs its own verdict."""

    RECEIPT = "x\n【收工回执】\n改动：a\n项目记忆：无\n通用结论：无\n未确认：无\n【/收工回执】"

    def payload(self, second_text: str) -> str:
        return json.dumps({
            "ok": True, "action": "fanout",
            "results": [
                {"ok": True, "text": self.RECEIPT, "session_id": "s-1"},
                {"ok": True, "text": second_text, "session_id": "s-2"},
            ],
        })

    def test_per_task_verdicts(self) -> None:
        out = plugin.transform_tool_result(
            "dsh_session", {"action": "fanout", "cwd": str(self.repo)}, self.payload("no receipt here"))
        self.assertIn("任务1: 回执完整", out)
        self.assertIn("任务2: 没有【收工回执】", out)
        self.assertIn("s-2", out)
        self.assertNotIn("返回空结果", out)

    def test_fanout_is_not_an_empty_run(self) -> None:
        out = plugin.transform_tool_result(
            "dsh_session", {"action": "fanout", "cwd": str(self.repo)}, self.payload(self.RECEIPT))
        self.assertIn("任务2: 回执完整", out)
        self.assertNotIn("空结果", out)

    def test_audit_records_each_task(self) -> None:
        payload = self.payload("no receipt here")
        plugin.post_tool_call("dsh_session", {"action": "fanout", "cwd": str(self.repo)}, payload, status="ok")
        records = sorted(Path(os.environ["HERMES_DSH_DELEGATION_STATE_DIR"]).glob("*.json"),
                         key=lambda p: p.stat().st_mtime_ns)
        record = json.loads(records[-1].read_text(encoding="utf-8"))
        self.assertEqual(len(record["fanout"]), 2)
        self.assertTrue(record["receipt_present"])
        self.assertFalse(record["receipt_complete"])  # task 2 owes one


class OddResults(Fixture):
    def test_scrambled_field_order(self) -> None:
        receipt = contract.parse_receipt(
            "【收工回执】\n未确认：无\n通用结论：dsh 运行时 abc\n改动：x\n项目记忆：无\n【/收工回执】"
        )
        self.assertTrue(receipt.complete, receipt.missing_fields)

    def test_failed_run_owes_no_receipt(self) -> None:
        raw = json.dumps({"ok": False, "error": "boom", "text": "", "turns": 0})
        out = plugin.transform_tool_result("dsh_agent",
                                           {"task": "x", "cwd": str(self.repo)}, raw)
        self.assertTrue(out.startswith(plugin.DEGRADED_NOTICE))
        self.assertIn("boom", out)
        self.assertNotIn("[contract]", out)

    def test_timed_out_run_owes_no_receipt(self) -> None:
        raw = json.dumps({"ok": True, "timed_out": True, "text": "", "turns": 0})
        out = plugin.transform_tool_result("dsh_agent",
                                           {"task": "x", "cwd": str(self.repo)}, raw)
        self.assertTrue(out.startswith(plugin.DEGRADED_NOTICE))
        self.assertNotIn("[contract]", out)

    def test_plain_text_result(self) -> None:
        out = plugin.transform_tool_result("dsh_agent", {"task": "x", "cwd": str(self.repo)}, "plain answer")
        self.assertIn("没有【收工回执】", out)

    def test_audit_write_failure_is_silent(self) -> None:
        os.environ["HERMES_DSH_DELEGATION_STATE_DIR"] = "/proc/definitely-not-writable"
        try:
            plugin.post_tool_call("dsh_agent", {"task": "x", "cwd": str(self.repo)}, "{}", status="ok")
        finally:
            os.environ["HERMES_DSH_DELEGATION_STATE_DIR"] = str(self.state)


if __name__ == "__main__":
    unittest.main(verbosity=2)
