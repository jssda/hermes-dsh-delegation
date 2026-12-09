"""Hook behaviour: block, rewrite, annotate — no Hermes runtime required."""

import importlib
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

# Load exactly the way Hermes does: as a package rooted at the plugin directory.
_spec = importlib.util.spec_from_file_location(
    "hermes_dsh_delegation", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)]
)
plugin = importlib.util.module_from_spec(_spec)
sys.modules["hermes_dsh_delegation"] = plugin
_spec.loader.exec_module(plugin)


class HookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.repo = root / "project" / "demo-repo"
        cls.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(cls.repo)], check=True)
        cls.outside = root / "scratch"
        cls.outside.mkdir()
        cls.config_path = root / "coding-agent.json"
        cls.config_path.write_text(
            json.dumps(
                {
                    "optInOnly": True,
                    "optInPaths": [str(root / "project")],
                    "mapPathToBank": {str(root / "project"): ""},
                }
            ),
            encoding="utf-8",
        )
        cls.state = root / "state"
        cls._env = {k: os.environ.get(k) for k in
                    ("HINDSIGHT_CODING_AGENT_CONFIG", "HERMES_DSH_SHARED_BANK",
                     "HERMES_DSH_DELEGATION_STATE_DIR")}
        os.environ["HINDSIGHT_CODING_AGENT_CONFIG"] = str(cls.config_path)
        os.environ["HERMES_DSH_SHARED_BANK"] = "hermes"
        os.environ["HERMES_DSH_DELEGATION_STATE_DIR"] = str(cls.state)

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    # -- pre_tool_call ------------------------------------------------------

    def test_project_call_without_cwd_is_blocked(self) -> None:
        # No cwd: dsh falls back to the Hermes process cwd. When that cwd is a
        # project, the call would write project memory without a contract.
        cwd_before = os.getcwd()
        os.chdir(self.repo)
        try:
            result = plugin.pre_tool_call("dsh_agent", {"task": "改 bug"})
        finally:
            os.chdir(cwd_before)
        self.assertEqual(result["action"], "block")
        self.assertIn("cwd", result["message"])

    def test_project_call_without_sections_is_blocked(self) -> None:
        result = plugin.pre_tool_call("dsh_agent", {"task": "改 bug", "cwd": str(self.repo)})
        self.assertEqual(result["action"], "block")
        self.assertIn("【派活说明】", result["message"])
        self.assertIn("【验收】", result["message"])

    def test_project_call_with_sections_is_rewritten(self) -> None:
        task = "改 bug\n【派活说明】用 uv\n【验收】pytest"
        result = plugin.pre_tool_call("dsh_agent", {"task": task, "cwd": str(self.repo)})
        self.assertEqual(result["action"], "modify")
        rewritten = result["args"]["task"]
        self.assertIn("【收工回执】", rewritten)
        self.assertTrue(rewritten.startswith("改 bug"))

    def test_task_with_own_receipt_spec_is_blocked(self) -> None:
        # A hand-written 【收工回执】 section used to silence the template: the run
        # then answered in its own format and no 通用结论 could ever be parsed.
        task = (
            "实现上传\n【派活说明】读规格文档\n【验收】gradlew test\n"
            "【收工回执】要写：改了哪些文件、迁移版本、测试用例数"
        )
        result = plugin.pre_tool_call("dsh_agent", {"task": task, "cwd": str(self.repo)})
        self.assertEqual(result["action"], "block")
        self.assertIn("【收工回执】", result["message"])
        self.assertIn("通用结论", result["message"])

    def test_task_with_canonical_template_is_not_reappended(self) -> None:
        task = "实现上传\n【派活说明】x\n【验收】y\n\n" + plugin.contract.RECEIPT_TEMPLATE
        self.assertTrue(plugin.contract.has_canonical_template(task))
        result = plugin.pre_tool_call("dsh_agent", {"task": task, "cwd": str(self.repo)})
        self.assertIsNone(result)  # already carries the template: no rewrite, no block

    def test_append_is_idempotent_on_the_template_only(self) -> None:
        first, changed = plugin.contract.append_receipt_request("任务\n【派活说明】x\n【验收】y")
        self.assertTrue(changed)
        again, changed_again = plugin.contract.append_receipt_request(first)
        self.assertFalse(changed_again)
        self.assertEqual(again, first)
        # a bare mention is not the template: the caller still appends
        mention = "任务\n【派活说明】x\n【验收】y\n【收工回执】要写：改动"
        self.assertTrue(plugin.contract.has_receipt_spec(mention))
        self.assertFalse(plugin.contract.has_canonical_template(mention))

    def test_non_project_call_is_untouched(self) -> None:
        self.assertIsNone(plugin.pre_tool_call("dsh_agent", {"task": "写个脚本", "cwd": str(self.outside)}))

    def test_control_actions_are_untouched(self) -> None:
        for action in ("list", "cancel", "events", "shutdown", "config"):
            self.assertIsNone(plugin.pre_tool_call("dsh_session", {"action": action, "cwd": str(self.repo)}))

    def test_session_start_requires_cwd_but_not_task(self) -> None:
        self.assertIsNone(plugin.pre_tool_call("dsh_session", {"action": "start", "cwd": str(self.repo)}))
        cwd_before = os.getcwd()
        os.chdir(self.repo)  # so the omitted-cwd fallback lands in a project
        try:
            blocked = plugin.pre_tool_call("dsh_session", {"action": "start"})
        finally:
            os.chdir(cwd_before)
        self.assertEqual(blocked["action"], "block")

    def test_fanout_items_are_rewritten(self) -> None:
        payload = {
            "action": "fanout",
            "cwd": str(self.repo),
            "tasks": [
                "改 A\n【派活说明】x\n【验收】pytest",
                {"task": "改 B\n【派活说明】y\n【验收】npm test"},
            ],
        }
        result = plugin.pre_tool_call("dsh_session", payload)
        self.assertEqual(result["action"], "modify")
        self.assertIn("【收工回执】", result["args"]["tasks"][0])
        self.assertIn("【收工回执】", result["args"]["tasks"][1]["task"])

    def test_receipt_only_followup_is_exempt(self) -> None:
        followup = plugin.contract.receipt_followup_task()
        payload = {"action": "prompt", "session_id": "session-abc", "task": followup}
        self.assertIsNone(plugin.pre_tool_call("dsh_session", payload))
        self.assertIn("【收工回执】", followup)

    def test_continuation_uses_session_bank(self) -> None:
        # a prompt on a session created in a project carries no cwd; the guard and
        # the audit must still see the session's bank, not the Hermes process dir.
        sid = "session-cont-1"
        plugin.post_tool_call(
            "dsh_session",
            {"action": "start", "cwd": str(self.repo)},
            json.dumps({"ok": True, "session_id": sid, "cwd": str(self.repo)}),
            status="ok",
        )
        blocked = plugin.pre_tool_call("dsh_session", {"action": "prompt", "session_id": sid, "task": "改 bug"})
        self.assertEqual(blocked["action"], "block")

        ok = plugin.pre_tool_call(
            "dsh_session",
            {"action": "prompt", "session_id": sid, "task": "改 bug\n【派活说明】x\n【验收】pytest"},
        )
        self.assertEqual(ok["action"], "modify", ok.get("message"))

        plugin.post_tool_call(
            "dsh_session",
            {"action": "prompt", "session_id": sid, "task": "x"},
            json.dumps({"ok": True, "text": "done", "session_id": sid, "turns": 1}),
            status="ok",
        )
        records = list(Path(os.environ["HERMES_DSH_DELEGATION_STATE_DIR"]).glob("*.json"))
        newest = max(records, key=lambda item: item.stat().st_mtime_ns)
        record = json.loads(newest.read_text(encoding="utf-8"))
        self.assertTrue(record["guarded"])
        self.assertTrue(record["session_known"])
        self.assertEqual(record["bank"], "coding-agent::demo-repo")

    def test_other_tools_are_ignored(self) -> None:
        self.assertIsNone(plugin.pre_tool_call("terminal", {"command": "ls"}))

    # -- transform_tool_result ---------------------------------------------

    def test_missing_receipt_is_flagged(self) -> None:
        raw = json.dumps({"ok": True, "text": "done", "session_id": "sid-1", "turns": 1})
        out = plugin.transform_tool_result("dsh_session", {"action": "prompt", "cwd": str(self.repo)}, raw)
        self.assertIn("【收工回执】", out)
        self.assertIn("sid-1", out)

    def test_complete_receipt_is_summarised(self) -> None:
        raw = json.dumps({
            "ok": True, "session_id": "sid-2", "turns": 1,
            "text": "done\n【收工回执】\n改动：A\n项目记忆：无\n通用结论：B\n未确认：无\n【/收工回执】",
        })
        out = plugin.transform_tool_result("dsh_session", {"action": "prompt", "cwd": str(self.repo)}, raw)
        self.assertIn("回执完整", out)
        self.assertIn("改动: A", out)

    def test_project_bound_general_findings_are_demoted(self) -> None:
        raw = json.dumps({
            "ok": True, "session_id": "sid-x", "turns": 1,
            "text": (
                "done\n【收工回执】\n改动：a\n项目记忆：b\n"
                "通用结论：本仓库用 unittest；本机 node 在 nvm 下\n未确认：无\n【/收工回执】"
            ),
        })
        out = plugin.transform_tool_result("dsh_agent", {"cwd": str(self.repo)}, raw)
        self.assertIn("不计入通用记忆", out)
        self.assertIn("本仓库用 unittest", out)
        self.assertIn("可回流到通用记忆的候选", out)
        self.assertIn("本机 node 在 nvm 下", out)

    def test_non_project_run_gets_no_contract_note(self) -> None:
        # outside a project bank nothing is owed: no receipt, no reminder. The
        # missing injection switch still has to be reported: this call lost its
        # background channel and ran synchronously.
        raw = json.dumps({"ok": True, "text": "NOPROJ", "turns": 1, "session_id": "sid-np"})
        out = plugin.transform_tool_result("dsh_agent", {"task": "x", "cwd": str(self.outside)}, raw)
        self.assertTrue(out.startswith(plugin.DEGRADED_NOTICE))
        self.assertIn("NOPROJ", out)
        self.assertNotIn("[contract]", out)

    def test_start_gets_no_contract_note(self) -> None:
        # start returns no answer text by design; it must not be called an empty run
        raw = json.dumps({"ok": True, "session_id": "sid-9", "cwd": str(self.repo)})
        self.assertIsNone(plugin.transform_tool_result("dsh_session", {"action": "start"}, raw))

    def test_empty_run_is_called_out(self) -> None:
        raw = json.dumps({"ok": True, "text": "", "turns": 0, "session_id": None})
        out = plugin.transform_tool_result("dsh_agent", {"task": "x"}, raw)
        self.assertIn("返回空结果", out)
        self.assertNotIn("请立刻调用同一工具", out)

    # -- audit --------------------------------------------------------------

    def test_audit_reads_the_receipt_after_our_own_note(self) -> None:
        raw = json.dumps({
            "ok": True, "session_id": "sid-aud", "turns": 1,
            "text": "done\n【收工回执】\n改动：a\n项目记忆：b\n通用结论：dsh 运行时 c\n未确认：d\n【/收工回执】",
        })
        args = {"task": "x", "cwd": str(self.repo)}
        transformed = plugin.transform_tool_result("dsh_agent", args, raw)
        self.assertIn("回执完整", transformed)
        plugin.post_tool_call("dsh_agent", args, transformed, status="ok")
        records = list(Path(os.environ["HERMES_DSH_DELEGATION_STATE_DIR"]).glob("*.json"))
        newest = max(records, key=lambda item: item.stat().st_mtime_ns)
        record = json.loads(newest.read_text(encoding="utf-8"))
        self.assertTrue(record["receipt_complete"], record.get("receipt_missing_fields"))

    def test_post_tool_call_writes_a_record(self) -> None:
        raw = json.dumps({"ok": True, "text": "done", "session_id": "sid-3", "turns": 1})
        plugin.post_tool_call("dsh_agent", {"task": "x", "cwd": str(self.repo)}, raw, status="ok")
        records = list(Path(os.environ["HERMES_DSH_DELEGATION_STATE_DIR"]).glob("*.json"))
        self.assertTrue(records)
        newest = max(records, key=lambda item: item.stat().st_mtime_ns)
        record = json.loads(newest.read_text(encoding="utf-8"))
        self.assertEqual(record["bank"], "coding-agent::demo-repo")
        self.assertTrue(record["guarded"])
        self.assertEqual(record["tool"], "dsh_agent")
        self.assertFalse(record["receipt_present"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
