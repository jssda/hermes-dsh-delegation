"""Async-by-default dispatch: config gate, offload decisions, transports, poll gate."""

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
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

GOOD_TASK = "改 bug\n【派活说明】用 uv\n【验收】pytest"


def install_config(value: object, *, raises: bool = False) -> None:
    """Install a fake hermes_cli.config for the lazy import inside config.py."""
    package = types.ModuleType("hermes_cli")
    package.__path__ = []  # type: ignore[attr-defined]
    module = types.ModuleType("hermes_cli.config")

    def load_config() -> dict:
        if raises:
            raise RuntimeError("no host")
        return {"plugins": {"entries": {"hermes-dsh-delegation": {"allow_gateway_injection": value}}}}

    module.load_config = load_config  # type: ignore[attr-defined]
    package.config = module  # type: ignore[attr-defined]
    sys.modules["hermes_cli"] = package
    sys.modules["hermes_cli.config"] = module


class ConfigProbe(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {name: sys.modules.get(name) for name in ("hermes_cli", "hermes_cli.config")}

    def tearDown(self) -> None:
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def test_only_literal_true_enables(self) -> None:
        for value, expected in ((True, True), (False, False), (1, False), ("true", False), (None, False)):
            with self.subTest(value=value):
                install_config(value)
                self.assertIs(plugin.config.injection_enabled(), expected)

    def test_missing_or_broken_config_is_off(self) -> None:
        for name in ("hermes_cli", "hermes_cli.config"):
            sys.modules.pop(name, None)
        self.assertFalse(plugin.config.injection_enabled())
        install_config(True, raises=True)
        self.assertFalse(plugin.config.injection_enabled())


class AsyncFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.root = root
        cls.repo = root / "project" / "demo-repo"
        cls.outside = root / "scratch"
        cls.repo.mkdir(parents=True)
        cls.outside.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(cls.repo)], check=True)
        subprocess.run(
            ["git", "-C", str(cls.repo), "-c", "user.email=t@example.com",
             "-c", "user.name=test", "commit", "--allow-empty", "-q", "-m", "init"],
            check=True,
        )
        # 派活必须落在一棵受管工作树里 (0.6 的隔离断言); 单测也用真 worktree.
        cls.worktree = cls.repo / ".agents" / "worktrees" / "hermes-dsh-async-0001"
        subprocess.run(
            ["git", "-C", str(cls.repo), "worktree", "add", "-q", "-b",
             "hermes-dsh/async-0001", str(cls.worktree), "HEAD"],
            check=True,
        )
        config = root / "coding-agent.json"
        config.write_text(
            json.dumps({
                "optInOnly": True,
                "optInPaths": [str(root / "project")],
                "mapPathToBank": {str(root / "project"): ""},
            }),
            encoding="utf-8",
        )
        cls.state = root / "state"
        cls.job_dir = cls.state / "dsh-jobs"
        cls._env = {k: os.environ.get(k) for k in
                    ("HINDSIGHT_CODING_AGENT_CONFIG", "HERMES_DSH_SHARED_BANK",
                     "HERMES_DSH_DELEGATION_STATE_DIR", "HERMES_DSH_DELEGATION_JOB_DIR")}
        os.environ["HINDSIGHT_CODING_AGENT_CONFIG"] = str(config)
        os.environ["HERMES_DSH_SHARED_BANK"] = "hermes"
        os.environ["HERMES_DSH_DELEGATION_STATE_DIR"] = str(cls.state / "dsh-calls")
        os.environ["HERMES_DSH_DELEGATION_JOB_DIR"] = str(cls.job_dir)

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def setUp(self) -> None:
        self._saved = {
            name: sys.modules.get(name)
            for name in ("hermes_cli", "hermes_cli.config", "model_tools")
        }
        self.captured: list[dict] = []
        self.delivered: list[tuple[str, str]] = []
        self._old_submit = jobs.submit
        original = jobs.submit

        def capture_submit(**kwargs):
            self.captured.append(dict(kwargs))
            kwargs.pop("start", None)
            return original(**kwargs, start=False)

        jobs.submit = capture_submit  # type: ignore[assignment]
        jobs.configure(lambda text, key: self.delivered.append((text, key)) or True)

    def tearDown(self) -> None:
        jobs.submit = self._old_submit  # type: ignore[assignment]
        jobs.configure(None)
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def injection(self, value: object) -> None:
        install_config(value)

    def latest_audit(self) -> dict:
        records = sorted(self.state.joinpath("dsh-calls").glob("*.json"),
                         key=lambda item: item.stat().st_mtime_ns)
        self.assertTrue(records)
        return json.loads(records[-1].read_text(encoding="utf-8"))

    # -- offload decisions ---------------------------------------------------

    def test_dsh_agent_offloads_by_default(self) -> None:
        self.injection(True)
        result = plugin.pre_tool_call("dsh_agent", {"task": GOOD_TASK, "cwd": str(self.worktree)})
        self.assertEqual(result["action"], "block")
        self.assertIn("已派出", result["message"])
        self.assertEqual(len(self.captured), 1)
        sent = self.captured[0]
        self.assertEqual(sent["transport"], "headless")
        self.assertEqual(sent["tool"], "dsh_agent")
        self.assertEqual(sent["offload_reason"], "default_async")
        self.assertIn("【收工回执】", sent["task"])
        self.assertNotIn("[后台]", sent["task"])

    def test_dsh_session_task_calls_offload_as_acp(self) -> None:
        self.injection(True)
        payloads = [
            {"action": "prompt", "cwd": str(self.worktree), "task": GOOD_TASK},
            {"action": "fanout", "cwd": str(self.worktree), "tasks": [GOOD_TASK]},
            {"action": "resume", "session_id": "s-1", "cwd": str(self.worktree), "task": GOOD_TASK},
        ]
        for payload in payloads:
            with self.subTest(action=payload["action"]):
                self.captured.clear()
                result = plugin.pre_tool_call("dsh_session", payload)
                self.assertEqual(result["action"], "block")
                sent = self.captured[0]
                self.assertEqual(sent["transport"], "acp")
                self.assertEqual(sent["tool"], "dsh_session")
                self.assertEqual(sent["args"]["action"], payload["action"])

    def test_sync_marker_opts_out_and_is_stripped(self) -> None:
        self.injection(True)
        task = "[同步] " + GOOD_TASK
        result = plugin.pre_tool_call("dsh_agent", {"task": task, "cwd": str(self.worktree)})
        self.assertEqual(result["action"], "modify")
        self.assertTrue(result["args"]["task"].startswith("改 bug"))
        self.assertNotIn("[同步]", result["args"]["task"])
        self.assertEqual(self.captured, [])

    def test_disabled_injection_degrades_to_sync(self) -> None:
        self.injection(False)
        result = plugin.pre_tool_call("dsh_agent", {"task": GOOD_TASK, "cwd": str(self.worktree)})
        self.assertEqual(result["action"], "modify")
        self.assertEqual(self.captured, [])
        raw = json.dumps({"ok": True, "text": "done\n" + RECEIPT, "turns": 1, "session_id": "s-1"})
        out = plugin.transform_tool_result("dsh_agent", {"task": "done", "cwd": str(self.repo)}, raw)
        self.assertTrue(out.startswith(plugin.DEGRADED_NOTICE))
        self.assertIn("回执完整", out)

        blocked = plugin.pre_tool_call("dsh_agent", {"task": "改 bug", "cwd": str(self.worktree)})
        self.assertEqual(blocked["action"], "block")
        self.assertTrue(blocked["message"].startswith(plugin.DEGRADED_NOTICE))

    # -- polling gate --------------------------------------------------------

    def write_job(self, *, status: str, age_s: float) -> Path:
        path = self.job_dir / "abc123.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "id": "abc123",
            "status": status,
            "started_at": time.time() - age_s,
            "created_at": time.time() - age_s,
        }), encoding="utf-8")
        return path

    def test_poll_gate_blocks_only_fresh_running_jobs(self) -> None:
        path = self.write_job(status="running", age_s=42)
        for tool in ("read_file", "search_files"):
            with self.subTest(tool=tool):
                result = plugin.pre_tool_call(tool, {"path": str(path)})
                self.assertEqual(result["action"], "block")
                match = re.search(r"已 (\d+)s", result["message"])
                self.assertIsNotNone(match)
                self.assertTrue(41 <= int(match.group(1)) <= 43)
                self.assertIn("结束本轮，完成会注入。", result["message"])
        self.assertTrue(self.latest_audit()["poll_blocked"])
        self.assertIsNone(plugin.pre_tool_call("terminal", {"command": f"cat {path}"}))

        self.write_job(status="running", age_s=61)
        self.assertIsNone(plugin.pre_tool_call("read_file", {"path": str(path)}))
        self.write_job(status="done", age_s=5)
        self.assertIsNone(plugin.pre_tool_call("read_file", {"path": str(path)}))

    # -- runners -------------------------------------------------------------

    def test_headless_runner_uses_spawn(self) -> None:
        read_fd, write_fd = os.pipe()
        os.write(write_fd, (json.dumps({
            "type": "final", "text": "完成", "sessionId": "s-headless", "reason": {"kind": "done"},
        }) + "\n").encode("utf-8"))
        os.close(write_fd)

        class Proc:
            pid = 4242
            stdout = os.fdopen(read_fd, "rb")
            stderr = io.BytesIO(b"")

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        spawned: list[tuple] = []
        procs: list[Proc] = []
        original_find, original_spawn = jobs.find_dsh, jobs._spawn
        jobs.find_dsh = lambda: "/bin/true"  # type: ignore[assignment]

        def spawn(*args, **kwargs):
            spawned.append((args, kwargs))
            procs.append(Proc())
            return procs[-1]

        jobs._spawn = spawn  # type: ignore[assignment]
        try:
            job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="k",
                              start=False, transport="headless", offload_reason="default_async")
            jobs.run_job(job)
        finally:
            jobs.find_dsh, jobs._spawn = original_find, original_spawn
            for proc in procs:
                proc.stdout.close()
        self.assertEqual(len(spawned), 1)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["session_id"], "s-headless")
        self.assertTrue(self.delivered[0][0].startswith("[dsh 后台]"))
        record = self.latest_audit()
        self.assertEqual(record["transport"], "headless")
        self.assertEqual(record["offload_reason"], "default_async")
        self.assertFalse(record["poll_blocked"])
        self.assertEqual(record["worktree"], os.path.realpath(str(self.repo)))
        self.assertTrue(record["branch"])
        self.assertEqual(record["workspace"], record["worktree"])

    def test_acp_runner_calls_handle_function_call(self) -> None:
        calls: list[tuple] = []
        module = types.ModuleType("model_tools")

        def handle_function_call(name, args, skip_pre_tool_call_hook=False):
            calls.append((name, args, skip_pre_tool_call_hook))
            return json.dumps({
                "ok": True, "text": "ACP 完成\n" + RECEIPT, "session_id": "s-acp", "turns": 2,
            })

        module.handle_function_call = handle_function_call  # type: ignore[attr-defined]
        sys.modules["model_tools"] = module
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="k",
                          start=False, transport="acp", tool="dsh_session",
                          args={"action": "prompt", "task": "t"}, offload_reason="default_async")
        jobs.run_job(job)
        self.assertEqual(calls[0][0], "dsh_session")
        self.assertTrue(calls[0][2])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["transport"], "acp")
        self.assertEqual(job["session_id"], "s-acp")
        self.assertEqual(self.delivered[0][0].count("[dsh 后台]"), 1)
        self.assertEqual(self.latest_audit()["transport"], "acp")

    def test_acp_job_honours_cancel_file(self) -> None:
        module = types.ModuleType("model_tools")
        gate = threading.Event()

        def handle_function_call(*args, **kwargs):
            gate.wait(5)  # a long-running dsh session
            return json.dumps({"ok": True, "text": "late", "session_id": "s-late", "turns": 1})

        module.handle_function_call = handle_function_call  # type: ignore[attr-defined]
        sys.modules["model_tools"] = module
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="k",
                          start=False, transport="acp", tool="dsh_session",
                          args={"action": "prompt", "task": "t"}, offload_reason="default_async")
        worker = threading.Thread(target=jobs.run_job, args=(job,), daemon=True)
        worker.start()
        limit = time.time() + 5
        while job.get("status") != "running" and time.time() < limit:
            time.sleep(0.02)
        (self.job_dir / f"{job['id']}.cancel").write_text("x", encoding="utf-8")
        worker.join(5)
        gate.set()
        self.assertEqual(job["status"], "cancelled")
        self.assertIn("取消", job.get("error") or "")

    def test_acp_failure_falls_back_to_headless(self) -> None:
        module = types.ModuleType("model_tools")

        def handle_function_call(*args, **kwargs):
            raise RuntimeError("acp exploded")

        module.handle_function_call = handle_function_call  # type: ignore[attr-defined]
        sys.modules["model_tools"] = module
        original_find, original_spawn = jobs.find_dsh, jobs._spawn
        jobs.find_dsh = lambda: "/bin/true"  # type: ignore[assignment]

        def broken_spawn(*args, **kwargs):
            raise OSError("no dsh")

        jobs._spawn = broken_spawn  # type: ignore[assignment]
        try:
            job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="",
                              start=False, transport="acp", tool="dsh_session",
                              args={"action": "prompt", "task": "t"})
            jobs.run_job(job)
        finally:
            jobs.find_dsh, jobs._spawn = original_find, original_spawn
        self.assertEqual(job["transport"], "headless")
        self.assertEqual(job["status"], "failed")
        self.assertIn("acp exploded", job["fallback_reason"])

    def test_acp_import_failure_falls_back_to_headless(self) -> None:
        sys.modules["model_tools"] = None  # type: ignore[assignment]
        original_find, original_spawn = jobs.find_dsh, jobs._spawn
        jobs.find_dsh = lambda: "/bin/true"  # type: ignore[assignment]

        def broken_spawn(*args, **kwargs):
            raise OSError("no dsh")

        jobs._spawn = broken_spawn  # type: ignore[assignment]
        try:
            job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="",
                              start=False, transport="acp", tool="dsh_session",
                              args={"action": "prompt", "task": "t"})
            jobs.run_job(job)
        finally:
            jobs.find_dsh, jobs._spawn = original_find, original_spawn
        self.assertEqual(job["transport"], "headless")
        self.assertEqual(job["status"], "failed")
        self.assertIn("import model_tools", job["fallback_reason"])

    # -- provenance ----------------------------------------------------------

    def test_job_file_records_git_provenance(self) -> None:
        job = jobs.submit(task="t", cwd=str(self.repo), bank_name="b", session_key="k", start=False)
        path = self.job_dir / f"{job['id']}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        head = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(Path(record["worktree"]).resolve(), self.repo.resolve())
        self.assertEqual(record["branch"], "main")
        self.assertEqual(record["base_oid"], head)


class ParallelGuidance(unittest.TestCase):
    """并行派活的文案既要写限制, 也要说明跨树并发是安全的."""

    def test_system_prompt_states_cross_tree_parallelism(self) -> None:
        prompt = plugin.SYSTEM_PROMPT
        self.assertIn("并行是安全的", prompt)
        self.assertIn("不同工作树互不共享状态", prompt)
        self.assertIn("同一条回复里一次发出多个 dsh_agent", prompt)
        self.assertNotIn("拿到 job 号就结束本轮", prompt)

    def test_notice_tells_model_it_may_dispatch_more_this_turn(self) -> None:
        notice = jobs.notice({
            "id": "abc123",
            "cwd": "/tmp/example",
            "bank": "b",
            "transport": "headless",
            "timeout_s": 600.0,
        })
        self.assertIn("不同工作树互不冲突", notice)
        self.assertIn("同一棵树仍只允许一个", notice)
        self.assertIn("本轮要派的都派完再结束本轮", notice)


if __name__ == "__main__":
    unittest.main(verbosity=2)
