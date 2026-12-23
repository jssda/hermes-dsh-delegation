"""工作树隔离: delegate.py 的运维动作 + workspaces.check 的三条断言.

全部在 tempfile 里建真实 git 仓库和 worktree; 不启动 dsh, 不合并到任何真实
仓库, job 目录指向临时目录.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))
DELEGATE = PLUGIN_DIR / "scripts" / "delegate.py"

_spec = importlib.util.spec_from_file_location(
    "hermes_dsh_delegation", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)]
)
plugin = importlib.util.module_from_spec(_spec)
sys.modules["hermes_dsh_delegation"] = plugin
_spec.loader.exec_module(plugin)
workspaces = plugin.workspaces

NAME_RE = re.compile(r"^hermes-dsh-[a-z0-9][a-z0-9-]{1,40}-[0-9a-f]{4}$")
_OLD_ENV = (
    "HERMES_DSH_DELEGATION_STATE_DIR",
    "HERMES_DSH_DELEGATION_JOB_DIR",
    "HINDSIGHT_CODING_AGENT_CONFIG",
    "HERMES_DSH_SHARED_BANK",
    "DSH_HOME",
)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "tester")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-q", "-m", "init")
        self.base = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        self.state = self.root / "state"
        self.jobs = self.root / "jobs"
        self.config = self.root / "coding-agent.json"
        self.config.write_text(json.dumps({
            "optInOnly": True,
            "optInPaths": [str(self.root)],
            "mapPathToBank": {str(self.root): ""},
        }), encoding="utf-8")

        self._saved = {key: os.environ.get(key) for key in _OLD_ENV}
        os.environ["HERMES_DSH_DELEGATION_STATE_DIR"] = str(self.state)
        os.environ["HERMES_DSH_DELEGATION_JOB_DIR"] = str(self.jobs)
        os.environ["HINDSIGHT_CODING_AGENT_CONFIG"] = str(self.config)
        os.environ["HERMES_DSH_SHARED_BANK"] = "hermes"
        os.environ["DSH_HOME"] = str(self.root / "dsh-home")

        plugin._SESSIONS.clear()
        plugin._SESSIONS_LOADED = True

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    # -- helpers ------------------------------------------------------------

    def delegate(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(DELEGATE), *args],
            capture_output=True,
            text=True,
            env=os.environ.copy(),
            cwd=str(PLUGIN_DIR),
        )

    def new(self, slug: str = "demo") -> dict:
        proc = self.delegate("new", "--repo", str(self.repo), "--task", slug)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def write_job(self, job_id: str, cwd: Path, task: str, **extra) -> Path:
        self.jobs.mkdir(parents=True, exist_ok=True)
        job = {
            "id": job_id,
            "status": "running",
            "cwd": str(cwd),
            "task": task,
            "created_at": time.time() - 10,
        }
        job.update(extra)
        path = self.jobs / f"{job_id}.json"
        path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        return path


class DelegateNew(Base):
    def test_new_creates_worktree_branch_metadata_and_exclude(self) -> None:
        (self.repo / ".dsh" / "skills").mkdir(parents=True)
        data = self.new("demo")
        path = Path(data["path"])
        self.assertTrue(NAME_RE.fullmatch(path.name), path.name)
        self.assertTrue(path.is_dir())
        self.assertEqual(path.parent.resolve(), (self.repo / ".agents" / "worktrees").resolve())
        self.assertEqual(data["repo"], str(self.repo.resolve()))
        self.assertEqual(data["base_oid"], self.base)
        self.assertEqual(data["branch"], "hermes-dsh/" + path.name[len("hermes-dsh-"):])
        self.assertTrue(Path(data["git_common_dir"]).is_dir())
        self.assertEqual(
            _git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
            data["branch"],
        )
        exclude = (Path(data["git_common_dir"]) / "info" / "exclude").read_text(encoding="utf-8")
        self.assertEqual(exclude.splitlines().count(".agents/worktrees/"), 1)
        self.assertNotIn(".agent/worktrees/", exclude.splitlines())
        gitignore = path.parent / ".gitignore"
        self.assertTrue(gitignore.is_file())
        self.assertEqual(gitignore.read_text(encoding="utf-8").strip(), "*")

        link = path / ".dsh" / "skills"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(self.repo / ".dsh" / "skills"))

        # 第二次建树仍应幂等, 不重复写 exclude
        self.new("other")
        exclude = (Path(data["git_common_dir"]) / "info" / "exclude").read_text(encoding="utf-8")
        self.assertEqual(exclude.splitlines().count(".agents/worktrees/"), 1)

    def test_fresh_repo_exclude_only_has_new_path(self) -> None:
        data = self.new("fresh")
        exclude = (Path(data["git_common_dir"]) / "info" / "exclude").read_text(encoding="utf-8")
        patterns = [line for line in exclude.splitlines() if line.strip() and not line.startswith("#")]
        self.assertEqual(patterns, [".agents/worktrees/"])

    def test_old_exclude_line_is_migrated_without_duplicates(self) -> None:
        common = Path(_git(self.repo, "rev-parse", "--git-common-dir").stdout.strip())
        if not common.is_absolute():
            common = self.repo / common
        exclude = common / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("# keep me\n.agent/worktrees/\n", encoding="utf-8")

        self.new("migrate")
        lines = exclude.read_text(encoding="utf-8").splitlines()
        self.assertIn("# keep me", lines)
        self.assertNotIn(".agent/worktrees/", lines)
        self.assertEqual(lines.count(".agents/worktrees/"), 1)
        gitignore = self.repo / ".agents" / "worktrees" / ".gitignore"
        self.assertEqual(gitignore.read_text(encoding="utf-8").strip(), "*")

        # 旧行和新行同时存在时也只保留一条新行
        exclude.write_text(
            "\n".join([*lines, ".agent/worktrees/"]) + "\n", encoding="utf-8"
        )
        self.new("migrate-again")
        lines = exclude.read_text(encoding="utf-8").splitlines()
        self.assertNotIn(".agent/worktrees/", lines)
        self.assertEqual(lines.count(".agents/worktrees/"), 1)

    def test_invalid_slug_is_a_clear_error(self) -> None:
        proc = self.delegate("new", "--repo", str(self.repo), "--task", "Bad_Slug")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("slug", proc.stderr)

    def test_repeated_task_creates_several_trees_in_one_call(self) -> None:
        proc = self.delegate(
            "new", "--repo", str(self.repo),
            "--task", "alpha", "--task", "beta", "--task", "gamma",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        trees = payload["worktrees"]
        self.assertEqual([item["slug"] for item in trees], ["alpha", "beta", "gamma"])
        self.assertEqual(len({item["path"] for item in trees}), 3)
        self.assertEqual(len({item["branch"] for item in trees}), 3)

        porcelain = _git(self.repo, "worktree", "list", "--porcelain").stdout
        listed = {
            os.path.realpath(line.split(" ", 1)[1])
            for line in porcelain.splitlines()
            if line.startswith("worktree ")
        }
        for item in trees:
            path = Path(item["path"])
            self.assertTrue(NAME_RE.fullmatch(path.name), path.name)
            self.assertTrue((path / "base.txt").is_file())
            self.assertEqual(item["base_oid"], self.base)
            self.assertEqual(item["branch"], "hermes-dsh/" + path.name[len("hermes-dsh-"):])
            self.assertIn(os.path.realpath(str(path)), listed)
            self.assertEqual(
                _git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
                item["branch"],
            )
        # 三棵树都指到同一个 base, 互不共享工作区
        heads = {_git(Path(item["path"]), "rev-parse", "HEAD").stdout.strip() for item in trees}
        self.assertEqual(heads, {self.base})

    def test_invalid_slug_in_batch_rejects_before_creating_any(self) -> None:
        proc = self.delegate(
            "new", "--repo", str(self.repo), "--task", "ok-one", "--task", "Bad_Slug"
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("slug", proc.stderr)
        root = self.repo / ".agents" / "worktrees"
        self.assertFalse(root.exists())
        porcelain = _git(self.repo, "worktree", "list", "--porcelain").stdout
        self.assertEqual(
            [line for line in porcelain.splitlines() if line.startswith("worktree ")],
            [f"worktree {self.repo.resolve()}"],
        )

    def test_non_git_repository_is_rejected(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        proc = self.delegate("list", "--repo", str(plain))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("不是 git 仓库", proc.stderr)

    def test_repo_without_commit_is_rejected(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        _git(empty, "init", "-q")
        proc = self.delegate("new", "--repo", str(empty), "--task", "demo")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("HEAD", proc.stderr)

    def test_invalid_name_is_rejected(self) -> None:
        proc = self.delegate("drop", "--repo", str(self.repo), "--name", "../evil")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("名字不合法", proc.stderr)


class DelegateList(Base):
    def test_list_marks_managed_worktree_and_running_job(self) -> None:
        data = self.new()
        self.write_job("abc123", Path(data["path"]), "重构数据库层", started_at=time.time() - 30)
        proc = self.delegate("list", "--repo", str(self.repo))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        entries = {os.path.realpath(item["path"]): item for item in payload["worktrees"]}
        managed = entries[os.path.realpath(data["path"])]
        self.assertTrue(managed["is_managed"])
        self.assertEqual(managed["branch"], data["branch"])
        self.assertTrue(managed["base_oid"])
        self.assertEqual(managed["running_job"]["id"], "abc123")
        self.assertGreaterEqual(managed["running_job"]["elapsed_s"], 29)

        main = entries[os.path.realpath(str(self.repo))]
        self.assertFalse(main["is_managed"])
        self.assertIsNone(main["running_job"])


class DelegateMergeDrop(Base):
    def test_merge_fast_forwards_into_main_checkout(self) -> None:
        data = self.new()
        wt = Path(data["path"])
        (wt / "feature.txt").write_text("feature\n", encoding="utf-8")
        _git(wt, "add", "feature.txt")
        _git(wt, "commit", "-q", "-m", "feature")
        proc = self.delegate("merge", "--repo", str(self.repo), "--name", wt.name)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.repo / "feature.txt").exists())

    def test_merge_conflict_exits_nonzero_and_prints_git_output(self) -> None:
        data = self.new()
        wt = Path(data["path"])
        (wt / "base.txt").write_text("worktree side\n", encoding="utf-8")
        _git(wt, "add", "base.txt")
        _git(wt, "commit", "-q", "-m", "worktree change")
        (self.repo / "base.txt").write_text("main side\n", encoding="utf-8")
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-q", "-m", "main change")
        proc = self.delegate("merge", "--repo", str(self.repo), "--name", wt.name)
        self.assertNotEqual(proc.returncode, 0)
        output = proc.stdout + proc.stderr
        self.assertTrue("CONFLICT" in output or "冲突" in output, output)

    def test_drop_removes_worktree_and_branch(self) -> None:
        data = self.new()
        proc = self.delegate("drop", "--repo", str(self.repo), "--name", Path(data["path"]).name)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(Path(data["path"]).exists())
        self.assertNotEqual(
            _git(self.repo, "show-ref", "--verify", "--quiet", f"refs/heads/{data['branch']}",
                 check=False).returncode,
            0,
        )

    def test_drop_keep_branch_keeps_branch(self) -> None:
        data = self.new()
        proc = self.delegate(
            "drop", "--repo", str(self.repo), "--name", Path(data["path"]).name, "--keep-branch"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(Path(data["path"]).exists())
        self.assertEqual(
            _git(self.repo, "show-ref", "--verify", "--quiet", f"refs/heads/{data['branch']}",
                 check=False).returncode,
            0,
        )

    def test_drop_of_worktree_outside_managed_root_is_rejected(self) -> None:
        outside = self.root / "outside-wt"
        name = "hermes-dsh-outside-abcd"
        _git(self.repo, "worktree", "add", "-q", "-b", "hermes-dsh/outside-abcd", str(outside))
        proc = self.delegate("drop", "--repo", str(self.repo), "--name", name)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("找不到工作树", proc.stderr)
        self.assertTrue(outside.exists())


class DelegateDshWorktree(Base):
    def add_dsh_worktree(self, name: str = "dsh-1a2b3c4d", outside: bool = False) -> Path:
        if outside:
            path = self.root / name
            arg = str(path)
        else:
            (self.repo / ".agents" / "worktrees").mkdir(parents=True, exist_ok=True)
            path = self.repo / ".agents" / "worktrees" / name
            arg = f".agents/worktrees/{name}"
        _git(self.repo, "worktree", "add", "-q", "-b", name, arg, "HEAD")
        return path

    def test_merge_dsh_worktree_merges_its_branch(self) -> None:
        wt = self.add_dsh_worktree("dsh-1a2b3c4d")
        (wt / "dsh-feature.txt").write_text("dsh\n", encoding="utf-8")
        _git(wt, "add", "dsh-feature.txt")
        _git(wt, "commit", "-q", "-m", "dsh feature")

        proc = self.delegate("merge", "--repo", str(self.repo), "--name", "dsh-1a2b3c4d")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.repo / "dsh-feature.txt").exists())
        merged = _git(
            self.repo, "merge-base", "--is-ancestor", "dsh-1a2b3c4d", "HEAD", check=False
        )
        self.assertEqual(merged.returncode, 0)

    def test_drop_dsh_worktree_removes_tree_and_actual_branch(self) -> None:
        wt = self.add_dsh_worktree("dsh-1a2b3c4d")
        proc = self.delegate("drop", "--repo", str(self.repo), "--name", "dsh-1a2b3c4d")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["branch"], "dsh-1a2b3c4d")
        self.assertTrue(payload["branch_deleted"])
        self.assertFalse(wt.exists())
        self.assertNotEqual(
            _git(self.repo, "show-ref", "--verify", "--quiet", "refs/heads/dsh-1a2b3c4d",
                 check=False).returncode,
            0,
        )

    def test_drop_dsh_worktree_keep_branch_keeps_actual_branch(self) -> None:
        wt = self.add_dsh_worktree("dsh-deadbeef")
        proc = self.delegate(
            "drop", "--repo", str(self.repo), "--name", "dsh-deadbeef", "--keep-branch"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(wt.exists())
        self.assertEqual(
            _git(self.repo, "show-ref", "--verify", "--quiet", "refs/heads/dsh-deadbeef",
                 check=False).returncode,
            0,
        )

    def test_drop_rejects_path_traversal_names(self) -> None:
        for name in ("../evil", "a/b", "a\\b", ".hidden", "..", "ok..evil", ""):
            proc = self.delegate("drop", "--repo", str(self.repo), "--name", name)
            self.assertNotEqual(proc.returncode, 0, name)
            self.assertIn("名字不合法", proc.stderr)
            self.assertNotIn("hermes-dsh-<slug>", proc.stderr)

    def test_merge_and_drop_reject_outside_worktree_with_same_name(self) -> None:
        name = "dsh-9f8e7d6c"
        outside = self.add_dsh_worktree(name, outside=True)
        for command in ("drop", "merge"):
            proc = self.delegate(command, "--repo", str(self.repo), "--name", name)
            self.assertNotEqual(proc.returncode, 0, command)
            self.assertIn("找不到工作树", proc.stderr)
            self.assertNotIn("hermes-dsh-<slug>", proc.stderr)
        self.assertTrue(outside.exists())

    def test_new_only_generates_hermes_dsh_names(self) -> None:
        data = self.new("dsh-named")
        name = Path(data["path"]).name
        self.assertTrue(NAME_RE.fullmatch(name), name)
        self.assertTrue(name.startswith("hermes-dsh-"))
        self.assertFalse(name.startswith("dsh-"))
        self.assertEqual(data["branch"], "hermes-dsh/" + name[len("hermes-dsh-"):])


class WorkspaceCheck(Base):
    def setUp(self) -> None:
        super().setUp()
        self.data = self.new()
        self.wt = Path(self.data["path"])

    def check(self, tool: str, args: dict) -> dict | None:
        return workspaces.check(tool, args)

    def test_managed_worktree_is_allowed(self) -> None:
        self.assertIsNone(self.check("dsh_agent", {"task": "改 bug", "cwd": str(self.wt)}))
        self.assertIsNone(self.check("dsh_session", {
            "action": "prompt", "task": "改 bug", "cwd": str(self.wt),
        }))

    def test_main_checkout_write_is_blocked_with_copyable_command(self) -> None:
        block = self.check("dsh_agent", {"task": "改 bug", "cwd": str(self.repo)})
        self.assertEqual(block["action"], "block")
        self.assertIn("scripts/delegate.py new", block["message"])
        self.assertIn("--repo " + str(self.repo), block["message"])

    def test_main_checkout_read_only_task_is_allowed(self) -> None:
        self.assertIsNone(self.check("dsh_agent", {"task": "[只读] 看一下结构", "cwd": str(self.repo)}))

    def test_worktree_outside_managed_root_is_blocked(self) -> None:
        outside = self.root / "elsewhere-wt"
        _git(self.repo, "worktree", "add", "-q", "-b", "hermes-dsh/elsewhere-abcd", str(outside))
        block = self.check("dsh_agent", {"task": "改 bug", "cwd": str(outside)})
        self.assertEqual(block["action"], "block")
        self.assertIn("scripts/delegate.py new", block["message"])
        self.assertIn(".agents/worktrees/", block["message"])

    def test_new_worktree_root_is_allowed_and_legacy_root_is_blocked(self) -> None:
        self.assertIsNone(self.check("dsh_agent", {"task": "改 bug", "cwd": str(self.wt)}))
        legacy_root = self.repo / ".agent" / "worktrees"
        legacy = legacy_root / "hermes-dsh-legacy-abcd"
        legacy_root.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "-b", "hermes-dsh/legacy-abcd", str(legacy))
        block = self.check("dsh_agent", {"task": "改 bug", "cwd": str(legacy)})
        self.assertEqual(block["action"], "block")
        self.assertIn(".agents/worktrees/", block["message"])

    def test_non_git_directory_is_allowed(self) -> None:
        plain = self.root / "scratch"
        plain.mkdir()
        self.assertIsNone(self.check("dsh_agent", {"task": "写脚本", "cwd": str(plain)}))

    def test_empty_repo_is_allowed(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        _git(empty, "init", "-q")
        self.assertIsNone(self.check("dsh_agent", {"task": "改 bug", "cwd": str(empty)}))

    def test_control_actions_and_taskless_resume_are_allowed(self) -> None:
        for action in ("list", "events", "cancel", "config", "cwd"):
            self.assertIsNone(self.check("dsh_session", {"action": action, "cwd": str(self.repo)}))
        self.assertIsNone(self.check("dsh_session", {
            "action": "resume", "session_id": "s-1", "cwd": str(self.repo),
        }))

    def test_running_job_in_worktree_blocks_and_reports_owner(self) -> None:
        task = "重构数据库层" + "x" * 80
        self.write_job("job123", self.wt, task, started_at=time.time() - 12)
        block = self.check("dsh_agent", {"task": "改 bug", "cwd": str(self.wt)})
        self.assertEqual(block["action"], "block")
        self.assertIn("job123", block["message"])
        self.assertIn(task[:60], block["message"])
        self.assertIn("已跑", block["message"])

    def test_known_session_owner_blocks_but_self_is_allowed(self) -> None:
        plugin._SESSIONS["session-other"] = {
            "cwd": str(self.wt), "bank": None, "guarded": True, "started_at": time.time() - 30,
        }
        block = self.check("dsh_agent", {"task": "改 bug", "cwd": str(self.wt)})
        self.assertEqual(block["action"], "block")
        self.assertIn("session-other", block["message"])
        self.assertIn("已跑", block["message"])

        # 同一个 session 继续 prompt 不算“另一个 owner”
        self.assertIsNone(self.check("dsh_session", {
            "action": "prompt", "session_id": "session-other", "task": "改 bug", "cwd": str(self.wt),
        }))

    def test_audit_record_has_workspace_fields(self) -> None:
        plugin.post_tool_call(
            "dsh_agent",
            {"task": "改 bug", "cwd": str(self.wt)},
            json.dumps({"ok": True, "text": "done", "turns": 1}),
            status="ok",
        )
        records = list(self.state.glob("*.json"))
        self.assertTrue(records)
        record = json.loads(max(records, key=lambda p: p.stat().st_mtime_ns).read_text(encoding="utf-8"))
        for key in ("worktree", "branch", "base_oid", "workspace", "workspace_owner", "workspace_block"):
            self.assertIn(key, record)
        self.assertEqual(record["worktree"], os.path.realpath(str(self.wt)))
        self.assertEqual(record["branch"], self.data["branch"])
        self.assertEqual(record["base_oid"], self.base)
        self.assertEqual(record["workspace"], "worktree")
        self.assertIsNone(record["workspace_owner"])
        self.assertFalse(record["workspace_block"])

    def test_pre_tool_call_runs_workspace_guard_after_contract(self) -> None:
        task = "改 bug\n【派活说明】x\n【验收】pytest"
        blocked = plugin.pre_tool_call("dsh_agent", {"task": task, "cwd": str(self.repo)})
        self.assertEqual(blocked["action"], "block")
        self.assertIn("scripts/delegate.py new", blocked["message"])

        allowed = plugin.pre_tool_call("dsh_agent", {"task": task, "cwd": str(self.wt)})
        self.assertIsNotNone(allowed)
        self.assertEqual(allowed["action"], "modify")


if __name__ == "__main__":
    unittest.main()
