"""Background jobs: offload, progress file, delivery, restart recovery.

The runner is replaced by a stub, so no dsh process is ever spawned here.
"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

_spec = importlib.util.spec_from_file_location(  # type: ignore[assignment]
    "hermes_dsh_delegation", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)]
)
plugin = importlib.util.module_from_spec(_spec)
sys.modules["hermes_dsh_delegation"] = plugin
_spec.loader.exec_module(plugin)
jobs = plugin.jobs

RECEIPT = """
【收工回执】
改动：新增一个函数
项目记忆：无
通用结论：无
未确认：无
【/收工回执】
"""


class JobHelpers(unittest.TestCase):
    def test_marker_detection(self) -> None:
        self.assertTrue(jobs.has_marker("[后台] 重构整个模块"))
        self.assertTrue(jobs.has_marker("  [BG] refactor"))
        self.assertFalse(jobs.has_marker("重构整个模块"))
        self.assertFalse(jobs.has_marker(None))

    def test_marker_is_stripped_once(self) -> None:
        self.assertEqual(jobs.strip_marker("[后台] 重构"), "重构")
        self.assertEqual(jobs.strip_marker("[后台][后台] x"), "[后台] x")
        self.assertEqual(jobs.strip_marker("普通任务"), "普通任务")

    def test_notice_detection(self) -> None:
        self.assertTrue(jobs.looks_like_job_notice("[dsh 后台] 已派出 abc123"))
        self.assertFalse(jobs.looks_like_job_notice("dsh 后台"))


class JobLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "project" / "demo-repo"
        self.repo.mkdir(parents=True)
        self.outside = root / "scratch"
        self.outside.mkdir()
        config = root / "coding-agent.json"
        config.write_text(
            json.dumps({
                "optInOnly": True,
                "optInPaths": [str(root / "project")],
                "mapPathToBank": {str(root / "project"): ""},
            }),
            encoding="utf-8",
        )
        self._env = {k: os.environ.get(k) for k in
                     ("HINDSIGHT_CODING_AGENT_CONFIG", "HERMES_DSH_SHARED_BANK",
                      "HERMES_DSH_DELEGATION_STATE_DIR", "HERMES_DSH_DELEGATION_JOB_DIR")}
        os.environ["HINDSIGHT_CODING_AGENT_CONFIG"] = str(config)
        os.environ["HERMES_DSH_SHARED_BANK"] = "hermes"
        os.environ["HERMES_DSH_DELEGATION_STATE_DIR"] = str(root / "state" / "dsh-calls")
        os.environ["HERMES_DSH_DELEGATION_JOB_DIR"] = str(root / "state" / "dsh-jobs")
        self.delivered: list[tuple[str, str]] = []
        jobs.configure(lambda text, key: self.delivered.append((text, key)) or True)
        # This module exercises the background channel itself, so pretend the
        # host allows injection even though the test process has no Hermes.
        self._old_injection = plugin.config.injection_enabled
        plugin.config.injection_enabled = lambda: True  # type: ignore[assignment]

    def tearDown(self) -> None:
        plugin.config.injection_enabled = self._old_injection  # type: ignore[assignment]
        jobs.configure(None)
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    # -- dispatch ------------------------------------------------------------

    def test_project_marker_offloads(self) -> None:
        calls: list[dict] = []
        original = jobs.run_job
        jobs.run_job = lambda job: calls.append(dict(job))  # type: ignore[assignment]
        try:
            task = "[后台] 重构\n【派活说明】用 uv\n【验收】pytest"
            result = plugin.pre_tool_call("dsh_agent", {"task": task, "cwd": str(self.repo),
                                                        "timeout_s": 900})
        finally:
            jobs.run_job = original
        self.assertEqual(result["action"], "block")
        self.assertIn("已派出", result["message"])
        self.assertIn("dsh-jobs", result["message"])
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["task"].startswith("重构"))
        self.assertNotIn("[后台]", calls[0]["task"])
        self.assertIn("【收工回执】", calls[0]["task"])  # receipt request rides along
        self.assertEqual(calls[0]["timeout_s"], 900)

    def test_offload_outside_projects_needs_no_brief(self) -> None:
        original = jobs.run_job
        jobs.run_job = lambda job: None  # type: ignore[assignment]
        try:
            result = plugin.pre_tool_call("dsh_agent", {"task": "[后台] 写个小脚本",
                                                        "cwd": str(self.outside)})
        finally:
            jobs.run_job = original
        self.assertEqual(result["action"], "block")
        self.assertIn("已派出", result["message"])

    def test_offload_with_missing_cwd_is_refused(self) -> None:
        missing = str(self.outside / "nope")
        result = plugin.pre_tool_call("dsh_agent", {"task": "[后台] x", "cwd": missing})
        self.assertEqual(result["action"], "block")
        self.assertIn("必须", result["message"])

    def test_blocked_offload_ows_no_receipt_note(self) -> None:
        original = jobs.run_job
        jobs.run_job = lambda job: None  # type: ignore[assignment]
        try:
            args = {"task": "[后台] 重构\n【派活说明】x\n【验收】y", "cwd": str(self.repo)}
            notice = plugin.pre_tool_call("dsh_agent", args)["message"]
            self.assertIsNone(plugin.transform_tool_result("dsh_agent", args, notice))
        finally:
            jobs.run_job = original

    def test_job_file_is_written_and_updatable(self) -> None:
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="k1",
                          start=False)
        path = Path(os.environ["HERMES_DSH_DELEGATION_JOB_DIR"]) / f"{job['id']}.json"
        self.assertTrue(path.exists())
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["status"], "queued")
        self.assertEqual(record["session_key"], "k1")

    def test_submit_keeps_requested_session_id(self) -> None:
        job = jobs.submit(
            task="续接任务", cwd=str(self.repo), bank_name="b", session_key="k1",
            start=False, args={"task": "续接任务", "session_id": "session-resume-1"},
        )
        self.assertEqual(job["session_id"], "session-resume-1")
        self.assertEqual(job["resume_of"], "session-resume-1")
        record = json.loads(
            (Path(os.environ["HERMES_DSH_DELEGATION_JOB_DIR"]) / f"{job['id']}.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(record["session_id"], "session-resume-1")
        self.assertEqual(record["resume_of"], "session-resume-1")

    def test_submit_without_session_id_has_no_resume_marker(self) -> None:
        job = jobs.submit(task="新任务", cwd=str(self.repo), bank_name="b", session_key="k1",
                          start=False, args={"task": "新任务", "session_id": "  "})
        self.assertIsNone(job["session_id"])
        self.assertIsNone(job["resume_of"])

    def test_headless_spawn_passes_session_id_only_when_requested(self) -> None:
        captured: list[list[str]] = []
        original = jobs.subprocess.Popen

        class Dummy:
            pid = 1

        def fake_popen(cmd, **kwargs):
            captured.append(list(cmd))
            return Dummy()

        jobs.subprocess.Popen = fake_popen  # type: ignore[assignment]
        try:
            jobs._spawn("改 bug", str(self.repo), "/usr/bin/dsh")
            jobs._spawn("续接", str(self.repo), "/usr/bin/dsh", "session-abc")
        finally:
            jobs.subprocess.Popen = original  # type: ignore[assignment]
        self.assertEqual(
            captured[0], ["/usr/bin/dsh", "--profile", "headless", "--json", "改 bug"]
        )
        self.assertEqual(
            captured[1],
            ["/usr/bin/dsh", "--profile", "headless", "--json",
             "--session-id", "session-abc", "续接"],
        )

    def test_fake_dsh_receives_session_id_on_resume(self) -> None:
        fake = Path(self.tmp.name) / "fake-dsh"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "sid = 'session-new'\n"
            "if '--session-id' in sys.argv:\n"
            "    sid = sys.argv[sys.argv.index('--session-id') + 1]\n"
            "with open(__file__ + '.argv.json', 'w', encoding='utf-8') as fh:\n"
            "    json.dump(sys.argv[1:], fh)\n"
            "print(json.dumps({'type': 'final', 'text': '完成', 'sessionId': sid,"
            " 'reason': {'kind': 'done'}}), flush=True)\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        original_find = jobs.find_dsh
        jobs.find_dsh = lambda: str(fake)  # type: ignore[assignment]
        try:
            resumed = jobs.submit(
                task="续接任务", cwd=str(self.repo), bank_name="b", session_key="k1",
                start=False, transport="headless",
                args={"task": "续接任务", "session_id": "session-resume-2"},
            )
            jobs.run_job(resumed)
            resumed_argv = json.loads(
                Path(str(fake) + ".argv.json").read_text(encoding="utf-8")
            )
            fresh = jobs.submit(
                task="新任务", cwd=str(self.repo), bank_name="b", session_key="k1",
                start=False, transport="headless", args={"task": "新任务"},
            )
            jobs.run_job(fresh)
            fresh_argv = json.loads(
                Path(str(fake) + ".argv.json").read_text(encoding="utf-8")
            )
        finally:
            jobs.find_dsh = original_find  # type: ignore[assignment]
        self.assertEqual(
            resumed_argv,
            ["--profile", "headless", "--json", "--session-id", "session-resume-2", "续接任务"],
        )
        self.assertEqual(resumed["status"], "done")
        self.assertEqual(resumed["session_id"], "session-resume-2")
        self.assertEqual(fresh_argv, ["--profile", "headless", "--json", "新任务"])
        self.assertEqual(fresh["status"], "done")
        self.assertEqual(fresh["session_id"], "session-new")

    def test_cancel_writes_marker(self) -> None:
        self.assertTrue(jobs.cancel("abc123"))
        self.assertTrue((Path(os.environ["HERMES_DSH_DELEGATION_JOB_DIR"]) / "abc123.cancel").exists())

    # -- finish + delivery ---------------------------------------------------

    def test_finish_delivers_and_records_receipt(self) -> None:
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="coding-agent::demo",
                          session_key="k1", start=False)
        job.update(status="done", started_at=1000.0, ended_at=1120.0, duration_s=120.0,
                   session_id="s-1", receipt={})
        jobs._finish(job, "改完了\n" + RECEIPT)
        self.assertEqual(len(self.delivered), 1)
        text, key = self.delivered[0]
        self.assertEqual(key, "k1")
        self.assertIn("[dsh 后台]", text)
        self.assertIn("回执完整", text)
        record = json.loads((Path(os.environ["HERMES_DSH_DELEGATION_JOB_DIR"])
                             / f"{job['id']}.json").read_text(encoding="utf-8"))
        self.assertTrue(record["delivered"])
        self.assertTrue(record["receipt"]["complete"])
        self.assertEqual(record["text_chars"], len("改完了\n" + RECEIPT))

    def test_finish_without_session_key_stays_undelivered(self) -> None:
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="", start=False)
        job.update(status="done", receipt={})
        jobs._finish(job, "ok")
        self.assertEqual(self.delivered, [])
        record = json.loads((Path(os.environ["HERMES_DSH_DELEGATION_JOB_DIR"])
                             / f"{job['id']}.json").read_text(encoding="utf-8"))
        self.assertFalse(record["delivered"])
        self.assertIn("key", record["delivery_error"])

    def test_deliver_pending_replays_finished_jobs(self) -> None:
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="k2", start=False)
        job.update(status="done", receipt={})
        jobs._finish(job, "ok")  # delivered once
        self.delivered.clear()
        # simulate a restart: the same job must be re-offered only when undelivered
        self.assertEqual(jobs.deliver_pending(), 0)
        record = json.loads((Path(os.environ["HERMES_DSH_DELEGATION_JOB_DIR"])
                             / f"{job['id']}.json").read_text(encoding="utf-8"))
        record["delivered"] = False
        (Path(os.environ["HERMES_DSH_DELEGATION_JOB_DIR"]) / f"{job['id']}.json").write_text(
            json.dumps(record), encoding="utf-8")
        self.assertEqual(jobs.deliver_pending(), 1)
        self.assertEqual(len(self.delivered), 1)

    def test_failed_job_delivers_error(self) -> None:
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="k3", start=False)
        job.update(status="timeout", error="超时", receipt={})
        jobs._finish(job, "")
        self.assertIn("超时", self.delivered[0][0])


if __name__ == "__main__":
    unittest.main()
